#!/usr/bin/env python3
"""
Remote Screen - runs on the computer you want to control.

It signs in to your Supabase project, waits for your website to call, then
streams this computer's screen (and sound) straight to your phone/browser
(peer-to-peer WebRTC) and applies the mouse and keyboard input it gets back.

Picture modes (picked on the website):
    Smooth - real video (H.264/VP8), up to 30 fps.
    Sharp  - crisp still images, best for reading small text.

While it runs it also:
    - keeps the computer from going to sleep (and the screen on while someone is connected)
    - lets you pick which monitor to show
    - streams the computer's sound (Windows/Linux; Mac needs the free BlackHole driver)
    - has a "Disconnect everyone" control: tray icon on Windows, or type  d  + Enter

Run from source:  pip install -r requirements.txt  then  python agent.py
"""
import asyncio
import concurrent.futures
import fractions
import io
import itertools
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import types
import warnings

# pyautogui's optional "mouseinfo" helper exits on Linux without tkinter; it isn't needed.
sys.modules.setdefault("mouseinfo", types.ModuleType("mouseinfo"))

try:
    import aiohttp
    import mss
    import numpy as np
    import pyautogui
    from aiortc import (MediaStreamTrack, RTCConfiguration, RTCIceServer, RTCPeerConnection,
                        RTCSessionDescription, VideoStreamTrack)
    from av import AudioFrame, VideoFrame
    from PIL import Image, ImageDraw
except ImportError as e:
    print(f"Missing package: {e.name}")
    print("Run:  pip install -r requirements.txt")
    input("Press Enter to close.")
    sys.exit(1)

VERSION = "3.0"
APP_NAME = "Remote Screen"

# Your Supabase project. The publishable key is meant to be public.
DEFAULTS = {
    "supabase_url": "https://vjhhifqmypcqctdelvem.supabase.co",
    "supabase_key": "sb_publishable_n2FBtQt2pZqvD3Dz3MOVrA_ZZxXCboO",
    "ice_servers": [
        {"urls": "stun:stun.l.google.com:19302"},
        {"urls": "stun:stun.cloudflare.com:3478"},
    ],
}

FROZEN = getattr(sys, "frozen", False)
HERE = os.path.dirname(sys.executable if FROZEN else os.path.abspath(__file__))
IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform.startswith("win")

pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0
_MSS = getattr(mss, "MSS", None) or mss.mss

CHUNK = 32 * 1024  # data-channel message size for Sharp-mode frame pieces
# Sharp mode: (max width, JPEG quality, max fps)
SHARP = {"low": (960, 45, 10), "medium": (1366, 60, 20), "high": (1920, 75, 30)}
# Smooth mode: (max width, fps, max bitrate in bits/s)
SMOOTH = {"low": (960, 24, 1_500_000), "medium": (1280, 30, 3_500_000), "high": (1920, 30, 7_000_000)}
SHARP_IN_FLIGHT = 2
AUDIO_RATE, AUDIO_FRAME = 48000, 960  # 20 ms of 48 kHz stereo, what Opus wants

KEYMAP = {
    "Enter": "enter", "Backspace": "backspace", "Tab": "tab", "Escape": "esc",
    "ArrowUp": "up", "ArrowDown": "down", "ArrowLeft": "left", "ArrowRight": "right",
    "Delete": "delete", "Home": "home", "End": "end", "PageUp": "pageup",
    "PageDown": "pagedown", " ": "space", "Win": "command" if IS_MAC else "win",
}
MODS = {"ctrl": "ctrl", "alt": "option" if IS_MAC else "alt", "shift": "shift",
        "meta": "command" if IS_MAC else "win"}
BUTTONS = {"left", "right", "middle"}


def log(msg):
    print(time.strftime("[%H:%M:%S] ") + msg, flush=True)


# ---------------------------------------------------------------- config
def config_dir():
    if IS_WIN:
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "RemoteScreen")
    if IS_MAC:
        return os.path.expanduser("~/Library/Application Support/RemoteScreen")
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "remote-screen")


CONFIG_PATH = os.path.join(config_dir(), "config.json")


def load_config():
    os.makedirs(config_dir(), exist_ok=True)
    legacy = os.path.join(HERE, "config.json")  # where older versions kept it
    if not os.path.exists(CONFIG_PATH) and os.path.exists(legacy):
        shutil.copyfile(legacy, CONFIG_PATH)
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f))
    if not cfg.get("email") or not cfg.get("password") or "YOUR" in str(cfg.get("email")).upper():
        import getpass
        print("First-time setup. Use the email and password of your Remote Screen login.")
        cfg["email"] = input("Email: ").strip()
        cfg["password"] = getpass.getpass("Password (hidden while typing): ")
        save_login(cfg)
    cfg["supabase_url"] = cfg["supabase_url"].rstrip("/")
    return cfg


