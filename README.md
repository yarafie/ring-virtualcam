# ring-virtualcam

Use Ring battery cameras and doorbells in [Frigate](https://frigate.video), which normally needs a camera that streams 24/7.

Ring battery cameras only stream on demand. This bridge turns each one into an always-on **virtual camera**:

- **No activity:** it streams a still picture, the last thing the camera saw.
- **Motion or a ding:** it switches to the camera's live video for a set time.
- **After the event:** it freezes on the last live frame until the next one.
- **Between events (optional):** Ring's periodic snapshots refresh the still picture.
- **On screen:** the camera name and the time the picture was captured, with a `last motion` or `snapshot` label on stills.

Frigate sees one unbroken stream and never has to reconnect, so object detection, recording and review work as they do for any other camera.

It builds on [ring-mqtt](https://github.com/tsightler/ring-mqtt), which does the hard part of talking to Ring.

> **AI-assisted:** this project was designed and written with the help of an AI assistant (Claude, by Anthropic), then tested on a real setup with a Ring Stick Up Cam (battery), ring-mqtt, Frigate 0.18 and its built-in go2rtc. Review the code before you run it, as you would with any project.

## How it works

```
Ring cloud ──► ring-mqtt ──MQTT: motion / ding / snapshot──► ring_virtual_cam.py
                  │                                               │
                  └──RTSP: <id>_live (only during events)────────►│
                                                                  ▼
                                            constant 5 fps RTSP push ──► go2rtc ──► Frigate
```

- A single ffmpeg encoder runs all the time and pushes a constant-frame-rate stream to go2rtc (Frigate's built-in go2rtc works).
- The script subscribes to the camera's `motion` and `ding` topics in ring-mqtt. On a trigger, it opens ring-mqtt's live RTSP stream and feeds those frames to the encoder instead of the still picture.
- When the live time runs out, the reader closes, and the encoder keeps repeating the last frame.
- The last picture is saved to `/data`, so a restart shows it again instead of a black screen.

## Limitations

- **You miss the first few seconds.** The live stream only starts after Ring detects motion, and it takes about 5 to 8 seconds to come up. Someone who passes quickly may be gone by then. Ring's own recordings, available through ring-mqtt's `_event` stream with a Ring Protect subscription, still have the full event.
- **Battery.** Every event now also opens a live-view session, so expect faster drain than with Ring alone. Keep `LIVE_SECONDS` short and watch the battery sensor ring-mqtt provides. Snapshot Capture in the Ring app also costs some battery; longer intervals cost less.
- **Live view can block Ring alerts.** On battery cameras, a running live view can stop the camera from sending a new motion alert.
- **Snapshot quality.** Ring snapshots have a lower resolution than live video, so scaled-up stills look softer.
- **Snapshot times.** The time shown on a snapshot is when it *arrived* from ring-mqtt, not when Ring took it. Set ring-mqtt's snapshot interval to match the camera's Snapshot Capture frequency so the times stay accurate.

## Requirements

- [ring-mqtt](https://github.com/tsightler/ring-mqtt) running with cameras enabled, and its RTSP port reachable
- An MQTT broker (the one ring-mqtt uses)
- go2rtc (standalone, or the one built into Frigate) to receive the stream
- Docker with Compose

## Setup

### 1. Find the camera ID

Every Ring camera has an ID in ring-mqtt, a 12-character hex string. ring-mqtt logs it at startup next to the camera's name:

```
docker logs ring-mqtt 2>&1 | grep -i "front door" | grep -o 'camera/[0-9a-f]*' | sort -u
```

Or list every camera ring-mqtt has posted to the broker:

```
mosquitto_sub -h <broker> -t 'ring/+/camera/+/info/state' -v -W 5
```

### 2. Check that the live stream works

```
ffprobe -rtsp_transport tcp rtsp://<ring-mqtt host>:8554/<camera id>_live
```

It should print a `Stream #0:0: Video: h264 ...` line within about 10 seconds. If your ring-mqtt container maps its RTSP port to a different host port, use that port here and in `RING_LIVE_URL`.

### 3. Add an empty stream to go2rtc

The stream stays empty because the script pushes the video into it. In Frigate's config:

```yaml
go2rtc:
  streams:
    FrontDoor:
```

Restart Frigate (or go2rtc). The stream then appears in go2rtc's web page (port 1984) with no video yet.

### 4. Configure and start the container

Copy `docker-compose.example.yml` to `docker-compose.yml` and fill in the values in `<angle brackets>`, then:

```
docker compose up -d --build
```

```
docker logs -f ring-frontdoor
```

You should see:

```
no saved frame yet, starting black
encoder: publishing 1280x720@5 to rtsp://.../FrontDoor
mqtt: connected (Success)
status: mode=STATIC frames_out=1 live_frames=0 events=0
```

A status line every 15 seconds shows it's running.

### 5. Test with a fake motion event

```
mosquitto_pub -h <broker> -t 'ring/test/camera/<camera id>/motion/state' -m ON
```

The script listens for any location ID, so `test` works. In go2rtc's page or in Frigate, the camera should go live a few seconds later and freeze on the last frame when `LIVE_SECONDS` runs out. The log shows:

```
trigger: motion -> live until +20s
live: opening Ring live stream
live: closed after 70 frames, holding last frame
saved live frame to /data/last_frame_FrontDoor_1280x720.yuv
```

### 6. Add the camera to Frigate

See `frigate.example.yml`. The key parts:

- **Input:** use `rtsp://127.0.0.1:8554/<stream>` with `preset-rtsp-restream`.
- **Detect size:** set `detect` to 1280×720 at 5 fps, or whatever `WIDTH`, `HEIGHT` and `FPS` you chose. The script scales every camera to that size.
- **Motion mask:** mask the bottom strip where the overlay sits. Its clock changes every second during live video, and Frigate would count that as motion. The mask covers the full width, so it works for any name length. Only *motion* detection is affected; a person standing in the strip is still detected.

The mask format in the example (named masks) is for recent Frigate versions. Older versions take the coordinates as a plain `mask:` string.

### 7. Optional: turn on periodic snapshots

To refresh the still picture between events:

1. **Ring app:** on the camera, open **Device Settings → Snapshot Capture**, turn it on and choose a frequency.
2. **ring-mqtt:** on the camera's device page in Home Assistant, set **Snapshot Mode** to *All* (motion and interval) and **Snapshot Interval** to the same frequency, in seconds.

Each snapshot that arrives while the camera isn't live replaces the still picture, labeled `snapshot`. Press **Take Snapshot** on the device page to test it.

## Adding more cameras

1. Find the new camera's ID (step 1).
2. Copy the service block in the compose file and change the service name, `container_name`, `RING_DEVICE_ID`, `CAMERA_NAME`, `OSD_NAME`, `RING_LIVE_URL` and `OUT_URL`.
3. Add its empty go2rtc stream and its Frigate camera block.
4. Run `docker compose up -d --build`.

## Settings

All settings are environment variables.

| Variable | Default | Meaning |
|---|---|---|
| `RING_DEVICE_ID` | *(required)* | Camera ID in ring-mqtt |
| `RING_LIVE_URL` | *(required)* | ring-mqtt live stream, `rtsp://<host>:8554/<id>_live` |
| `OUT_URL` | `rtsp://localhost:8554/ring_camera` | Where to push the stream (a go2rtc stream) |
| `MQTT_HOST` | `localhost` | MQTT broker |
| `MQTT_PORT` | `1883` | MQTT port |
| `MQTT_USER` / `MQTT_PASS` | *(empty)* | Broker login, if it needs one |
| `RING_TOPIC` | `ring` | ring-mqtt base topic (`ring_topic` in its config) |
| `CAMERA_NAME` | the camera ID | Used for the saved-frame file name |
| `OSD_NAME` | `CAMERA_NAME` | Name drawn on the picture |
| `LIVE_SECONDS` | `45` | Live time after the latest trigger. Each new trigger restarts it |
| `WIDTH` / `HEIGHT` | `1280` / `720` | Output size. Everything is scaled to this |
| `FPS` | `5` | Output frame rate |
| `OSD` | `1` | `0` turns the name/time overlay off |
| `OSD_SIZE` | `28` | Overlay font size |
| `OSD_FONT` | DejaVu Sans Mono | Font file for the overlay |
| `SNAPSHOTS` | `1` | `0` stops Ring snapshots from replacing the still picture |
| `STATE_DIR` | `/data` | Where the last picture is saved |
| `STATUS_EVERY` | `15` | Seconds between status lines in the log |
| `TZ` | UTC | Time zone for logs and the overlay |

## Troubleshooting

- **No `trigger:` line on real motion.** Check that ring-mqtt publishes motion for the camera. Run `mosquitto_sub -h <broker> -t 'ring/+/camera/<id>/motion/state' -v` and walk past the camera.
- **`live: stream ended early` right after a trigger.** The Ring live stream didn't start in time, which is common with weak Wi-Fi on battery cameras. Check the camera's signal strength in ring-mqtt.
- **`encoder: exited, restarting in 2s`.** go2rtc or Frigate was restarting. The script reconnects on its own.
- **Frigate shows nothing.** Check that the go2rtc stream exists, that `OUT_URL` points to it, and that go2rtc's RTSP port is reachable from the container. If Docker publishes the port only on one IP address, use that address rather than `127.0.0.1`.
- **Overlay time is UTC.** Set `TZ` in the compose file.
- **A restart shows a black screen.** Check that `/data` is a volume, so the saved picture survives restarts.

## Security

What the code does to stay safe:

- **No shell.** ffmpeg runs from a fixed argument list, so no value can inject shell commands.
- **Snapshot payloads are treated as untrusted.** Anyone who can publish to the MQTT topic can send one, so the script ignores anything over 5 MB or not starting with a JPEG header, decodes only with ffmpeg's JPEG demuxer, and stops decoding after 15 seconds.
- **No root in the container.** It runs as an unprivileged user, and it writes only to `/data` and a private temporary folder.

What depends on your setup:

- **Lock down the MQTT broker.** Anyone who can publish to `ring/+/camera/<id>/motion/state` can start live-view sessions, which drains the battery. Give the broker a login, and set `MQTT_USER`/`MQTT_PASS`. The script doesn't support MQTT over TLS, so keep the broker on a trusted network.
- **Protect the RTSP streams.** ring-mqtt's live streams and go2rtc's RTSP port show the inside of your home. Set ring-mqtt's `livestream_user`/`livestream_pass` (and put them in `RING_LIVE_URL` as `rtsp://user:pass@host:8554/...`), and don't expose either port to the internet.
- **Secrets in environment variables.** Passwords in the compose file are visible to anyone who can run `docker inspect` on the host. If that matters to you, keep them in an `.env` file with tight permissions, which `.gitignore` already excludes.
- **Existing bind-mounted folders.** The container runs as UID 10001. If `/data` is a bind mount, or a volume created by an older root version, give that user write access with `sudo chown 10001 <folder>`.

The code was checked with [ruff](https://docs.astral.sh/ruff/)'s security rules (a port of Bandit):

```
ruff check --select S,B,F ring_virtual_cam.py
```

The only remaining warnings are S603/S607 on the ffmpeg calls. Those are expected: the arguments are a fixed list with no shell, and `ffmpeg` comes from the image's PATH.

## Credits

- [ring-mqtt](https://github.com/tsightler/ring-mqtt) by tsightler, which this project depends on
- [Frigate](https://frigate.video) and [go2rtc](https://github.com/AlexxIT/go2rtc)

This project is not affiliated with or endorsed by Ring or Amazon.

## License

MIT. See [LICENSE](LICENSE).
