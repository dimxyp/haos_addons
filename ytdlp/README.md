# 🎵 YouTube DL Add-on for Home Assistant

## ❗NOTE: The main download/extraction part is already covered by official [media_extractor](https://www.home-assistant.io/integrations/media_extractor)

This is a lightweight Flask-based add-on for Home Assistant using [`yt-dlp`](https://github.com/yt-dlp/yt-dlp) 

- ✅ Download **YouTube videos** as `.mp4`
- ✅ Download **YouTube audio** as `.mp3`
- ✅ Stream **YouTube audio directly to media_player** (e.g., Google Nest Mini)
- ✅ Live **download progress** in the `sensor.ytdlp_download` entity (playlists included)

---

## 📦 Features

| Feature          | Method           | Output                |
|------------------|------------------|------------------------|
| `video` download | REST             | Saved `.mp4` in `/media` folder |
| `audio` download | REST             | Saved `.mp3` in `/media` folder |
| `stream`         | Shell + API call | Plays on selected `media_player` |

---

## 🔌 Home Assistant Integration

### 🔁 Download via `rest_command`

Used for both `video` and `audio` downloads:

```yaml
rest_command:
  yt_dlp_download:
    url: "http://192.168.X.X:5903/download"  # add-on port
    method: POST
    content_type: "application/json"
    payload: '{"download_url": "{{ download_url }}", "media_type": "{{ media_type }}"}'
```
- download_url: full YouTube link
- media_type: either "video" or "audio"

📂 Downloaded files are saved to /media/ytdowns/video/ or /media/ytdowns/audio/ accordingly.

Downloads run in the background: the call returns `202 {"status": "queued", ...}` immediately and
further requests are queued and processed one at a time.

### 📊 Download progress (`sensor.ytdlp_download`)

The add-on pushes its progress to Home Assistant (through the Supervisor API) as
`sensor.ytdlp_download`. The state is the overall percentage (`0`-`100`, across all playlist items);
the attributes hold the details:

| Attribute | Example |
|-----------|---------|
| `status` | `idle`, `extracting`, `downloading`, `processing`, `finished`, `error`, `cancelled` |
| `message` | `Downloading 2/3: <title>`, `Converting to mp3 1/3: <title>`, `Done: 2 saved, 1 failed` |
| `title` / `playlist` | current video / playlist title |
| `item` / `items` | position in the playlist (`2` / `3`) |
| `item_percent` | progress of the current item |
| `downloaded` / `total` / `speed` / `eta` | `18.4 MB` / `42.0 MB` / `3.2 MB/s` / `0:07` |
| `completed` / `failed` / `errors` | counters and the last 5 error messages |
| `queued` | jobs waiting after the current one |

The same data is available at `GET http://<add-on-ip>:5903/status`.

> The entity is not stored by Home Assistant; the add-on checks every 30 seconds and recreates it
> after an HA restart.

Progress row for the downloader card below (needs [button-card](https://github.com/custom-cards/button-card));
add it as the last entry of the `entities` card. It stays hidden while the add-on is idle:

```yaml
- type: custom:button-card
  entity: sensor.ytdlp_download
  show_name: false
  show_icon: false
  show_state: false
  show_label: false
  tap_action:
    action: more-info
  extra_styles: >-
    @keyframes ytdl-stripes { from { background-position: 0 0; } to { background-position: 28px 0; } }
  styles:
    card:
      - background: none
      - box-shadow: none
      - border: none
      - padding: 0 0 4px 0
      - overflow: visible
    grid:
      - grid-template-areas: '"info"'
      - grid-template-columns: 1fr
    custom_fields:
      info:
        - justify-self: stretch
        - text-align: left
        - width: 100%
  custom_fields:
    info: |
      [[[
      var a = entity ? entity.attributes : {};
      var st = a.status || 'idle';
      if (st === 'idle') return '';
      var esc = function (s) { return String(s == null ? '' : s).replace(/[&<>"]/g, function (c) { return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]; }); };
      var pct = Math.max(0, Math.min(100, Number(entity.state) || 0));
      var colors = {queued: 'var(--secondary-text-color)', extracting: 'var(--info-color, #039be5)', downloading: 'var(--primary-color)', processing: 'var(--warning-color, #ff9800)', finished: 'var(--success-color, #43a047)', error: 'var(--error-color, #db4437)'};
      var labels = {queued: 'Queued', extracting: 'Fetching info', downloading: 'Downloading', processing: 'Processing', finished: 'Done', error: 'Failed'};
      var c = colors[st] || 'var(--primary-color)';
      var busy = st === 'extracting' || st === 'processing';
      var width = st === 'extracting' ? 100 : (st === 'error' && !a.completed ? 100 : pct);
      var fill = busy ? 'repeating-linear-gradient(45deg, rgba(255,255,255,.28) 0 10px, transparent 10px 20px) ' + c + ';animation:ytdl-stripes 1s linear infinite;background-size:28px 28px' : c;
      var head = labels[st] || st;
      if (st === 'processing' && a.message) head = a.message.split(':')[0];
      else if (a.items > 1) head += ' ' + a.item + '/' + a.items;
      if (st === 'finished' || st === 'error') head = a.message || head;
      var title = (st === 'finished' || st === 'error') ? (a.playlist || (a.items > 1 ? '' : a.title) || '') : (a.title || a.playlist || '');
      var meta = [];
      if (st === 'downloading') {
        if (a.downloaded && a.total) meta.push(a.downloaded + ' / ' + a.total);
        if (a.speed) meta.push(a.speed);
        if (a.eta) meta.push('ETA ' + a.eta);
      }
      if (a.queued) meta.push('+' + a.queued + ' queued');
      var err = '';
      if (a.errors && a.errors.length && (st === 'finished' || st === 'error')) {
        err = '<div style="margin-top:4px;font-size:11px;color:var(--error-color,#db4437);white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="' + esc(a.errors.join(' | ')) + '">⚠ ' + esc(a.errors[a.errors.length - 1]) + '</div>';
      }
      return '<div style="display:flex;align-items:baseline;gap:8px;font-size:13px;line-height:18px">'
        + '<span style="color:' + c + ';font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:1;min-width:0">' + esc(head) + '</span>'
        + '<span style="color:var(--primary-text-color);font-variant-numeric:tabular-nums;font-weight:500">' + (st === 'extracting' ? '' : Math.round(pct) + '%') + '</span></div>'
        + (title ? '<div style="font-size:12px;color:var(--secondary-text-color);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px">' + esc(title) + '</div>' : '')
        + '<div style="height:6px;border-radius:3px;background:var(--divider-color, rgba(127,127,127,.25));overflow:hidden;margin-top:6px">'
        + '<div style="height:100%;width:' + width + '%;border-radius:3px;background:' + fill + ';transition:width .6s ease"></div></div>'
        + (meta.length ? '<div style="font-size:11px;color:var(--secondary-text-color);margin-top:4px;font-variant-numeric:tabular-nums">' + esc(meta.join(' · ')) + '</div>' : '')
        + err;
      ]]]
```



### ▶️ Play on a speaker via `POST /play` (recommended)

The add-on resolves the stream and calls `media_player.play_media` itself through the Supervisor API,
so no shell script or long-lived token is needed. The result is published in the `play` attribute
of `sensor.ytdlp_download` (`status`: `resolving` / `playing` / `stopped` / `finished` / `error`, `title`,
`player`, `message`, and for playlists `playlist`, `index`, `count`).

Playlist links play track by track (up to 200): the first track starts right away and the add-on
starts the next one when the player finishes the current one; unavailable videos are skipped.
Stopping the player (or playing something else on it) ends the playlist.
`POST /play/next` skips to the next track, `{"step": -1}` goes back one.

`entity_id` can also be a list (or comma-separated) to play on several speakers at once: the stream is resolved once and sent to all of them, and playlists follow the first one. Cast speakers start a few hundred ms to seconds apart, so once all of them play the add-on pauses the ones ahead for exactly their lead (twice, using `media_position`) to line them up; for perfect sync use a Google Home speaker group (its `media_player`) instead.

```yaml
rest_command:
  yt_dlp_play:
    url: "http://192.168.X.X:5903/play"
    method: POST
    content_type: "application/json"
    payload: '{"url": "{{ url }}", "entity_id": "{{ entity_id }}"}'
    timeout: 60
  yt_dlp_cancel:
    url: "http://192.168.X.X:5903/cancel"
    method: POST
```

```yaml
# script: play a YouTube link on a speaker and report errors
yt_play:
  fields:
    url: {}
    player: {}
  sequence:
    - action: rest_command.yt_dlp_play
      data:
        url: "{{ url }}"
        entity_id: "{{ player }}"
      response_variable: resp
    - if: "{{ resp.status != 200 }}"
      then:
        - action: persistent_notification.create
          data:
            title: YouTube
            message: "{{ resp.content.error | default('Play failed') }}"
```

`POST /cancel` drops all queued downloads and stops the running one (status `cancelled`).

### 📌 Pinned links via `POST /pin`

```yaml
rest_command:
  yt_dlp_pin:
    url: "http://192.168.X.X:5903/pin"
    method: POST
    content_type: "application/json"
    payload: '{{ {"url": url, "title": title | default(""), "media_type": media_type | default("")} | to_json }}'
```

Body: `url` (required), `title`, `media_type`, `pinned` (`true`/`false`; without it the call toggles).
Pinned links are listed in the `pins` attribute of `sensor.ytdlp_library` (newest first, up to 50) and at `GET /pins`.

`POST /history/remove` with `{"url", "media_type"?}` removes a link from the recent list
(without `media_type` every entry of that link goes).

### 📱 Phone player API (aamusic app)

Used by the [aamusic](https://github.com/dimxyp/aaradio/tree/main/aamusic) Android / Android Auto app,
which reaches the add-on over the home LAN or a VPN:

| Endpoint | Description |
|----------|-------------|
| `GET /library` | `{"pins": [...], "recent": [...]}` (newest first) |
| `POST /expand` | Body `{"url", "record"?, "player"?}` → `{"title", "tracks": [{"id", "title", "duration", "thumbnail"}]}` for a video or a playlist (up to 200 tracks). With `"record": true` the link is added to the recent list as played on `player` (default `Phone`) |
| `GET /stream/<video id>` | The audio of one video (m4a when available). The add-on resolves it (cached for 3 hours) and relays it with `Range` support, because YouTube stream URLs only work from the IP that resolved them |

The ports are unauthenticated: keep them on the trusted LAN/VPN, never forward them to the Internet.

### ⚙️ Options

| Option | Default | Description |
|--------|---------|-------------|
| `port` | `5903` | HTTP port of the API |
| `subfolder` | `ytdowns` | Folder under `/media` for downloads (`?subfolder=` overrides it per request) |
| `video_quality` | `best` | Max video height: `best`, `2160`, `1440`, `1080`, `720`, `480` (`"quality"` in the request body overrides it) |
| `update_ytdlp_on_start` | `true` | Upgrade yt-dlp on every start, so YouTube changes don't break downloads. The installed version is in the sensor's `ytdlp_version` attribute, so an automation can restart the add-on when a new [yt-dlp release](https://github.com/yt-dlp/yt-dlp/releases) appears |
| `cookies_file` | `/share/ytdlp/cookies.txt` | Netscape cookies.txt from a logged-in browser; used when present (no restart needed). Fixes YouTube's "Sign in to confirm you're not a bot" (see below) |
| `speaker_latency` | `[]` | Extra audio delay of a speaker, as `media_player.x=0.3` (seconds). Used only when the same stream plays on several speakers, to line them up by ear: Cast speakers report their position in the stream, not when the sound comes out, and older models sound later |

`sensor.ytdlp_library` holds the recent list and the pins. Its state is the number of recent
entries and its `recent` attribute lists the last 50 downloads and plays (`title`, `url`,
`media_type` = `audio`/`video`/`play`, `status`, `player`, `finished`); older ones are deleted.
It changes only when the list does, and stays below the recorder's 16 KB attribute limit (the
oldest entries are left out of the entity if needed). `GET /status` also returns `recent` and `pins`.
Recent entries and pins are stored in a SQLite database (`/data/ytdlp.db`), so they survive restarts
and updates. Repeating the same link and action moves the entry to the top.

#### 🍪 YouTube cookies ("Sign in to confirm you're not a bot")

YouTube sometimes flags a home/server IP and then refuses every video without a logged-in session.
yt-dlp cannot log in with a username/password (OAuth no longer works), so it needs browser cookies:

1. Open a **private/incognito** window and sign in to YouTube (a spare Google account is safer:
   YouTube may block accounts used for downloading).
2. In the same tab open `https://www.youtube.com/robots.txt`.
3. Export the `youtube.com` cookies in Netscape format with an extension such as
   "Get cookies.txt LOCALLY", then **close the private window** (otherwise YouTube rotates the cookies).
4. Save the file as `share\ytdlp\cookies.txt` (Samba: `\\<ha-ip>\share\ytdlp\cookies.txt`).

The add-on picks up a new or updated file on the next request, without a restart. It works on a
copy in `/data`, so cookies that YouTube rotates are kept.

### 📡 Streaming via `shell_command` (legacy)

Still supported, but `POST /play` above replaces it.
Since rest_command does not support capturing response, streaming is handled via shell_command:

```yaml
shell_command:
  get_youtube_stream: /bin/bash -c "/config/youtube_dl/stream.sh {{url}} {{player}}"
```
- url: YouTube video URL
- player: media_player entity (e.g., media_player.living_room_speaker)


🔀 stream.sh Example
```
#!/bin/bash
HA_URL="https://192.168.X.X:8123" 
TOKEN="eyJ....."  # Replace with a valid Long-Lived Access Token

STREAM=$(curl -s -X POST http://<add-on-ip>:5903/download \
  -H "Content-Type: application/json" \
  -d "{\"download_url\": \"$1\", \"media_type\": \"stream\"}" | jq -r '.stream_url')

if [ "$STREAM" = "null" ] || [ -z "$STREAM" ]; then
  echo "Failed to get stream URL"
  exit 1
fi

curl -k -X POST "$HA_URL/api/services/media_player/play_media" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "entity_id": "'"$2"'",
    "media_content_id": "'"$STREAM"'",
    "media_content_type": "audio/mp4"
  }'


```
## 🎛️ Sample Lovelace Options

```
type: entities
entities:
  - entity: input_text.youtube_dl_url
    name: URL
  - type: custom:template-entity-row
    entity: input_boolean.ytdlptype
    name: |
      {{ 'Video' if is_state('input_boolean.ytdlptype', 'on') else 'Audio' }}
    icon: >
      {{ 'mdi:movie-open' if is_state('input_boolean.ytdlptype', 'on') else
      'mdi:music-note' }}
    toggle: true
    style: |
      :host {
        --state-icon-color: var(--primary-text-color);
        --state-icon-active-color: var(--primary-text-color);
      }
  - type: button
    entity: script.ytdlp
    tap_action:
      action: call-service
      service: script.ytdlp
    name: " "
    icon: none
title: " YT MP3 Downloader"
```
```
#script.ytdlp
alias: YT-DLP Download
sequence:
  - data:
      download_url: "{{ states('input_text.youtube_dl_url') }}"
      media_type: "{{ 'video' if is_state('input_boolean.ytdlptype', 'on') else 'audio' }}"
    action: rest_command.yt_dlp_download
mode: single
```
![image](https://github.com/user-attachments/assets/71f1a3dd-8767-42a9-a42b-02891e2a34d4)
![image](https://github.com/user-attachments/assets/0c0b2e90-0775-4ffc-9c34-e45051bc5c3a)

```
type: entities
entities:
  - entity: input_text.youtube_dl_stream
    name: URL
  - entity: input_select.youtube_stream_player
    name: "Player:"
    icon: mdi:play
  - type: button
    entity: script.stream_youtube_to_speaker
    tap_action:
      action: call-service
      service: script.stream_youtube_to_speaker
    name: " "
    icon: none
title: " YT Streamer"
```
```
#script.stream_youtube_to_speaker
alias: Stream YouTube to Speaker
sequence:
  - variables:
      url: "{{ states('input_text.youtube_dl_stream') }}"
      player: "{{ states('input_select.youtube_stream_player') }}"
  - data:
      url: "{{ url }}"
      player: "{{ player }}"
    action: shell_command.get_youtube_stream
mode: single

```
![image](https://github.com/user-attachments/assets/9b17d42a-5b41-4771-93e2-42d27d048a0c)


## 🧪 Sample API Payloads

✅ Download Audio:

```json
{
  "download_url": "https://www.youtube.com/watch?v=d......",
  "media_type": "audio"
}
```
✅ Stream Audio:
Used in stream.sh, returns direct audio URL:

```json
{
  "download_url": "https://www.youtube.com/watch?v=d......",
  "media_type": "stream"
}
```
🛡️ Security Tip
Use HTTPS and a Home Assistant Long-Lived Access Token when calling the media_player/play_media API.

🙌 Credits
Built with [yt-dlp](https://github.com/yt-dlp/yt-dlp)