def save_login(cfg):
    stored = {"email": cfg["email"], "password": cfg["password"]}
    for k in ("supabase_url", "supabase_key", "ice_servers", "audio_device"):
        if k in cfg and cfg[k] != DEFAULTS.get(k):
            stored[k] = cfg[k]
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(stored, f, indent=2)
    print(f"Saved. (To sign in as someone else, delete {CONFIG_PATH})\n")


# ---------------------------------------------------------------- keep awake
class KeepAwake:
    """Stops the computer sleeping while this runs; keeps the screen on while someone watches."""

    ES_CONTINUOUS, ES_SYSTEM_REQUIRED, ES_DISPLAY_REQUIRED = 0x80000000, 0x00000001, 0x00000002

    def __init__(self):
        self.procs = {}

    def _spawn(self, key, args):
        if key in self.procs or not shutil.which(args[0]):
            return
        try:
            self.procs[key] = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass

    def _kill(self, key):
        p = self.procs.pop(key, None)
        if p:
            p.terminate()

    def set(self, viewer_connected):
        """Call from the main (asyncio) thread only: Windows ties this to the calling thread."""
        if IS_WIN:
            import ctypes
            flags = self.ES_CONTINUOUS | self.ES_SYSTEM_REQUIRED
            if viewer_connected:
                flags |= self.ES_DISPLAY_REQUIRED
            ctypes.windll.kernel32.SetThreadExecutionState(flags)
        elif IS_MAC:
            pid = str(os.getpid())
            self._spawn("system", ["caffeinate", "-i", "-w", pid])
            if viewer_connected:
                self._spawn("display", ["caffeinate", "-d", "-w", pid])
            else:
                self._kill("display")
        else:
            self._spawn("system", ["systemd-inhibit", "--what=sleep:idle", "--who=Remote Screen",
                                   "--why=Remote access is on", "sleep", "infinity"])

    def release(self):
        if IS_WIN:
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(self.ES_CONTINUOUS)
        for key in list(self.procs):
            self._kill(key)


AWAKE = KeepAwake()


# ---------------------------------------------------------------- monitors + capture
def list_monitors():
    with _MSS() as sct:
        mons = sct.monitors[1:]
    out = []
    for i, m in enumerate(mons):
        primary = m["left"] == 0 and m["top"] == 0
        out.append({"left": m["left"], "top": m["top"], "width": m["width"], "height": m["height"],
                    "primary": primary,
                    "label": f"Screen {i + 1}" + (" (main)" if primary else "") + f" · {m['width']}×{m['height']}"})
    if out and not any(m["primary"] for m in out):
        out[0]["primary"] = True
    return out


class Grabber:
    """Screen capture, always called from the single CAPTURE thread. On Windows the main
    monitor uses dxcam (DirectX, much faster) when it's installed; everything else uses mss."""

    def __init__(self):
        self.dx = None
        self.dx_failed = not IS_WIN
        self.sct = None
        self.monitors = []
        self.name = "mss"

    def refresh(self):
        self.monitors = list_monitors()
        return self.monitors

    def grab(self, index):
        if self.sct is None:
            self.sct = _MSS()
            self.refresh()
        mons = self.sct.monitors[1:]
        index = index if 0 <= index < len(mons) else 0
        m = mons[index]
        if m["left"] == 0 and m["top"] == 0 and not self.dx_failed:
            frame = self._grab_dx()
            if frame is not None:
                return frame
        shot = self.sct.grab(m)
        return np.frombuffer(shot.bgra, dtype=np.uint8).reshape(shot.height, shot.width, 4)

    def _grab_dx(self):
        try:
            if self.dx is None:
                import dxcam
                self.dx = dxcam.create(output_color="BGRA", processor_backend="numpy")
                self.name = "dxcam (fast)"
            frame = self.dx.grab(new_frame_only=False)
            return None if frame is None else np.ascontiguousarray(frame)
        except Exception:
            self.dx, self.dx_failed, self.name = None, True, "mss"
            return None


GRABBER = Grabber()
CAPTURE = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="capture")
ENCODE = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="encode")


def fit(w, h, max_w):
    if w > max_w:
        h = h * max_w / w
        w = max_w
    return int(w) // 2 * 2, int(h) // 2 * 2


