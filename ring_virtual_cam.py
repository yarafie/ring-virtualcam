#!/usr/bin/env python3
"""
ring_virtual_cam.py - turn a Ring battery camera or doorbell into an always-on "virtual camera" for Frigate.

How it works
  * A single ffmpeg encoder runs forever and publishes a constant-fps RTSP stream (to go2rtc/mediamtx).
  * Normally it repeats the last picture it has (a still frame).
  * When ring-mqtt reports motion or a ding, it opens the ring-mqtt live RTSP stream for LIVE_SECONDS
    (extended by any new trigger) and feeds those frames instead.
  * When the live stream ends, the last live frame stays on screen until the next event.
  * Optionally, Ring snapshots (from ring-mqtt) refresh the still picture between events.
  * The last picture is saved to STATE_DIR so it survives restarts.
  * Optionally, the camera name and the capture time of the picture are drawn into the video.
  Frigate therefore always sees an unbroken stream and never has to reconnect.

Requires: ffmpeg in PATH (with drawtext for the overlay), and `pip install paho-mqtt` (v2.x).
All settings come from environment variables (see CONFIG below and the README).
"""
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time

import paho.mqtt.client as mqtt

# ---------------- CONFIG ----------------
MQTT_HOST = os.getenv("MQTT_HOST", "localhost")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_USER = os.getenv("MQTT_USER", "")
MQTT_PASS = os.getenv("MQTT_PASS", "")
RING_TOPIC = os.getenv("RING_TOPIC", "ring")             # ring-mqtt base topic (ring_topic in its config)
DEVICE_ID = os.getenv("RING_DEVICE_ID", "")             # ring-mqtt camera id, e.g. 54e019c6f241
LIVE_URL = os.getenv("RING_LIVE_URL", "")               # rtsp://ring-mqtt:8554/<DEVICE_ID>_live
OUT_URL = os.getenv("OUT_URL", "rtsp://localhost:8554/ring_camera")  # where to publish
W = int(os.getenv("WIDTH", "1280"))
H = int(os.getenv("HEIGHT", "720"))
FPS = int(os.getenv("FPS", "5"))
LIVE_SECONDS = int(os.getenv("LIVE_SECONDS", "45"))     # how long to stay live after the latest trigger
STATUS_EVERY = int(os.getenv("STATUS_EVERY", "15"))     # seconds between status lines
STATE_DIR = os.getenv("STATE_DIR", "/data")             # where the last frame is kept across restarts
OSD = os.getenv("OSD", "1") == "1"                      # burn name + timestamp into the picture
OSD_FONT = os.getenv("OSD_FONT", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")
OSD_SIZE = int(os.getenv("OSD_SIZE", "28"))
OSD_FILE = os.path.join(tempfile.mkdtemp(prefix="ringvc-"), "osd.txt")  # private dir, not shared /tmp
SNAPSHOTS = os.getenv("SNAPSHOTS", "1") == "1"          # refresh the still picture from Ring snapshots
MAX_SNAPSHOT_BYTES = 5 * 1024 * 1024                    # ignore oversized MQTT payloads
# ----------------------------------------

if not DEVICE_ID or not LIVE_URL:
    sys.exit("Set RING_DEVICE_ID and RING_LIVE_URL")

FRAME_SIZE = W * H * 3 // 2  # yuv420p


def log(msg):
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


def black_frame():
    return bytes([16]) * (W * H) + bytes([128]) * (W * H // 2)


CAMERA_NAME = os.getenv("CAMERA_NAME", DEVICE_ID)
OSD_NAME = os.getenv("OSD_NAME", CAMERA_NAME)           # name shown in the picture
FRAME_FILE = os.path.join(STATE_DIR, f"last_frame_{CAMERA_NAME}_{W}x{H}.yuv")
SOURCE_FILE = FRAME_FILE + ".source"  # "live" or "snapshot", so the label survives restarts


def osd_text():
    """Name plus the time the frame on screen was captured (so a frozen frame shows a frozen time)."""
    ft = S.frame_time
    if ft is None:
        return f"{OSD_NAME}  waiting for picture"
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ft))
    if S.frame_source == "snapshot":
        return f"{OSD_NAME}  {stamp}  snapshot"
    if time.time() - ft > 2:
        return f"{OSD_NAME}  {stamp}  last motion"
    return f"{OSD_NAME}  {stamp}"


