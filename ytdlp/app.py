from flask import Flask, Response, request, jsonify
import datetime
import json
import os
import re
import shutil
import sqlite3
import queue
import subprocess
import sys
import threading
import time
import traceback
import uuid

#versions on HA
import importlib.metadata
import requests

OPTIONS_FILE = "/data/options.json"


def load_options():
    try:
        with open(OPTIONS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


OPTIONS = load_options()

# YouTube changes often and old yt-dlp releases stop working; refresh it on
# every start unless disabled in the add-on options. Must run before import.
if OPTIONS.get("update_ytdlp_on_start", True):
    print("Updating yt-dlp...")
    subprocess.run([sys.executable, "-m", "pip", "install", "--no-cache-dir", "-q", "-U", "yt-dlp[default]"],
                   check=False)

import yt_dlp  # noqa: E402
from yt_dlp.utils import DownloadCancelled  # noqa: E402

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
HA_API = "http://supervisor/core/api"
HA_STATES_URL = f"{HA_API}/states/{HA_SENSOR}"
# Recent list and pins live in their own entity, updated only when they change,
# so the progress sensor (pushed every second while downloading) stays small.
HA_LIBRARY = os.environ.get("YTDLP_LIBRARY_SENSOR", "sensor.ytdlp_library")
# Home Assistant's recorder skips attributes above 16 KB; keep the entity below that.
LIBRARY_MAX_BYTES = 14000
SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN")
PUSH_INTERVAL = 1.0
RECENT_MAX = 50
PINS_MAX = 50
RECENT_FILE = "/data/recent.json"  # pre-1.3 storage, imported once into the database
DB_FILE = os.environ.get("YTDLP_DB", "/data/ytdlp.db")


class Store:
    """SQLite storage for the recent list and pinned links (in /data, survives updates)."""

    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.lock, self.db:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS history (
                    url TEXT NOT NULL, media_type TEXT NOT NULL, title TEXT, status TEXT,
                    message TEXT, player TEXT, saved_to TEXT, finished TEXT NOT NULL,
                    PRIMARY KEY (url, media_type));
                CREATE TABLE IF NOT EXISTS pins (
                    url TEXT PRIMARY KEY, title TEXT, media_type TEXT, pinned_at TEXT NOT NULL);
            """)
        self._import_recent_json()

    def _import_recent_json(self):
        if not os.path.isfile(RECENT_FILE):
            return
        try:
            with open(RECENT_FILE, encoding="utf-8") as f:
                entries = json.load(f)
            for e in reversed(entries):
                if e.get("url"):
                    self.add_history(e)
            os.replace(RECENT_FILE, RECENT_FILE + ".imported")
        except (OSError, ValueError) as e:
            print("WARNING: could not import %s: %r" % (RECENT_FILE, e))

    def add_history(self, e):
        # Same link + action again replaces the old row, so it moves to the top.
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO history (url, media_type, title, status, message, player, saved_to, finished)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (e.get("url"), e.get("media_type"), e.get("title"), e.get("status"), e.get("message"),
                 e.get("player"), e.get("saved_to"), e.get("finished") or now_iso()))
            self.db.execute(
                "DELETE FROM history WHERE rowid NOT IN (SELECT rowid FROM history ORDER BY finished DESC LIMIT ?)",
                (RECENT_MAX,))

    def remove_history(self, url, media_type=None):
        with self.lock, self.db:
            if media_type:
                self.db.execute("DELETE FROM history WHERE url = ? AND media_type = ?", (url, media_type))
            else:
                self.db.execute("DELETE FROM history WHERE url = ?", (url,))

    def recent(self):
        with self.lock:
            rows = self.db.execute("SELECT * FROM history ORDER BY finished DESC LIMIT ?", (RECENT_MAX,)).fetchall()
        return [{k: r[k] for k in r.keys() if r[k] is not None} for r in rows]

    def set_pin(self, url, pinned, title=None, media_type=None):
        with self.lock, self.db:
            if pinned:
                old = self.db.execute("SELECT title, media_type FROM pins WHERE url = ?", (url,)).fetchone()
                self.db.execute(
                    "INSERT OR REPLACE INTO pins (url, title, media_type, pinned_at) VALUES (?, ?, ?, "
                    "COALESCE((SELECT pinned_at FROM pins WHERE url = ?), ?))",
                    (url, title or (old and old["title"]) or url, media_type or (old and old["media_type"]),
                     url, now_iso()))
            else:
                self.db.execute("DELETE FROM pins WHERE url = ?", (url,))

    def is_pinned(self, url):
        with self.lock:
            return self.db.execute("SELECT 1 FROM pins WHERE url = ?", (url,)).fetchone() is not None

    def pins(self):
        with self.lock:
            rows = self.db.execute("SELECT * FROM pins ORDER BY pinned_at DESC LIMIT ?", (PINS_MAX,)).fetchall()
        return [{k: r[k] for k in r.keys() if r[k] is not None} for r in rows]


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")

PORT = int(OPTIONS.get("port", 5903))
DEFAULT_SUBFOLDER = OPTIONS.get("subfolder", "ytdowns")
VIDEO_QUALITY = str(OPTIONS.get("video_quality", "best"))

# Set by POST /cancel; checked from the yt-dlp hooks of the running job.
cancel_event = threading.Event()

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

# YouTube sometimes answers "Sign in to confirm you're not a bot" for server
# IPs; a Netscape cookies.txt exported from a logged-in browser fixes it.
# yt-dlp writes rotated cookies back after every run and /share is mounted
# read-only, so the file is copied to /data and used from there. A newer
# file in /share replaces the copy without restarting the add-on.
COOKIES_FILE = OPTIONS.get("cookies_file") or "/share/ytdlp/cookies.txt"
COOKIES_COPY = "/data/cookies.txt"
_cookies_mtime = None


def ydl_base_opts():
    global _cookies_mtime
    opts = dict(COMMON_YDL_OPTS)
    try:
        mtime = os.path.getmtime(COOKIES_FILE)
    except OSError:
        if _cookies_mtime is not None:
            print(f"Cookies file {COOKIES_FILE} removed; continuing without cookies")
            _cookies_mtime = None
        return opts
    if mtime != _cookies_mtime:
        try:
            shutil.copyfile(COOKIES_FILE, COOKIES_COPY)
            _cookies_mtime = mtime
            print(f"Using cookies from {COOKIES_FILE}")
        except OSError as e:
            print("WARNING: could not copy cookies file: %r" % e)
            return opts
    opts['cookiefile'] = COOKIES_COPY
    return opts


def _play_idle():
    return {"status": "idle", "entity_id": None, "entity_ids": [], "player": None, "title": None,
            "thumbnail": None, "url": None, "message": None, "time": None}


class Progress:
    """Current download state, mirrored to the Home Assistant sensor.

    `data` is reset for every download job; `recent` (last finished jobs) and
    `play` (last /play request) live outside it so they survive the reset.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.last_push = 0.0
        self.data = self._idle()
        self.store = Store(DB_FILE)
        self.recent = self.store.recent()
        self.pins = self.store.pins()
        self.play = _play_idle()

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

    def _full(self, library=True):
        d = dict(self.data, errors=list(self.data["errors"]),
                 play=dict(self.play), ytdlp_version=ytdlp_version)
        if library:
            d.update(recent=[dict(r) for r in self.recent], pins=[dict(p) for p in self.pins])
        return d

    def snapshot(self):
        with self.lock:
            return self._full()

    def update(self, force=False, **values):
        with self.lock:
            self.data.update(values)
            now = time.monotonic()
            if not force and now - self.last_push < PUSH_INTERVAL:
                return
            self.last_push = now
            data = self._full(library=False)
        push_state(data)

    def set_play(self, **values):
        with self.lock:
            self.play.update(values, time=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
            self.last_push = time.monotonic()
            data = self._full(library=False)
        push_state(data)

    def _reload_library(self):
        recent, pins = self.store.recent(), self.store.pins()
        with self.lock:
            self.recent, self.pins = recent, pins
        push_library(recent, pins)

    def add_recent(self, entry):
        try:
            self.store.add_history(entry)
        except sqlite3.Error as e:
            print("WARNING: could not save recent entry: %r" % e)
            return
        self._reload_library()

    def remove_recent(self, url, media_type=None):
        self.store.remove_history(url, media_type)
        self._reload_library()

    def set_pin(self, url, pinned, title=None, media_type=None):
        self.store.set_pin(url, pinned, title, media_type)
        self._reload_library()
        return self.pins

    def publish_library(self):
        with self.lock:
            recent, pins = list(self.recent), list(self.pins)
        push_library(recent, pins)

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


def push_library(recent, pins):
    if not SUPERVISOR_TOKEN:
        return
    keys = ("url", "title", "media_type", "status", "player", "finished")
    slim = [{k: r[k] for k in keys if r.get(k) is not None} for r in recent]
    pins = [{k: p[k] for k in ("url", "title", "media_type") if p.get(k) is not None} for p in pins]
    attributes = {"friendly_name": "YT-dlp library", "icon": "mdi:youtube", "recent": slim, "pins": pins}
    while slim and len(json.dumps(attributes, ensure_ascii=False).encode("utf-8")) > LIBRARY_MAX_BYTES:
        slim.pop()
    try:
        requests.post(
            f"{HA_API}/states/{HA_LIBRARY}",
            headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"},
            json={"state": len(slim), "attributes": attributes},
            timeout=5,
        )
    except requests.RequestException as e:
        print("WARNING: could not update %s: %r" % (HA_LIBRARY, e))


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
        "cancelled": "mdi:cancel",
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
    if cancel_event.is_set():
        raise DownloadCancelled("Cancelled")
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
    if cancel_event.is_set():
        raise DownloadCancelled("Cancelled")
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


def video_format(quality):
    quality = str(quality or "best")
    if quality.isdigit():
        h = int(quality)
        return (f'bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]'
                f'/best[height<={h}][ext=mp4]/best[height<={h}]')
    return 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/mp4'


def build_download_opts(media_type, target_dir, quality=None):
    opts = ydl_base_opts()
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
        opts['format'] = video_format(quality or VIDEO_QUALITY)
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
    cancel_event.clear()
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
    cancelled = False
    try:
        opts = build_download_opts(job["media_type"], job["target_dir"], job.get("quality"))
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([job["url"]])
    except DownloadCancelled:
        cancelled = True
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
    if cancelled:
        status = "cancelled"
        message = f"Cancelled ({completed} saved)" if completed else "Cancelled"
    elif completed and failed:
        status, message = "finished", f"Done: {completed} saved, {failed} failed"
    elif completed:
        status, message = "finished", f"Done: {completed} saved" if completed > 1 else f"Done: {state['title']}"
    else:
        status = "error"
        message = state["errors"][-1] if state["errors"] else "Nothing was downloaded"
    progress.add_recent({
        "title": state["playlist"] or state["title"] or job["url"],
        "url": job["url"],
        "media_type": job["media_type"],
        "status": status,
        "message": message,
        "saved_to": job["target_dir"],
        "finished": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    })
    progress.update(
        force=True,
        status=status,
        percent=state["percent"] if cancelled else (100 if completed else 0),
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


def keep_sensor_published():
    # The sensor is not restored by Home Assistant, so recreate it whenever it
    # is missing (HA restart). On add-on start always publish once, so a sensor
    # left over from the previous run gets the new state (e.g. ytdlp_version).
    if not SUPERVISOR_TOKEN:
        return
    published = False
    while True:
        try:
            r = requests.get(
                HA_STATES_URL,
                headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"},
                timeout=5,
            )
            if r.status_code == 404 or (r.ok and not published):
                progress.update(force=True)
                progress.publish_library()
                published = True
            elif r.ok:
                lib = requests.get(f"{HA_API}/states/{HA_LIBRARY}",
                                   headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"}, timeout=5)
                if lib.status_code == 404:
                    progress.publish_library()
        except requests.RequestException:
            pass
        time.sleep(30)


class StreamError(Exception):
    pass


PLAYLIST_MAX = 200


def list_entries(url):
    """Return (playlist_title, [video urls]) without resolving every video.

    A plain video (or a watch?v=...&list=... link, see `noplaylist`) gives a single entry.
    """
    opts = ydl_base_opts()
    opts.update({'extract_flat': 'in_playlist', 'playlistend': PLAYLIST_MAX})
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        print("ERROR listing %s: %r" % (url, e))
        raise StreamError(str(e).replace("ERROR: ", "", 1))
    if info.get('_type') != 'playlist' and 'entries' not in info:
        return None, [url]
    urls = []
    for e in info.get('entries') or []:
        if not e:
            continue
        u = e.get('url') or e.get('webpage_url')
        if u and not u.startswith('http') and e.get('id'):
            u = 'https://www.youtube.com/watch?v=' + e['id']
        if not u and e.get('id'):
            u = 'https://www.youtube.com/watch?v=' + e['id']
        if u:
            urls.append(u)
    if not urls:
        raise StreamError("No video found at URL (empty playlist/channel)")
    return info.get('title'), urls


AUDIO_FORMAT = 'bestaudio[ext=m4a]/bestaudio/best'


def extract_stream(url):
    """Resolve one YouTube video URL to a direct audio stream (url, ext, title, thumbnail, duration)."""
    ydl_opts = ydl_base_opts()
    # m4a first: Cast/Sonos players handle audio/mp4 better than webm/opus.
    ydl_opts['format'] = AUDIO_FORMAT
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        print("ERROR extracting stream for %s: %r" % (url, e))
        raise StreamError(str(e).replace("ERROR: ", "", 1))

    if info.get('_type') == 'playlist' or 'entries' in info:
        entries = [e for e in (info.get('entries') or []) if e]
        if not entries:
            raise StreamError("No video found at URL (empty playlist/channel)")
        info = entries[0]
    return stream_from_info(info)


def stream_from_info(info):
    fmt = info
    if 'url' not in info and info.get('requested_formats'):
        fmt = info['requested_formats'][0]
    if not fmt.get('url'):
        print("ERROR: yt-dlp returned no stream URL. Info keys: %s" % list(info.keys()))
        raise StreamError("No stream URL found")
    return {
        "stream_url": fmt['url'],
        "http_headers": fmt.get('http_headers') or info.get('http_headers') or {},
        "ext": fmt.get('ext'),
        "title": info.get('title'),
        "thumbnail": info.get('thumbnail'),
        "duration": info.get('duration'),
    }


def ha_request(method, path, **kwargs):
    return requests.request(method, f"{HA_API}/{path}",
                            headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"}, timeout=20, **kwargs)


def friendly_name(entity_id):
    try:
        r = ha_request("GET", f"states/{entity_id}")
        if r.ok:
            return r.json().get("attributes", {}).get("friendly_name") or entity_id
    except requests.RequestException:
        pass
    return entity_id


def play_on(entity_ids, s):
    content_type = "audio/mp4" if s["ext"] in ("m4a", "mp4") else "audio/webm" if s["ext"] == "webm" else "music"
    payload = {
        "entity_id": list(entity_ids),
        "media_content_id": s["stream_url"],
        "media_content_type": content_type,
        "extra": {"title": s["title"], "thumb": s["thumbnail"],
                  "metadata": {"title": s["title"], "images": [{"url": s["thumbnail"]}] if s["thumbnail"] else []}},
    }
    try:
        r = ha_request("POST", "services/media_player/play_media", json=payload)
        return "" if r.ok else f"play_media failed ({r.status_code}): {r.text[:200]}"
    except requests.RequestException as e:
        return f"play_media failed: {e}"


def _position(st):
    """Current playback position of a player state, extrapolated from media_position_updated_at."""
    a = st.get("attributes") or {}
    pos, at = a.get("media_position"), a.get("media_position_updated_at")
    if pos is None:
        return None
    if st.get("state") == "playing" and at:
        try:
            ts = datetime.datetime.fromisoformat(at.replace("Z", "+00:00"))
            pos += (datetime.datetime.now(datetime.timezone.utc) - ts).total_seconds()
        except ValueError:
            pass
    return pos


SYNC_TOLERANCE = 0.1


def _speaker_latency():
    """Extra audio delay per speaker from the `speaker_latency` option ("media_player.x=0.3").

    Cast devices report where they are in the stream, not when it leaves the speaker; older
    models (e.g. Google Home Mini) sound later than newer ones, so this is tuned by ear.
    """
    out = {}
    for item in OPTIONS.get("speaker_latency") or []:
        name, _, value = str(item).partition("=")
        try:
            out[name.strip()] = float(value.strip())
        except ValueError:
            print("WARNING: bad speaker_latency entry %r (use media_player.x=0.3)" % item)
    return out


SPEAKER_LATENCY = _speaker_latency()


def sync_players(queue, gen, entity_ids, rounds=2):
    """Line up several speakers playing the same stream.

    Each Cast device buffers and starts on its own, so they drift apart by up to a few
    seconds. Once all of them play, the ones ahead are paused for exactly their lead,
    so they resume in step with the slowest one (no seek, so nothing re-buffers).
    """
    deadline = time.monotonic() + 30
    for _ in range(rounds):
        states = {}
        while time.monotonic() < deadline:
            if gen != queue.gen:
                return
            try:
                states = {e: ha_request("GET", f"states/{e}").json() for e in entity_ids}
            except (requests.RequestException, ValueError):
                states = {}
            if states and all(s.get("state") == "playing" for s in states.values()):
                break
            time.sleep(1)
        else:
            print("Sync: not all of %s started playing" % ", ".join(entity_ids))
            return
        # Let positions settle after the start, then measure.
        time.sleep(2)
        try:
            pos = {e: _position(ha_request("GET", f"states/{e}").json()) for e in entity_ids}
        except (requests.RequestException, ValueError):
            return
        if any(p is None for p in pos.values()):
            print("Sync: players report no position, cannot align")
            return
        # What is audible now: reported position minus the speaker's own output delay.
        pos = {e: p - SPEAKER_LATENCY.get(e, 0.0) for e, p in pos.items()}
        slowest = min(pos.values())
        ahead = {e: p - slowest for e, p in pos.items() if p - slowest > SYNC_TOLERANCE}
        print("Sync: positions %s" % ", ".join("%s=%.2f" % (e.split(".", 1)[1], p) for e, p in pos.items()))
        if not ahead:
            return

        def hold(e, lead):
            try:
                t0 = time.monotonic()
                ha_request("POST", "services/media_player/media_pause", json={"entity_id": e})
                time.sleep(max(0.0, lead - (time.monotonic() - t0)))
                ha_request("POST", "services/media_player/media_play", json={"entity_id": e})
            except requests.RequestException as ex:
                print("Sync: %s: %r" % (e, ex))

        threads = [threading.Thread(target=hold, args=(e, lead)) for e, lead in ahead.items()]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        deadline = time.monotonic() + 15


class PlayQueue:
    """Plays a playlist on one or more media_players, one video at a time.

    Players get a single stream URL per track, so a watcher thread follows the
    first player and starts the next track (on all of them) when the current one
    ends. A stop/pause by the user (player idle well before the track's end) or
    another source taking over the first player ends the queue.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.gen = 0
        self.entity_id = None
        self.entity_ids = []
        self.player = None
        self.playlist = None
        self.urls = []
        self.index = -1
        self.current = None

    def start(self, entity_ids, player, playlist, urls):
        with self.lock:
            self.gen += 1
            self.entity_ids, self.entity_id = list(entity_ids), entity_ids[0]
            self.player, self.playlist, self.urls = player, playlist, urls
            self.index = -1
            self.current = None
            return self.gen

    def stop(self):
        with self.lock:
            self.gen += 1
            self.urls = []

    def advance(self, gen, step=1, tries=3):
        """Resolve and play the next playable track. Returns (stream info, error)."""
        err = "End of playlist"
        for _ in range(tries):
            with self.lock:
                if gen != self.gen:
                    return None, "Superseded"
                self.index += step
                step = 1
                if self.index < 0 or self.index >= len(self.urls):
                    return None, "End of playlist"
                url, index, count = self.urls[self.index], self.index, len(self.urls)
            progress.set_play(status="resolving", index=index + 1, count=count,
                              message=f"Finding track {index + 1}/{count} for {self.player}..." if count > 1
                              else f"Finding stream for {self.player}...")
            try:
                s = extract_stream(url)
            except StreamError as e:
                err = str(e)
                print("Skipping %s: %s" % (url, err))
                continue
            with self.lock:
                if gen != self.gen:
                    return None, "Superseded"
            err = play_on(self.entity_ids, s)
            if err:
                return None, err
            with self.lock:
                self.current = s
            progress.set_play(status="playing", title=s["title"], thumbnail=s["thumbnail"],
                              index=index + 1, count=count, playlist=self.playlist,
                              message=f"Playing on {self.player}")
            print("Playing %s (%d/%d) on %s" % (s["title"], index + 1, count, self.entity_id))
            if len(self.entity_ids) > 1:
                threading.Thread(target=sync_players, args=(self, gen, list(self.entity_ids)), daemon=True).start()
            return s, None
        return None, err

    def watch(self, gen):
        played, seen, waited, last = 0.0, False, 0.0, time.monotonic()
        while True:
            time.sleep(2)
            now = time.monotonic()
            dt, last = now - last, now
            with self.lock:
                if gen != self.gen:
                    return
                cur = self.current
            try:
                r = ha_request("GET", f"states/{self.entity_id}")
                st = r.json() if r.ok else {}
            except (requests.RequestException, ValueError):
                continue
            state = st.get("state")
            mcid = (st.get("attributes") or {}).get("media_content_id") or ""
            if cur and mcid and seen and mcid[:60] != cur["stream_url"][:60]:
                print("Play queue: %s is playing something else, stopping the queue" % self.entity_id)
                self.stop()
                return
            if state in ("playing", "buffering"):
                seen = True
                if state == "playing":
                    played += dt
                continue
            if state == "paused":
                continue
            if not seen:
                waited += dt
                if waited > 90:
                    print("Play queue: %s never started playing" % self.entity_id)
                    self.stop()
                    return
                continue
            duration = (cur or {}).get("duration") or 0
            if duration and played < duration - 20:
                print("Play queue: stopped on %s after %ds of %ds" % (self.entity_id, played, duration))
                self.stop()
                progress.set_play(status="stopped", message=f"Stopped on {self.player}")
                return
            s, err = self.advance(gen)
            if not s:
                if err != "Superseded":
                    self.stop()
                    progress.set_play(status="finished" if err == "End of playlist" else "error",
                                      message="Playlist finished" if err == "End of playlist" else err)
                return
            played, seen, waited = 0.0, False, 0.0


play_queue = PlayQueue()


@app.route('/play', methods=['POST'])
def play():
    """Resolve a YouTube URL (video or playlist) and play it on a Home Assistant media_player.

    Body: {"url": "<youtube url>", "entity_id": "media_player.x" | ["media_player.x", ...] | "a,b",
    "player_name"?}. With several players the stream is resolved once and sent to all of them.
    Playlists play track by track; progress/result is in the `play` attribute of the sensor.
    """
    data = request.get_json(silent=True) or {}
    url = (data.get('url') or data.get('download_url') or '').strip()
    raw = data.get('entity_id') or data.get('player') or ''
    if isinstance(raw, str):
        raw = raw.replace(';', ',').split(',')
    entity_ids = []
    for e in raw:
        e = str(e).strip()
        if e.startswith('media_player.') and e not in entity_ids:
            entity_ids.append(e)
    if not url or not entity_ids:
        return jsonify({"error": "Missing url or entity_id (media_player.*)"}), 400
    if not SUPERVISOR_TOKEN:
        return jsonify({"error": "Home Assistant API not available (homeassistant_api: true)"}), 500

    # "player_name" lets HA show the speaker the user picked (e.g. OfficeRadio) when the
    # stream is actually sent to another player (the MPD feeding it).
    entity_id = entity_ids[0]
    player = (data.get('player_name') or '').strip() or " + ".join(friendly_name(e) for e in entity_ids)
    play_queue.stop()
    progress.set_play(status="resolving", entity_id=entity_id, entity_ids=entity_ids, player=player, url=url,
                      title=None, thumbnail=None, index=None, count=None, playlist=None,
                      message=f"Finding stream for {player}...")
    try:
        playlist, urls = list_entries(url)
    except StreamError as e:
        progress.set_play(status="error", message=str(e))
        return jsonify({"status": "error", "error": str(e)}), 500

    gen = play_queue.start(entity_ids, player, playlist, urls)
    s, err = play_queue.advance(gen)
    if not s:
        progress.set_play(status="error", message=err)
        return jsonify({"status": "error", "error": err}), 502 if err.startswith("play_media") else 500
    if len(urls) > 1:
        threading.Thread(target=play_queue.watch, args=(gen,), daemon=True).start()

    progress.add_recent({
        "title": playlist or s["title"] or url,
        "url": url,
        "media_type": "play",
        "player": player,
        "status": "finished",
        "message": f"Played on {player}" + (f" ({len(urls)} tracks)" if len(urls) > 1 else ""),
        "finished": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    })
    progress.update(force=True)
    return jsonify({"status": "playing", "title": s["title"], "player": player, "count": len(urls)})


@app.route('/play/next', methods=['POST'])
def play_next():
    """Skip to the next (or with {"step": -1} the previous) track of the playing playlist."""
    data = request.get_json(silent=True) or {}
    step = -1 if str(data.get('step', 1)).strip() in ('-1', 'prev', 'previous') else 1
    with play_queue.lock:
        count = len(play_queue.urls)
    if count < 2:
        return jsonify({"status": "error", "error": "No playlist is playing"}), 409
    # Restart the watcher so it does not take the skip for a user stop.
    with play_queue.lock:
        play_queue.gen += 1
        gen = play_queue.gen
    s, err = play_queue.advance(gen, step=step)
    if not s:
        if err == "End of playlist":
            with play_queue.lock:
                play_queue.index -= step
        if err != "Superseded":
            threading.Thread(target=play_queue.watch, args=(gen,), daemon=True).start()
        return jsonify({"status": "error", "error": err}), 409
    threading.Thread(target=play_queue.watch, args=(gen,), daemon=True).start()
    return jsonify({"status": "playing", "title": s["title"]})


# ---------------------------------------------------------------- phone player (aamusic app)
# The phone cannot use the googlevideo URLs itself (they are bound to the IP that
# resolved them), so it plays /stream/<video id>, which the add-on resolves once
# (cached) and relays with Range support for seeking.
VIDEO_ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')
STREAM_TTL = 3 * 3600
STREAM_CACHE_MAX = 300
_streams = {}
_streams_lock = threading.Lock()
_resolve_locks = {}
STREAM_MIME = {"m4a": "audio/mp4", "mp4": "audio/mp4", "webm": "audio/webm", "mp3": "audio/mpeg"}


def video_url(video_id):
    return 'https://www.youtube.com/watch?v=' + video_id


def thumbnail_url(video_id):
    return f'https://i.ytimg.com/vi/{video_id}/hqdefault.jpg'


def remember_stream(video_id, s):
    with _streams_lock:
        _streams[video_id] = (s, time.monotonic() + STREAM_TTL)
        if len(_streams) > STREAM_CACHE_MAX:
            for vid in sorted(_streams, key=lambda v: _streams[v][1])[:len(_streams) - STREAM_CACHE_MAX]:
                _streams.pop(vid, None)
                _resolve_locks.pop(vid, None)


def cached_stream(video_id, fresh=False):
    with _streams_lock:
        hit = _streams.get(video_id)
        if hit and not fresh and hit[1] > time.monotonic():
            return hit[0]
        lock = _resolve_locks.setdefault(video_id, threading.Lock())
    with lock:
        with _streams_lock:
            hit = _streams.get(video_id)
            if hit and not fresh and hit[1] > time.monotonic():
                return hit[0]
        s = extract_stream(video_url(video_id))
        remember_stream(video_id, s)
        return s


@app.route('/stream/<video_id>')
def stream_video(video_id):
    """Relay the audio of one YouTube video (Range requests pass through)."""
    if not VIDEO_ID_RE.match(video_id):
        return jsonify({"error": "invalid video id"}), 404
    upstream = None
    for attempt in (0, 1):
        try:
            s = cached_stream(video_id, fresh=attempt == 1)
        except StreamError as e:
            return jsonify({"error": str(e)}), 502
        headers = dict(s.get("http_headers") or {})
        if request.headers.get('Range'):
            headers['Range'] = request.headers['Range']
        try:
            upstream = requests.get(s["stream_url"], headers=headers, stream=True, timeout=(10, 30))
        except requests.RequestException as e:
            if attempt:
                return jsonify({"error": str(e)}), 502
            continue
        # An expired or IP-changed URL answers 403: resolve again once.
        if upstream.status_code in (403, 404, 410) and attempt == 0:
            upstream.close()
            continue
        break
    if upstream is None or upstream.status_code >= 400:
        code = upstream.status_code if upstream is not None else 502
        if upstream is not None:
            upstream.close()
        return jsonify({"error": f"YouTube answered {code}"}), 502
    out = {k: upstream.headers[k] for k in ('Content-Length', 'Content-Range') if k in upstream.headers}
    out['Accept-Ranges'] = 'bytes'
    out['Content-Type'] = STREAM_MIME.get(s.get("ext")) or upstream.headers.get('Content-Type') or 'audio/mp4'

    def relay():
        try:
            for chunk in upstream.iter_content(64 * 1024):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    return Response(relay(), status=upstream.status_code, headers=out, direct_passthrough=True)


def track_of(entry):
    vid = entry.get('id')
    return {"id": vid, "title": entry.get('title') or vid, "duration": entry.get('duration'),
            "thumbnail": thumbnail_url(vid)}


@app.route('/expand', methods=['POST'])
def expand():
    """Link (video or playlist) -> tracks playable at /stream/<id>.

    Body: {"url", "record"?: bool, "player"?: name}; with "record" the link goes to the recent list.
    """
    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()
    if not url:
        return jsonify({"error": "Missing url"}), 400
    opts = ydl_base_opts()
    opts.update({'extract_flat': 'in_playlist', 'playlistend': PLAYLIST_MAX, 'format': AUDIO_FORMAT})
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        print("ERROR expanding %s: %r" % (url, e))
        return jsonify({"error": str(e).replace("ERROR: ", "", 1)}), 502
    title = info.get('title')
    tracks = []
    if info.get('_type') == 'playlist' or 'entries' in info:
        for e in info.get('entries') or []:
            if e and VIDEO_ID_RE.match(str(e.get('id') or '')) and \
                    (e.get('title') or '') not in ('[Private video]', '[Deleted video]'):
                tracks.append(track_of(e))
    elif VIDEO_ID_RE.match(str(info.get('id') or '')):
        # A single video is fully resolved here, so its stream is ready for /stream.
        try:
            remember_stream(info['id'], stream_from_info(info))
        except StreamError:
            pass
        tracks.append(track_of(info))
    if not tracks:
        return jsonify({"error": "No playable video at this link"}), 404
    if data.get('record'):
        player = (data.get('player') or 'Phone').strip()
        progress.add_recent({
            "title": title or tracks[0]["title"] or url,
            "url": url,
            "media_type": "play",
            "player": player,
            "status": "finished",
            "message": f"Played on {player}" + (f" ({len(tracks)} tracks)" if len(tracks) > 1 else ""),
            "finished": now_iso(),
        })
    return jsonify({"url": url, "title": title, "tracks": tracks})


@app.route('/library')
def library():
    """Pins and the recent list (newest first), for the phone app."""
    return jsonify({"pins": progress.store.pins(), "recent": progress.store.recent()})


@app.route('/pin', methods=['POST'])
def pin():
    """Pin or unpin a link. Body: {"url", "title"?, "media_type"?, "pinned"?}; without "pinned" it toggles."""
    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()
    if not url:
        return jsonify({"error": "Missing url"}), 400
    pinned = data.get('pinned')
    if isinstance(pinned, str):
        pinned = pinned.strip().lower() in ('1', 'true', 'yes', 'on')
    if pinned is None:
        pinned = not progress.store.is_pinned(url)
    pins = progress.set_pin(url, bool(pinned), (data.get('title') or '').strip() or None,
                            (data.get('media_type') or '').strip() or None)
    return jsonify({"status": "ok", "url": url, "pinned": bool(pinned), "pins": pins})


@app.route('/history/remove', methods=['POST'])
def history_remove():
    """Remove a link from the recent list. Body: {"url", "media_type"?}; without media_type all its rows go."""
    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()
    if not url:
        return jsonify({"error": "Missing url"}), 400
    progress.remove_recent(url, (data.get('media_type') or '').strip() or None)
    return jsonify({"status": "ok", "recent": len(progress.store.recent())})


@app.route('/pins')
def pins():
    return jsonify(progress.store.pins())


@app.route('/cancel', methods=['POST'])
def cancel():
    """Drop all queued downloads and stop the running one."""
    dropped = 0
    while True:
        try:
            jobs.get_nowait()
        except queue.Empty:
            break
        jobs.task_done()
        dropped += 1
    busy = progress.snapshot()["status"] in ("extracting", "downloading", "processing")
    if busy:
        cancel_event.set()
    progress.update(force=True, queued=0)
    return jsonify({"status": "cancelling" if busy else "idle", "dropped": dropped})


@app.route('/download', methods=['POST'])
def download():
    data = request.get_json(silent=True) or {}
    url = (data.get('download_url') or data.get('url') or '').strip()
    media_type = data.get('media_type')

    if not url or media_type not in ("video", "audio", "stream"):
        return jsonify({"error": "Missing or invalid parameters"}), 400

    if media_type == "stream":
        # Kept for stream.sh compatibility; prefer POST /play. googlevideo.com
        # URLs need the returned http_headers or they answer 403.
        try:
            s = extract_stream(url)
        except StreamError as e:
            return jsonify({"error": "yt-dlp failed", "details": str(e)}), 500
        return jsonify({"status": "success", "stream_url": s["stream_url"], "http_headers": s["http_headers"],
                        "title": s["title"]})

    subfolder = request.args.get("subfolder", DEFAULT_SUBFOLDER)
    target_dir = os.path.join(MEDIA_PATH, subfolder, media_type)

    # Downloads run in the background so the caller (rest_command) returns
    # immediately; follow progress through the HA sensor or GET /status.
    job = {"id": uuid.uuid4().hex[:8], "url": url, "media_type": media_type, "target_dir": target_dir,
           "quality": data.get('quality')}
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
    threading.Thread(target=keep_sensor_published, daemon=True).start()
    app.run(host='0.0.0.0', port=PORT)