def jpeg_from(arr, max_w, quality):
    h, w = arr.shape[:2]
    img = Image.frombuffer("RGBA", (w, h), arr, "raw", "BGRA", 0, 1).convert("RGB")
    tw, th = fit(w, h, max_w)
    if (tw, th) != (w, h):
        img = img.resize((tw, th), Image.BILINEAR)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def video_frame_from(arr, max_w):
    h, w = arr.shape[:2]
    tw, th = fit(w, h, max_w)
    return VideoFrame.from_ndarray(arr, format="bgra").reformat(width=tw, height=th, format="yuv420p")


def set_max_bitrate(bps):
    """aiortc caps video bitrate low by default (1.5-3 Mbps); raise it for screens."""
    for name in ("aiortc.codecs.vpx", "aiortc.codecs.h264"):
        try:
            mod = __import__(name, fromlist=["x"])
            mod.MAX_BITRATE = bps
            mod.DEFAULT_BITRATE = min(bps, 2_000_000)
        except Exception:
            pass


set_max_bitrate(SMOOTH["medium"][2])


# ---------------------------------------------------------------- sound
class Sound:
    """Records what the computer is playing (loopback) into a short buffer."""

    def __init__(self, device_hint=None):
        self.device_hint = device_hint
        self.available, self.reason = self._probe()
        self.lock = threading.Lock()
        self.buf = np.zeros((0, 2), dtype=np.float32)
        self.users = 0
        self.thread = None
        self.running = False

    def _find_device(self):
        import soundcard as sc
        hint = (self.device_hint or "").lower()
        if hint:
            for mic in sc.all_microphones(include_loopback=True):
                if hint in mic.name.lower():
                    return mic
        if IS_MAC:
            for mic in sc.all_microphones():
                if "blackhole" in mic.name.lower():
                    return mic
            return None
        speaker = sc.default_speaker()
        return sc.get_microphone(id=str(speaker.name), include_loopback=True)

    def _probe(self):
        try:
            warnings.simplefilter("ignore")
            import soundcard  # noqa: F401
        except Exception as e:
            return False, f"sound library not available ({e.__class__.__name__})"
        try:
            dev = self._find_device()
        except Exception as e:
            return False, f"couldn't open the speakers ({e})"
        if dev is None:
            if IS_MAC:
                return False, "Macs need the free BlackHole driver to share sound (see README)"
            return False, "no speakers found"
        return True, dev.name

    def start(self):
        self.users += 1
        if self.available and not self.running:
            self.running = True
            self.thread = threading.Thread(target=self._run, daemon=True, name="sound")
            self.thread.start()

    def stop(self):
        self.users = max(0, self.users - 1)
        if self.users == 0:
            self.running = False

    def _run(self):
        if IS_WIN:
            import ctypes
            ctypes.windll.ole32.CoInitializeEx(None, 0)
        try:
            dev = self._find_device()
            with dev.recorder(samplerate=AUDIO_RATE, channels=2, blocksize=AUDIO_FRAME) as rec:
                while self.running:
                    data = rec.record(numframes=None)
                    if data is None or len(data) == 0:
                        time.sleep(0.005)
                        continue
                    data = np.asarray(data, dtype=np.float32).reshape(-1, data.shape[-1] if data.ndim > 1 else 1)
                    if data.shape[1] == 1:
                        data = np.repeat(data, 2, axis=1)
                    with self.lock:
                        self.buf = np.concatenate([self.buf, data[:, :2]])[-AUDIO_RATE // 4:]  # keep ≤250 ms
        except Exception as e:
            log(f"Sound stopped: {e}")
            self.available, self.reason = False, str(e)
        finally:
            self.running = False

    def read(self, n):
        """Return n stereo frames as int16, padding with silence if not enough arrived yet."""
        with self.lock:
            take = self.buf[:n]
            self.buf = self.buf[n:]
            if len(self.buf) > AUDIO_RATE // 10:  # more than 100 ms behind: catch up
                self.buf = self.buf[-AUDIO_FRAME * 2:]
        if len(take) < n:
            take = np.concatenate([take, np.zeros((n - len(take), 2), dtype=np.float32)])
        return (np.clip(take, -1, 1) * 32767).astype(np.int16)


SOUND = None  # created in main()


# ---------------------------------------------------------------- input
def handle(ev, mon):
    """Apply one input event. x/y arrive as 0..1 fractions of the shown monitor."""
    t = ev.get("t")
    x = y = None
    if "x" in ev and "y" in ev:
        x = mon["left"] + min(max(float(ev["x"]), 0.0), 1.0) * (mon["width"] - 1)
        y = mon["top"] + min(max(float(ev["y"]), 0.0), 1.0) * (mon["height"] - 1)
    b = ev.get("b", "left")
    if b not in BUTTONS:
        b = "left"
    if t == "move" and x is not None:
        pyautogui.moveTo(x, y)
    elif t == "down" and x is not None:
        pyautogui.mouseDown(x, y, button=b)
    elif t == "up" and x is not None:
        pyautogui.mouseUp(x, y, button=b)
    elif t == "click" and x is not None:
        pyautogui.click(x, y, button=b, clicks=min(int(ev.get("n", 1)), 3))
    elif t == "scroll":
        notches = max(-50, min(50, int(ev.get("dy", 0))))
        if notches:
            if x is not None:
                pyautogui.moveTo(x, y)
            pyautogui.scroll(notches * (120 if IS_WIN else 1))
    elif t == "text":
        pyautogui.write(str(ev.get("s", ""))[:500])
    elif t == "key":
        raw = str(ev.get("k", ""))
        k = KEYMAP.get(raw, raw.lower())
        if k not in pyautogui.KEYBOARD_KEYS:
            return
        mods = [MODS[m] for m in ev.get("m", []) if m in MODS]
        pyautogui.hotkey(*mods, k) if mods else pyautogui.press(k)


# ---------------------------------------------------------------- Supabase auth
class Auth:
    def __init__(self, http, cfg):
        self.http, self.cfg = http, cfg
        self.token = self.refresh_token = self.user_id = None
        self.expires_at = 0
        self.on_new_token = None

    async def _token(self, grant, body):
        url = f"{self.cfg['supabase_url']}/auth/v1/token?grant_type={grant}"
        async with self.http.post(url, json=body, headers={"apikey": self.cfg["supabase_key"]}) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                raise RuntimeError(data.get("error_description") or data.get("msg") or str(data))
        self.token = data["access_token"]
        self.refresh_token = data["refresh_token"]
        self.expires_at = time.time() + int(data.get("expires_in", 3600))
        self.user_id = data["user"]["id"]

    async def login(self):
        await self._token("password", {"email": self.cfg["email"], "password": self.cfg["password"]})

    async def keep_fresh(self):
        while True:
            await asyncio.sleep(max(30, self.expires_at - time.time() - 300))
            try:
                await self._token("refresh_token", {"refresh_token": self.refresh_token})
            except Exception:
                await self.login()
            if self.on_new_token:
                await self.on_new_token()


# ---------------------------------------------------------------- Supabase Realtime (signaling)
class Channel:
    """Minimal Supabase Realtime client: one private broadcast channel."""

    def __init__(self, http, cfg, auth, name, on_message):
        self.http, self.cfg, self.auth = http, cfg, auth
        self.topic = f"realtime:{name}"
        self.on_message = on_message
        self.ws = None
        self.join_ref = None
        self.refs = itertools.count(1)

    async def _push(self, topic, event, payload, join_ref=None):
        if self.ws is None or self.ws.closed:
            return
        await self.ws.send_str(json.dumps({
            "topic": topic, "event": event, "payload": payload,
            "ref": str(next(self.refs)), "join_ref": join_ref,
        }))

    async def broadcast(self, event, payload):
        await self._push(self.topic, "broadcast",
                         {"type": "broadcast", "event": event, "payload": payload}, self.join_ref)

    async def send_new_token(self):
        await self._push(self.topic, "access_token", {"access_token": self.auth.token}, self.join_ref)

    async def run_forever(self):
        delay = 2
        while True:
            try:
                await self._run_once()
                delay = 2
            except Exception as e:
                log(f"Connection to Supabase lost ({e}). Retrying in {delay}s…")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def _run_once(self):
        base = self.cfg["supabase_url"].replace("https://", "wss://").replace("http://", "ws://")
        url = f"{base}/realtime/v1/websocket?apikey={self.cfg['supabase_key']}&vsn=1.0.0"
        async with self.http.ws_connect(url, heartbeat=None, max_msg_size=4 * 1024 * 1024) as ws:
            self.ws = ws
            self.join_ref = str(next(self.refs))
            await ws.send_str(json.dumps({
                "topic": self.topic, "event": "phx_join", "ref": self.join_ref, "join_ref": self.join_ref,
                "payload": {
                    "config": {"private": True, "broadcast": {"ack": False, "self": False},
                               "presence": {"key": ""}, "postgres_changes": []},
                    "access_token": self.auth.token,
                },
            }))

            async def heartbeat():
                while True:
                    await asyncio.sleep(25)
                    await self._push("phoenix", "heartbeat", {})

            hb = asyncio.create_task(heartbeat())
            try:
                async for msg in ws:
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        continue
                    m = json.loads(msg.data)
                    ev, p = m.get("event"), m.get("payload") or {}
                    if m.get("topic") != self.topic:
                        continue
                    if ev == "phx_reply" and m.get("ref") == self.join_ref:
                        if p.get("status") == "ok":
                            log("Online. Open your website to connect.")
                        else:
                            reason = (p.get("response") or {}).get("reason", p)
                            raise RuntimeError(f"Supabase refused the channel: {reason}. "
                                               "Did you run supabase.sql?")
                    elif ev == "broadcast":
                        try:
                            await self.on_message(p.get("event"), p.get("payload") or {})
                        except Exception as e:
                            log(f"Error handling {p.get('event')}: {e}")
                    elif ev == "system" and p.get("status") == "error":
                        log(f"Supabase: {p.get('message')}")
                    elif ev in ("phx_close", "phx_error"):
                        raise RuntimeError(ev)
            finally:
                hb.cancel()
                self.ws = None



class Session:
    """Settings for one connected viewer, changed live from the website."""

    def __init__(self):
        self.mode = "smooth"
        self.quality = "medium"
        self.monitor = next((i for i, m in enumerate(GRABBER.monitors) if m["primary"]), 0)
        self.sound = False
        self.smooth_on = asyncio.Event()
        self.sharp_on = asyncio.Event()
        self.sound_on = asyncio.Event()
        self.apply()

    @property
    def geometry(self):
        mons = GRABBER.monitors or list_monitors()
        return mons[self.monitor if self.monitor < len(mons) else 0]

    def apply(self):
        self.sharp_w, self.sharp_q, self.sharp_fps = SHARP[self.quality]
        self.video_w, self.video_fps, bitrate = SMOOTH[self.quality]
        set_max_bitrate(bitrate)
        (self.smooth_on.set if self.mode == "smooth" else self.smooth_on.clear)()
        (self.sharp_on.set if self.mode == "sharp" else self.sharp_on.clear)()

    def set_sound(self, on):
        on = bool(on) and SOUND.available
        if on == self.sound:
            return
        self.sound = on
        if on:
            SOUND.start()
            self.sound_on.set()
        else:
            SOUND.stop()
            self.sound_on.clear()

    def end(self):
        self.set_sound(False)
        self.smooth_on.clear()
        self.sharp_on.clear()


class ScreenTrack(VideoStreamTrack):
    """Video track that feeds the screen to the WebRTC encoder (Smooth mode)."""

    def __init__(self, session):
        super().__init__()
        self.session = session
        self.t0 = None
        self.due = None

    async def recv(self):
        s = self.session
        loop = asyncio.get_running_loop()
        if not s.smooth_on.is_set():
            self.due = None
            await s.smooth_on.wait()
        now = loop.time()
        if self.due is None or self.due < now - 0.2:
            self.due = now
        else:
            await asyncio.sleep(max(0.0, self.due - now))
        self.due += 1 / s.video_fps
        arr = await loop.run_in_executor(CAPTURE, GRABBER.grab, s.monitor)
        frame = await loop.run_in_executor(ENCODE, video_frame_from, arr, s.video_w)
        if self.t0 is None:
            self.t0 = loop.time()
        frame.pts = int((loop.time() - self.t0) * 90000)
        frame.time_base = fractions.Fraction(1, 90000)
        return frame


class SoundTrack(MediaStreamTrack):
    """Audio track: 20 ms chunks of the computer's sound, only while the viewer has it on."""
    kind = "audio"

    def __init__(self, session):
        super().__init__()
        self.session = session
        self.t0 = None
        self.pts = -AUDIO_FRAME
        self.due = None

    async def recv(self):
        loop = asyncio.get_running_loop()
        if not self.session.sound_on.is_set():
            self.due = None
            await self.session.sound_on.wait()
        now = loop.time()
        if self.t0 is None:
            self.t0 = now
        if self.due is None or self.due < now - 0.2:
            self.due = now
        else:
            await asyncio.sleep(max(0.0, self.due - now))
        self.due += AUDIO_FRAME / AUDIO_RATE
        data = SOUND.read(AUDIO_FRAME)
        frame = AudioFrame.from_ndarray(data.reshape(1, -1), format="s16", layout="stereo")
        frame.sample_rate = AUDIO_RATE
        # timestamps follow the clock so pauses don't make sound drift out of sync
        self.pts = max(self.pts + AUDIO_FRAME, int((loop.time() - self.t0) * AUDIO_RATE))
        frame.pts = self.pts
        frame.time_base = fractions.Fraction(1, AUDIO_RATE)
        return frame


class Host:
    def __init__(self, cfg):
        self.cfg = cfg
        self.channel = None
        self.pc = None
        self.dc = None
        self.session = None
        self.sid = None
        self.paused = False
        self.on_status = lambda state: None  # set by the tray icon

    # ---- controls (called from the tray/console via the event loop)
    async def disconnect_everyone(self):
        self.paused = True
        if self.dc and self.dc.readyState == "open":
            try:
                self.dc.send(json.dumps({"t": "kicked"}))
                await asyncio.sleep(0.2)
            except Exception:
                pass
        await self.close()
        if self.channel:
            await self.channel.broadcast("paused", {})
        log("Disconnected everyone. New connections are blocked until you allow them again.")
        self.on_status("paused")

    async def allow(self):
        if self.paused:
            self.paused = False
            log("Connections allowed again.")
        self.on_status("idle")

    # ---- signaling
    async def on_message(self, event, p):
        if event == "ping":
            await self.channel.broadcast("pong", {"name": socket.gethostname(), "paused": self.paused})
        elif event == "offer" and p.get("sdp"):
            if self.paused:
                await self.channel.broadcast("pong", {"name": socket.gethostname(), "paused": True})
                return
            await self.start_session(p)
        elif event == "bye" and p.get("sid") == self.sid:
            await self.close()

    async def close(self):
        if self.session:
            self.session.end()
            self.session = None
        if self.pc:
            pc, self.pc = self.pc, None
            await pc.close()
        self.dc = None
        AWAKE.set(viewer_connected=False)
        if not self.paused:
            self.on_status("idle")

    async def start_session(self, p):
        await self.close()
        self.sid = p.get("sid")
        servers = [RTCIceServer(urls=s["urls"], username=s.get("username"), credential=s.get("credential"))
                   for s in self.cfg["ice_servers"]]
        pc = RTCPeerConnection(RTCConfiguration(iceServers=servers))
        self.pc = pc
        await asyncio.get_running_loop().run_in_executor(CAPTURE, GRABBER.refresh)
        session = Session()
        self.session = session

        @pc.on("datachannel")
        def on_datachannel(dc):
            self.dc = dc
            self.serve(dc, session)

        @pc.on("connectionstatechange")
        async def on_state():
            log(f"Viewer connection: {pc.connectionState}")
            if pc.connectionState in ("failed", "closed") and self.pc is pc:
                await self.close()

        await pc.setRemoteDescription(RTCSessionDescription(sdp=p["sdp"], type=p.get("type", "offer")))
        kinds = {t.kind for t in pc.getTransceivers()}
        if "video" in kinds:
            pc.addTrack(ScreenTrack(session))
        else:
            session.mode = "sharp"
            session.apply()
        if "audio" in kinds:
            pc.addTrack(SoundTrack(session))
        await pc.setLocalDescription(await pc.createAnswer())
        await self.channel.broadcast("answer", {
            "sid": self.sid, "sdp": pc.localDescription.sdp, "type": pc.localDescription.type,
        })
        log("Viewer is connecting…")

    def info(self, session):
        return {"t": "info", "version": VERSION,
                "monitors": [m["label"] for m in GRABBER.monitors], "monitor": session.monitor,
                "sound": {"available": SOUND.available, "detail": SOUND.reason}}

    def serve(self, dc, session):
        inputs = asyncio.Queue()
        credits = {"n": SHARP_IN_FLIGHT}
        credit_back = asyncio.Event()

        async def sharp_sender():
            loop = asyncio.get_running_loop()
            while dc.readyState == "connecting":
                await asyncio.sleep(0.05)
            seq = 0
            while dc.readyState == "open":
                if not session.sharp_on.is_set():
                    await session.sharp_on.wait()
                    credits["n"] = SHARP_IN_FLIGHT
                while credits["n"] <= 0:
                    credit_back.clear()
                    try:
                        await asyncio.wait_for(credit_back.wait(), timeout=3)
                    except asyncio.TimeoutError:
                        credits["n"] = SHARP_IN_FLIGHT
                credits["n"] -= 1
                start = loop.time()
                arr = await loop.run_in_executor(CAPTURE, GRABBER.grab, session.monitor)
                jpg = await loop.run_in_executor(ENCODE, jpeg_from, arr, session.sharp_w, session.sharp_q)
                if dc.readyState != "open":
                    break
                if not session.sharp_on.is_set():
                    credits["n"] += 1
                    continue
                seq += 1
                n = math.ceil(len(jpg) / CHUNK)
                dc.send(json.dumps({"t": "frame", "n": n, "seq": seq}))
                for i in range(n):
                    dc.send(jpg[i * CHUNK:(i + 1) * CHUNK])
                await asyncio.sleep(max(0.0, 1 / session.sharp_fps - (loop.time() - start)))

        async def input_worker():
            while True:
                ev = await inputs.get()
                try:
                    await asyncio.to_thread(handle, ev, session.geometry)
                except Exception as e:
                    log(f"Input error: {e}")

        tasks = [asyncio.ensure_future(sharp_sender()), asyncio.ensure_future(input_worker())]

        def on_open():
            AWAKE.set(viewer_connected=True)
            log(f"Viewer connected. Capture: {GRABBER.name}. Sound: "
                + ("ready" if SOUND.available else f"off ({SOUND.reason})"))
            self.on_status("connected")
            dc.send(json.dumps(self.info(session)))

        # A channel the viewer created is usually already open by the time we get it.
        if dc.readyState == "open":
            on_open()
        else:
            dc.on("open", on_open)

        @dc.on("message")
        def on_message(m):
            if not isinstance(m, str):
                return
            try:
                ev = json.loads(m)
            except ValueError:
                return
            t = ev.get("t")
            if t == "ack":
                credits["n"] = min(SHARP_IN_FLIGHT, credits["n"] + 1)
                credit_back.set()
            elif t == "quality" and ev.get("v") in SHARP:
                session.quality = ev["v"]
                session.apply()
            elif t == "mode" and ev.get("v") in ("smooth", "sharp"):
                session.mode = ev["v"]
                session.apply()
            elif t == "monitor":
                try:
                    i = int(ev.get("v"))
                except (TypeError, ValueError):
                    return
                if 0 <= i < len(GRABBER.monitors):
                    session.monitor = i
                    log(f"Showing {GRABBER.monitors[i]['label']}")
            elif t == "sound":
                session.set_sound(ev.get("v"))
                log("Sound " + ("on" if session.sound else "off"))
            elif inputs.qsize() < 500:
                inputs.put_nowait(ev)

        @dc.on("close")
        def on_close():
            log("Viewer disconnected.")
            session.end()
            for t in tasks:
                t.cancel()


# ---------------------------------------------------------------- tray icon + console controls
def tray_image(color):
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((4, 8, 60, 46), radius=6, fill=(30, 32, 38, 255), outline=color, width=5)
    d.rectangle((26, 46, 38, 54), fill=color)
    d.rounded_rectangle((16, 52, 48, 58), radius=3, fill=color)
    return img


COLORS = {"idle": (139, 143, 153, 255), "connected": (76, 211, 138, 255), "paused": (255, 107, 107, 255)}


def start_tray(loop, host, stop):
    """Tray icon with Disconnect / Allow / Quit (Windows). Returns False if unavailable."""
    if not IS_WIN:
        return False  # Mac/Linux: the console controls cover it (pystray needs the main thread on macOS)
    try:
        import pystray
    except Exception:
        return False

    def call(coro_fn):
        return lambda icon, item: asyncio.run_coroutine_threadsafe(coro_fn(), loop)

    def quit_(icon, item):
        loop.call_soon_threadsafe(stop.set)

    icon = pystray.Icon("RemoteScreen", tray_image(COLORS["idle"]), f"{APP_NAME}: waiting", menu=pystray.Menu(
        pystray.MenuItem("Disconnect everyone", call(host.disconnect_everyone)),
        pystray.MenuItem("Allow connections", call(host.allow), enabled=lambda item: host.paused),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit Remote Screen", quit_),
    ))
    titles = {"idle": "waiting", "connected": "someone is connected", "paused": "paused (blocked)"}
    last = {"state": "idle"}

    def on_status(state):
        try:
            icon.icon = tray_image(COLORS[state])
            icon.title = f"{APP_NAME}: {titles[state]}"
            if state == "connected" and last["state"] != "connected" and icon.HAS_NOTIFICATION:
                icon.notify("Someone connected to this computer. Right-click the tray icon to disconnect.",
                            APP_NAME)
            last["state"] = state
            icon.update_menu()
        except Exception:
            pass

    try:
        icon.run_detached()
    except Exception:
        return False
    host.on_status = on_status
    stop_icon = icon.stop
    host._tray_stop = stop_icon
    return True


def start_console(loop, host, stop):
    def run():
        while True:
            try:
                line = input()
            except (EOFError, OSError):
                return
            cmd = line.strip().lower()
            if cmd in ("d", "disconnect"):
                asyncio.run_coroutine_threadsafe(host.disconnect_everyone(), loop)
            elif cmd in ("a", "allow"):
                asyncio.run_coroutine_threadsafe(host.allow(), loop)
            elif cmd in ("q", "quit", "exit"):
                loop.call_soon_threadsafe(stop.set)
                return
            elif cmd:
                print("Commands:  d = disconnect everyone   a = allow connections again   q = quit")

    threading.Thread(target=run, daemon=True, name="console").start()


# ---------------------------------------------------------------- main
async def main():
    global SOUND
    print(f"{APP_NAME} {VERSION}")
    cfg = load_config()
    SOUND = Sound(cfg.get("audio_device"))
    await asyncio.get_running_loop().run_in_executor(CAPTURE, GRABBER.refresh)
    async with aiohttp.ClientSession() as http:
        auth = Auth(http, cfg)
        try:
            await auth.login()
        except Exception as e:
            print(f"\nCouldn't sign in: {e}")
            if "credential" in str(e).lower() or "invalid" in str(e).lower():
                os.remove(CONFIG_PATH)
                print("Your saved login was removed. Start the program again to re-enter it.")
            return
        log(f"Signed in as {cfg['email']}.")
        log(f"Screens: {', '.join(m['label'] for m in GRABBER.monitors)}")
        log("Sound: " + (f"ready ({SOUND.reason})" if SOUND.available else f"off — {SOUND.reason}"))

        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        host = Host(cfg)
        AWAKE.set(viewer_connected=False)
        tray = start_tray(loop, host, stop)
        start_console(loop, host, stop)
        log("Keeping this computer awake while Remote Screen runs.")
        print("    Controls: " + ("tray icon near the clock, or type " if tray else "type ")
              + "d + Enter = disconnect everyone,  a + Enter = allow again,  q + Enter = quit\n")

        channel = Channel(http, cfg, auth, f"screen:{auth.user_id}", host.on_message)
        host.channel = channel
        auth.on_new_token = channel.send_new_token
        tasks = [asyncio.create_task(auth.keep_fresh()), asyncio.create_task(channel.run_forever())]
        try:
            await stop.wait()
        finally:
            for t in tasks:
                t.cancel()
            await host.close()
            AWAKE.release()
            if getattr(host, "_tray_stop", None):
                host._tray_stop()
            log("Stopped.")


def self_test():
    """Used by the automatic build: proves the packaged app has its video/audio encoders."""
    from aiortc.codecs import get_encoder
    from aiortc.rtcrtpparameters import RTCRtpCodecParameters
    arr = np.zeros((720, 1280, 4), dtype=np.uint8)
    frame = video_frame_from(arr, 1280)
    frame.pts, frame.time_base = 0, fractions.Fraction(1, 90000)
    for mime, rate in (("video/H264", 90000), ("video/VP8", 90000)):
        enc = get_encoder(RTCRtpCodecParameters(mimeType=mime, clockRate=rate))
        packets, _ = enc.encode(frame, force_keyframe=True)
        assert packets, mime
    audio = AudioFrame.from_ndarray(np.zeros((1, AUDIO_FRAME * 2), dtype=np.int16), format="s16", layout="stereo")
    audio.sample_rate, audio.pts, audio.time_base = AUDIO_RATE, 0, fractions.Fraction(1, AUDIO_RATE)
    enc = get_encoder(RTCRtpCodecParameters(mimeType="audio/opus", clockRate=48000, channels=2))
    assert enc.encode(audio)[0], "opus"
    jpeg_from(arr, 960, 60)
    print(f"{APP_NAME} {VERSION} self-test OK (H.264, VP8, Opus, JPEG)", flush=True)


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
        os._exit(0)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        AWAKE.release()
        print("\nStopped.")
    if FROZEN and IS_WIN:
        try:
            input("Press Enter to close.")
        except EOFError:
            pass
    sys.stdout.flush()
    os._exit(0)  # don't wait on the tray icon or idle worker threads