def write_osd(text):
    tmp = OSD_FILE + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, OSD_FILE)  # atomic, so ffmpeg never reads a half-written file


def save_frame(frame, source):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = FRAME_FILE + ".tmp"
        with open(tmp, "wb") as f:
            f.write(frame)
        os.replace(tmp, FRAME_FILE)  # atomic, so a crash never leaves a half-written frame
        with open(SOURCE_FILE, "w") as f:
            f.write(source)
        log(f"saved {source} frame to {FRAME_FILE}")
    except OSError as e:
        log(f"could not save last frame: {e}")


def load_frame():
    try:
        with open(FRAME_FILE, "rb") as f:
            data = f.read()
        if len(data) == FRAME_SIZE:
            log(f"loaded last frame from {FRAME_FILE}")
            return data
        log("saved frame has the wrong size, ignoring it")
    except FileNotFoundError:
        log("no saved frame yet, starting black")
    except OSError as e:
        log(f"could not load saved frame: {e}")
    return None


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.frame = black_frame()
        self.have_live_frame = False
        self.frame_time = None  # when the frame on screen was captured
        self.frame_source = None  # "live" or "snapshot"
        self.live_until = 0.0
        self.live_thread = None
        self.frames_out = 0
        self.live_frames = 0
        self.events = 0
        self.stop = False


S = State()


# ---------- encoder (always running) ----------
def start_encoder():
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
    ]
    if OSD:
        cmd += ["-vf", (
            f"drawtext=fontfile={OSD_FONT}:textfile={OSD_FILE}:reload=1:expansion=none"
            f":fontsize={OSD_SIZE}:fontcolor=white:borderw=2:bordercolor=black"
            ":x=w-tw-20:y=h-th-20"
        )]
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
        "-g", str(FPS * 2), "-pix_fmt", "yuv420p",
        "-f", "rtsp", "-rtsp_transport", "tcp", OUT_URL,
    ]
    log(f"encoder: publishing {W}x{H}@{FPS} to {OUT_URL}")
    return subprocess.Popen(cmd, stdin=subprocess.PIPE)


# ---------- live reader (only during events) ----------
def live_reader():
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-rtsp_transport", "tcp", "-i", LIVE_URL,
        "-an", "-vf", f"scale={W}:{H},fps={FPS}",
        "-pix_fmt", "yuv420p", "-f", "rawvideo", "-",
    ]
    log("live: opening Ring live stream")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    got = 0
    try:
        while not S.stop and time.time() < S.live_until:
            buf = proc.stdout.read(FRAME_SIZE)
            if len(buf) < FRAME_SIZE:
                log("live: stream ended early")
                break
            with S.lock:
                S.frame = buf
                S.frame_time = time.time()
                S.frame_source = "live"
                S.have_live_frame = True
                S.live_frames += 1
            got += 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log(f"live: closed after {got} frames, holding last frame")
        if got:
            with S.lock:
                frame = S.frame
            save_frame(frame, "live")


def trigger(reason):
    with S.lock:
        S.events += 1
        S.live_until = time.time() + LIVE_SECONDS
        running = S.live_thread is not None and S.live_thread.is_alive()
        if not running:
            S.live_thread = threading.Thread(target=live_reader, daemon=True)
            S.live_thread.start()
    log(f"trigger: {reason} -> live until +{LIVE_SECONDS}s" + (" (extended)" if running else ""))


