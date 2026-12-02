from flask import Flask, request, jsonify
import os
import queue
import threading
import time
import traceback
import uuid

#versions on HA
import importlib.metadata
import requests
import yt_dlp

flask_version = importlib.metadata.version("flask")
ytdlp_version = yt_dlp.version.__version__

print(f"Starting app with Flask version: {flask_version}")
print(f"Starting app with yt-dlp version: {ytdlp_version}")
# 
app = Flask(__name__)

MEDIA_PATH = "/media"

# Download progress is pushed to this Home Assistant entity through the
# Supervisor proxy (needs `homeassistant_api: true` in config.yaml).
HA_SENSOR = os.environ.get("YTDLP_SENSOR", "sensor.ytdlp_download")
HA_STATES_URL = f"http://supervisor/core/api/states/{HA_SENSOR}"
SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN")
PUSH_INTERVAL = 1.0

# Common yt-dlp options: use Deno as JS runtime plus the GitHub-hosted
# remote components (EJS challenge solver script) so YouTube extraction
# works correctly and the client isn't forced to fall back to restricted
# player clients (e.g. android_vr) which can report "This video is not
# available". See: https://github.com/yt-dlp/yt-dlp/wiki/EJS
#
# NOTE: when using the yt-dlp Python API, `js_runtimes` must be a dict of
# {runtime: {config}}, not a list (unlike the CLI --js-runtimes flag).
#
# `noplaylist: True` ensures that when a URL points to a video that is
# also part of a playlist/channel (e.g. a "watch?v=...&list=..." URL),
# yt-dlp extracts just that single video instead of the whole
# playlist/channel (which returns a "_type: playlist" info dict with
# "entries" and no direct "url", causing "No stream URL found").
COMMON_YDL_OPTS = {
    'js_runtimes': {'deno': {}},
    'remote_components': ['ejs:github'],
    'quiet': True,
    'no_warnings': True,
    'noplaylist': True,
}


class Progress:
    """Current download state, mirrored to the Home Assistant sensor."""

    def __init__(self):
        self.lock = threading.Lock()
        self.last_push = 0.0
        self.data = self._idle()

    @staticmethod
    def _idle():
        return {
            "status": "idle",
            "percent": 0,
            "item_percent": 0,
            "title": None,
            "media_type": None,
            "url": None,
            "playlist": None,
            "item": 0,
            "items": 0,
            "completed": 0,
            "failed": 0,
            "speed": None,
            "eta": None,
            "downloaded": None,
            "total": None,
            "message": "Idle",
            "errors": [],
            "queued": 0,
            "saved_to": None,
            "started": None,
            "finished": None,
        }

    def snapshot(self):
        with self.lock:
            return dict(self.data, errors=list(self.data["errors"]))

    def update(self, force=False, **values):
        with self.lock:
            self.data.update(values)
            now = time.monotonic()
            if not force and now - self.last_push < PUSH_INTERVAL:
                return
            self.last_push = now
            data = dict(self.data, errors=list(self.data["errors"]))
        push_state(data)

    def add_error(self, message):
        with self.lock:
            self.data["errors"] = (self.data["errors"] + [message])[-5:]


progress = Progress()
jobs = queue.Queue()


def human_size(num):
    if num is None:
        return None
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024:
            return f"{num:.1f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024
    return f"{num:.1f} TB"


def human_eta(seconds):
    if seconds is None:
        return None
    seconds = int(seconds)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def push_state(data):
    if not SUPERVISOR_TOKEN:
        return
    icons = {
        "idle": "mdi:download-off-outline",
        "queued": "mdi:tray-full",
        "extracting": "mdi:magnify",
        "downloading": "mdi:download",
        "processing": "mdi:cog-sync",
        "finished": "mdi:check-circle",
        "error": "mdi:alert-circle",
    }
    attributes = dict(data)
    attributes.update({
        "friendly_name": "YT-dlp download",
        "unit_of_measurement": "%",
        "state_class": "measurement",
        "icon": icons.get(data["status"], "mdi:download"),
    })
    try:
        requests.post(
            HA_STATES_URL,
            headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"},
            json={"state": round(data["percent"], 1), "attributes": attributes},
            timeout=5,
        )
    except requests.RequestException as e:
        print("WARNING: could not update %s: %r" % (HA_SENSOR, e))


class ProgressLogger:
    """Collects yt-dlp errors (playlist items keep going with ignoreerrors)."""

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        print(msg)
        progress.add_error(msg.replace("ERROR: ", "", 1))
        with progress.lock:
            progress.data["failed"] += 1


