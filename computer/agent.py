#!/usr/bin/env python3
"""
Remote Screen agent - runs on the computer you want to control.

It signs in to your Supabase project, waits for your website to call,
then streams this screen straight to your phone/browser (peer-to-peer
WebRTC) and applies the mouse and keyboard input it gets back.

Two picture modes, picked on the website:
    Smooth - real video (H.264/VP8), up to 30 fps, adapts to the connection.
    Sharp  - crisp still images, best for reading small text.

SETUP:
    pip install -r requirements.txt      (Windows also: pip install dxcam  - faster capture)
    python agent.py                       (asks for your login the first time)

macOS: allow your Terminal (or Cursor) under System Settings > Privacy & Security >
       Screen Recording AND Accessibility, then restart it.
"""
import asyncio
import concurrent.futures
import fractions
import io
import itertools
import json
import math
import os
import socket
import sys
import time
import types

# pyautogui's optional "mouseinfo" helper exits on Linux without tkinter; it isn't needed.
sys.modules.setdefault("mouseinfo", types.ModuleType("mouseinfo"))

try:
    import aiohttp
    import mss
    import numpy as np
    import pyautogui
    from aiortc import (RTCConfiguration, RTCIceServer, RTCPeerConnection,
                        RTCSessionDescription, VideoStreamTrack)
    from av import VideoFrame
    from PIL import Image
except ImportError as e:
    print(f"Missing package: {e.name}")
    print("Run:  pip install -r requirements.txt")
    sys.exit(1)

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")

pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0
_MSS = getattr(mss, "MSS", None) or mss.mss

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform.startswith("win")
CHUNK = 32 * 1024  # data-channel message size for frame pieces

# Sharp mode: (max width, JPEG quality, max fps)
SHARP = {"low": (960, 45, 10), "medium": (1366, 60, 20), "high": (1920, 75, 30)}
# Smooth mode: (max width, fps, max bitrate in bits/s)
SMOOTH = {"low": (960, 24, 1_500_000), "medium": (1280, 30, 3_500_000), "high": (1920, 30, 7_000_000)}
SHARP_IN_FLIGHT = 2  # frames allowed on the way before waiting for the viewer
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


def first_run_setup():
    """Ask for the login once and save config.json next to this file."""
    example = os.path.join(HERE, "config.example.json")
    with open(example, encoding="utf-8") as f:
        cfg = json.load(f)
    import getpass
    print("First-time setup. Use the email and password of the user you added in Supabase.")
    cfg["email"] = input("Email: ").strip()
    cfg["password"] = getpass.getpass("Password (hidden while typing): ")
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    print("Saved to config.json. Delete that file to sign in as someone else.\n")


def load_config():
    if not os.path.exists(CONFIG_PATH):
        first_run_setup()
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    for k in ("supabase_url", "supabase_key", "email", "password"):
        if not cfg.get(k) or "YOUR" in str(cfg[k]).upper():
            sys.exit(f'Fill in "{k}" in config.json first.')
    cfg["supabase_url"] = cfg["supabase_url"].rstrip("/")
    cfg.setdefault("ice_servers", [{"urls": "stun:stun.l.google.com:19302"}])
    return cfg


# ---------------------------------------------------------------- screen + input
class Grabber:
    """Screen capture. Uses dxcam (DirectX, much faster) on Windows when installed,
    otherwise mss. Always called from the single CAPTURE thread below."""

    def __init__(self):
        self.dx = None
        self.sct = None
        self.name = "mss"

    def _init(self):
        if self.dx is None and self.sct is None:
            if IS_WIN:
                try:
                    import dxcam
                    self.dx = dxcam.create(output_color="BGRA", processor_backend="numpy")
                    if self.dx.grab(new_frame_only=False) is None:
                        raise RuntimeError("no frame")
                    self.name = "dxcam (fast)"
                except Exception:
                    self.dx = None
            if self.dx is None:
                self.sct = _MSS()

    def grab(self):
        """Return the primary screen as a BGRA numpy array (height, width, 4)."""
        self._init()
        if self.dx is not None:
            try:
                frame = self.dx.grab(new_frame_only=False)
                if frame is not None:
                    return np.ascontiguousarray(frame)
            except Exception:
                self.dx = None
                self.sct = _MSS()
                self.name = "mss"
        shot = self.sct.grab(self.sct.monitors[1])
        return np.frombuffer(shot.bgra, dtype=np.uint8).reshape(shot.height, shot.width, 4)


GRABBER = Grabber()
CAPTURE = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="capture")
ENCODE = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="encode")


def fit(w, h, max_w):
    """Scale (w, h) down to max_w wide, keeping even numbers for video."""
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
    frame = VideoFrame.from_ndarray(arr, format="bgra")
    return frame.reformat(width=tw, height=th, format="yuv420p")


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


def handle(ev):
    t = ev.get("t")
    W, H = pyautogui.size()
    x = y = None
    if "x" in ev and "y" in ev:
        x = min(max(float(ev["x"]), 0.0), 1.0) * (W - 1)
        y = min(max(float(ev["y"]), 0.0), 1.0) * (H - 1)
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