# ---------- snapshot as a starting picture ----------
def decode_jpeg(data):
    # The payload comes from MQTT, so treat it as untrusted: check size and that it looks like a
    # JPEG, and force ffmpeg's JPEG-only demuxer instead of letting it guess the format.
    if len(data) > MAX_SNAPSHOT_BYTES or not data.startswith(b"\xff\xd8"):
        log("snapshot: ignored payload that is not a JPEG or is too large")
        return None
    try:
        r = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "jpeg_pipe", "-i", "-",
             "-vf", f"scale={W}:{H}", "-frames:v", "1", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-"],
            input=data, capture_output=True, timeout=15, check=False,
        )
    except subprocess.TimeoutExpired:
        log("snapshot: decoding timed out")
        return None
    return r.stdout if len(r.stdout) == FRAME_SIZE else None


# ---------- MQTT ----------
def on_connect(client, userdata, flags, reason_code, properties):
    log(f"mqtt: connected ({reason_code})")
    client.subscribe(f"{RING_TOPIC}/+/camera/{DEVICE_ID}/motion/state")
    client.subscribe(f"{RING_TOPIC}/+/camera/{DEVICE_ID}/ding/state")
    client.subscribe(f"{RING_TOPIC}/+/camera/{DEVICE_ID}/snapshot/image")


def on_message(client, userdata, msg):
    if msg.topic.endswith("/snapshot/image"):
        live = S.live_thread is not None and S.live_thread.is_alive()
        # With SNAPSHOTS on, every snapshot refreshes the still picture; otherwise only
        # until we have any real frame. Never while live video is running.
        if live or (not SNAPSHOTS and S.have_live_frame):
            return
        f = decode_jpeg(msg.payload)
        if f:
            with S.lock:
                S.frame = f
                S.frame_time = time.time()
                S.frame_source = "snapshot"
                S.have_live_frame = True
            log("snapshot: still picture updated from Ring snapshot")
            save_frame(f, "snapshot")
        return
    if msg.payload.decode(errors="ignore").strip().upper() == "ON":
        kind = msg.topic.split("/")[-2]  # motion or ding
        trigger(kind)


def main():
    signal.signal(signal.SIGTERM, lambda *_: setattr(S, "stop", True))

    saved = load_frame()
    if saved:
        S.frame = saved
        S.have_live_frame = True  # a real saved frame beats Ring's snapshot
        S.frame_time = os.path.getmtime(FRAME_FILE)  # when it was captured
        try:
            with open(SOURCE_FILE) as f:
                S.frame_source = f.read().strip() or "live"
        except OSError:
            S.frame_source = "live"  # frames saved before this version were all live

    osd_current = osd_text()
    if OSD:
        write_osd(osd_current)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    if MQTT_USER:
        client.username_pw_set(MQTT_USER, MQTT_PASS)
    client.on_connect = on_connect
    client.on_message = on_message
    client.connect_async(MQTT_HOST, MQTT_PORT)
    client.loop_start()

    enc = start_encoder()
    interval = 1.0 / FPS
    next_tick = time.monotonic()
    last_status = 0.0

    try:
        while not S.stop:
            if enc.poll() is not None:
                log("encoder: exited, restarting in 2s")
                time.sleep(2)
                enc = start_encoder()
            if OSD:
                text = osd_text()
                if text != osd_current:
                    write_osd(text)
                    osd_current = text
            with S.lock:
                frame = S.frame
            try:
                enc.stdin.write(frame)
                enc.stdin.flush()
                S.frames_out += 1
            except (BrokenPipeError, OSError):
                pass  # handled by poll() on next loop

            now = time.time()
            if now - last_status >= STATUS_EVERY:
                live = S.live_thread is not None and S.live_thread.is_alive()
                mode = f"LIVE ({int(S.live_until - now)}s left)" if live else "STATIC"
                log(f"status: mode={mode} frames_out={S.frames_out} live_frames={S.live_frames} events={S.events}")
                last_status = now

            next_tick += interval
            delay = next_tick - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                next_tick = time.monotonic()  # fell behind; resync
    except KeyboardInterrupt:
        pass
    finally:
        S.stop = True
        client.loop_stop()
        try:
            enc.stdin.close()
        except OSError as e:
            log(f"encoder: error closing input: {e}")
        enc.terminate()
        log("stopped")


if __name__ == "__main__":
    main()