def item_position(info):
    index = info.get("playlist_autonumber") or info.get("playlist_index") or 1
    count = info.get("n_entries") or info.get("playlist_count") or 1
    return int(index), max(int(count), int(index))


def overall_percent(index, count, item_percent):
    return min(100.0, ((index - 1) + item_percent / 100.0) / count * 100.0)


def progress_hook(d):
    info = d.get("info_dict") or {}
    index, count = item_position(info)
    title = info.get("title")
    playlist = info.get("playlist_title") or info.get("playlist")
    if d["status"] == "downloading":
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        done = d.get("downloaded_bytes") or 0
        item_percent = done * 100.0 / total if total else 0.0
        media_type = progress.snapshot()["media_type"]
        if media_type == "audio":
            # Converting to mp3 takes a while too; it gets the remaining 30%.
            item_percent *= 0.7
        # Video+audio formats are fetched one after the other and then merged;
        # show them as a single bar (video ~90%, audio ~10%).
        elif info.get("acodec") == "none":
            item_percent *= 0.9
        elif info.get("vcodec") == "none":
            item_percent = 90 + item_percent * 0.1
        speed = d.get("speed")
        progress.update(
            status="downloading",
            title=title,
            playlist=playlist,
            item=index,
            items=count,
            item_percent=round(item_percent, 1),
            percent=round(overall_percent(index, count, item_percent), 1),
            speed=f"{human_size(speed)}/s" if speed else None,
            eta=human_eta(d.get("eta")),
            downloaded=human_size(done),
            total=human_size(total),
            message=f"Downloading {index}/{count}: {title}" if count > 1 else f"Downloading: {title}",
        )
    elif d["status"] == "finished":
        if info.get("acodec") == "none":
            return  # video-only part; the audio part follows
        item_percent = 70 if progress.snapshot()["media_type"] == "audio" else 100
        progress.update(
            force=True,
            status="processing",
            title=title,
            item=index,
            items=count,
            item_percent=item_percent,
            percent=round(overall_percent(index, count, item_percent), 1),
            speed=None,
            eta=None,
            message=f"Processing {index}/{count}: {title}" if count > 1 else f"Processing: {title}",
        )


PP_MESSAGES = {"Merger": "Merging", "ExtractAudio": "Converting to mp3"}


def postprocessor_hook(d):
    info = d.get("info_dict") or {}
    index, count = item_position(info)
    action = PP_MESSAGES.get(d.get("postprocessor"))
    if d["status"] == "started" and action:
        title = info.get("title")
        progress.update(
            force=True,
            status="processing",
            message=f"{action} {index}/{count}: {title}" if count > 1 else f"{action}: {title}",
        )
    elif d["status"] == "finished" and d.get("postprocessor") == "MoveFiles":
        with progress.lock:
            progress.data["completed"] += 1
        title = info.get("title")
        progress.update(
            force=True,
            status="processing",
            title=title,
            playlist=info.get("playlist_title") or info.get("playlist"),
            item=index,
            items=count,
            item_percent=100,
            percent=round(overall_percent(index, count, 100), 1),
            message=f"Saved {index}/{count}: {title}" if count > 1 else f"Saved: {title}",
        )


def build_download_opts(media_type, target_dir):
    opts = dict(COMMON_YDL_OPTS)
    opts.update({
        'outtmpl': f'{target_dir}/%(title)s.%(ext)s',
        'progress_hooks': [progress_hook],
        'postprocessor_hooks': [postprocessor_hook],
        'logger': ProgressLogger(),
        'noprogress': True,
        # Same as the CLI default: skip unavailable playlist items, keep going.
        'ignoreerrors': 'only_download',
    })
    if media_type == "video":
        opts['format'] = 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/mp4'
    else:
        opts.update({
            'format': 'bestaudio/best',
            'ffmpeg_location': '/usr/bin/ffmpeg',
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '0',
            }],
        })
    return opts