# ---------------------------------------------------------------- WebRTC host
class Session:
    """Settings for one connected viewer, changed live from the website."""

    def __init__(self):
        self.mode = "smooth"
        self.quality = "medium"
        self.smooth_on = asyncio.Event()
        self.sharp_on = asyncio.Event()
        self.apply()

    def apply(self):
        self.sharp_w, self.sharp_q, self.sharp_fps = SHARP[self.quality]
        self.video_w, self.video_fps, bitrate = SMOOTH[self.quality]
        set_max_bitrate(bitrate)
        (self.smooth_on.set if self.mode == "smooth" else self.smooth_on.clear)()
        (self.sharp_on.set if self.mode == "sharp" else self.sharp_on.clear)()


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
        arr = await loop.run_in_executor(CAPTURE, GRABBER.grab)
        frame = await loop.run_in_executor(ENCODE, video_frame_from, arr, s.video_w)
        if self.t0 is None:
            self.t0 = loop.time()
        frame.pts = int((loop.time() - self.t0) * 90000)
        frame.time_base = fractions.Fraction(1, 90000)
        return frame


class Host:
    def __init__(self, cfg):
        self.cfg = cfg
        self.channel = None
        self.pc = None
        self.sid = None

    async def on_message(self, event, p):
        if event == "ping":
            await self.channel.broadcast("pong", {"name": socket.gethostname()})
        elif event == "offer" and p.get("sdp"):
            await self.start_session(p)
        elif event == "bye" and p.get("sid") == self.sid:
            await self.close()

    async def close(self):
        if self.pc:
            pc, self.pc = self.pc, None
            await pc.close()

    async def start_session(self, p):
        await self.close()
        self.sid = p.get("sid")
        servers = []
        for srv in self.cfg["ice_servers"]:
            servers.append(RTCIceServer(urls=srv["urls"], username=srv.get("username"),
                                        credential=srv.get("credential")))
        pc = RTCPeerConnection(RTCConfiguration(iceServers=servers))
        self.pc = pc
        session = Session()

        @pc.on("datachannel")
        def on_datachannel(dc):
            self.serve(dc, session)

        @pc.on("connectionstatechange")
        async def on_state():
            log(f"Viewer connection: {pc.connectionState}")
            if pc.connectionState in ("failed", "closed") and self.pc is pc:
                await self.close()

        await pc.setRemoteDescription(RTCSessionDescription(sdp=p["sdp"], type=p.get("type", "offer")))
        if any(t.kind == "video" for t in pc.getTransceivers()):
            pc.addTrack(ScreenTrack(session))  # fills the viewer's video slot
        else:
            session.mode = "sharp"  # older website without video support
            session.apply()
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)  # aiortc gathers all ICE candidates here
        await self.channel.broadcast("answer", {
            "sid": self.sid, "sdp": pc.localDescription.sdp, "type": pc.localDescription.type,
        })
        log("Viewer is connecting…")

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
                # don't run ahead of the viewer: at most SHARP_IN_FLIGHT frames unacknowledged
                while credits["n"] <= 0:
                    credit_back.clear()
                    try:
                        await asyncio.wait_for(credit_back.wait(), timeout=3)
                    except asyncio.TimeoutError:
                        credits["n"] = SHARP_IN_FLIGHT
                credits["n"] -= 1
                start = loop.time()
                arr = await loop.run_in_executor(CAPTURE, GRABBER.grab)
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
                    await asyncio.to_thread(handle, ev)
                except Exception as e:
                    log(f"Input error: {e}")

        tasks = [asyncio.ensure_future(sharp_sender()), asyncio.ensure_future(input_worker())]

        @dc.on("open")
        def on_open():
            log(f"Viewer connected. Capture: {GRABBER.name}.")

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
                if session.mode != ev["v"]:
                    log(f"Picture mode: {ev['v']}")
                session.mode = ev["v"]
                session.apply()
            elif inputs.qsize() < 500:
                inputs.put_nowait(ev)

        @dc.on("close")
        def on_close():
            log("Viewer disconnected.")
            session.smooth_on.clear()
            for t in tasks:
                t.cancel()


async def main():
    cfg = load_config()
    async with aiohttp.ClientSession() as http:
        auth = Auth(http, cfg)
        try:
            await auth.login()
        except Exception as e:
            sys.exit(f"Couldn't sign in to Supabase: {e}\n"
                     "Check the email and password, or delete config.json and run again to re-enter them.")
        log(f"Signed in as {cfg['email']}.")
        host = Host(cfg)
        channel = Channel(http, cfg, auth, f"screen:{auth.user_id}", host.on_message)
        host.channel = channel
        auth.on_new_token = channel.send_new_token
        refresher = asyncio.create_task(auth.keep_fresh())
        try:
            await channel.run_forever()
        finally:
            refresher.cancel()
            await host.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nStopped.")