def run_job(job):
    os.makedirs(job["target_dir"], exist_ok=True)
    with progress.lock:
        progress.data = Progress._idle()
        progress.data["queued"] = jobs.qsize()
    progress.update(
        force=True,
        status="extracting",
        url=job["url"],
        media_type=job["media_type"],
        saved_to=job["target_dir"],
        started=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        message="Fetching info...",
    )
    try:
        with yt_dlp.YoutubeDL(build_download_opts(job["media_type"], job["target_dir"])) as ydl:
            ydl.download([job["url"]])
    except Exception as e:
        print("ERROR in download job %s: %r" % (job["id"], e))
        traceback.print_exc()
        # yt-dlp normally reports the error through the logger before raising.
        if not progress.snapshot()["failed"]:
            progress.add_error(str(e).replace("ERROR: ", "", 1))
            with progress.lock:
                progress.data["failed"] += 1

    state = progress.snapshot()
    completed, failed = state["completed"], state["failed"]
    if completed and failed:
        status, message = "finished", f"Done: {completed} saved, {failed} failed"
    elif completed:
        status, message = "finished", f"Done: {completed} saved" if completed > 1 else f"Done: {state['title']}"
    else:
        status = "error"
        message = state["errors"][-1] if state["errors"] else "Nothing was downloaded"
    progress.update(
        force=True,
        status=status,
        percent=100 if completed else 0,
        speed=None,
        eta=None,
        message=message,
        queued=jobs.qsize(),
        finished=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    )
    print("Job %s %s: %s" % (job["id"], status, message))


def worker():
    while True:
        job = jobs.get()
        try:
            run_job(job)
        except Exception:
            traceback.print_exc()
        finally:
            jobs.task_done()


def publish_initial_state():
    # HA may still be starting together with the add-on; retry for a while.
    for _ in range(30):
        if SUPERVISOR_TOKEN:
            try:
                r = requests.get(
                    "http://supervisor/core/api/",
                    headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"},
                    timeout=5,
                )
                if r.ok:
                    progress.update(force=True)
                    return
            except requests.RequestException:
                pass
        time.sleep(10)


@app.route('/download', methods=['POST'])
def download():
    data = request.get_json()
    url = data.get('download_url')
    media_type = data.get('media_type')

    if not url or media_type not in ("video", "audio", "stream"):
        return jsonify({"error": "Missing or invalid parameters"}), 400

    if media_type == "stream":
        # Extract the direct media URL together with the HTTP headers
        # (User-Agent, Cookie, Referer, etc.) that the streaming URL
        # requires. googlevideo.com URLs return 403 Forbidden if these
        # headers are not sent along with the request, which is why
        # opening the plain stream_url in a browser/media player fails
        # even though this endpoint returns 200.
        ydl_opts = dict(COMMON_YDL_OPTS)
        ydl_opts['format'] = 'bestaudio/best'
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)

                # If we still got a playlist/channel result (e.g. the URL
                # itself is a playlist/channel URL, not just a video that
                # happens to belong to one), fall back to the first entry.
                if info.get('_type') == 'playlist' or 'entries' in info:
                    entries = list(info.get('entries') or [])
                    if not entries:
                        print("ERROR: yt-dlp returned an empty playlist/channel for url=%s" % url)
                        return jsonify({"error": "No video found at URL (empty playlist/channel)"}), 500
                    info = entries[0]

                if 'url' not in info and info.get('requested_formats'):
                    info = info['requested_formats'][0]
                stream_url = info.get('url')
                http_headers = info.get('http_headers', {})
                if not stream_url:
                    print("ERROR: yt-dlp returned no stream URL. Info keys: %s" % list(info.keys()))
                    return jsonify({"error": "No stream URL found"}), 500
                return jsonify({
                    "status": "success",
                    "stream_url": stream_url,
                    "http_headers": http_headers
                })
        except Exception as e:
            print("ERROR in /download (stream): %s" % repr(e))
            traceback.print_exc()
            return jsonify({"error": "yt-dlp failed", "details": str(e)}), 500

    subfolder = request.args.get("subfolder", "ytdowns")
    target_dir = os.path.join(MEDIA_PATH, subfolder, media_type)

    # Downloads run in the background so the caller (rest_command) returns
    # immediately; follow progress through the HA sensor or GET /status.
    job = {"id": uuid.uuid4().hex[:8], "url": url, "media_type": media_type, "target_dir": target_dir}
    busy = progress.snapshot()["status"] in ("extracting", "downloading", "processing")
    jobs.put(job)
    if busy:
        progress.update(force=True, queued=jobs.qsize())
    print("Queued job %s: %s %s" % (job["id"], media_type, url))
    return jsonify({"status": "queued", "job": job["id"], "saved_to": target_dir, "position": jobs.qsize()}), 202


@app.route('/status')
def status():
    return jsonify(progress.snapshot())


@app.route('/')
def index():
    return "yt-dlp unified streamer/downloader is running."

if __name__ == '__main__':
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=publish_initial_state, daemon=True).start()
    app.run(host='0.0.0.0', port=5903)
