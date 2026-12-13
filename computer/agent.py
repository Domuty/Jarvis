#!/usr/bin/env python3
"""
Remote Screen agent - runs on the computer you want to control.

It signs in to your Supabase project, waits for your website to call,
then streams this screen straight to your phone/browser (peer-to-peer
WebRTC) and applies the mouse and keyboard input it gets back.

SETUP:
    pip install aiohttp aiortc mss pillow pyautogui
    Fill in config.json (same folder), then:
    python agent.py

macOS: allow your Terminal (or Cursor) under System Settings > Privacy & Security >
       Screen Recording AND Accessibility, then restart it.
"""
import asyncio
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
    import pyautogui
    from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
    from PIL import Image
except ImportError as e:
    print(f"Missing package: {e.name}")
    print("Run:  pip install aiohttp aiortc mss pillow pyautogui")
    sys.exit(1)

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")

pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0
_MSS = getattr(mss, "MSS", None) or mss.mss

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform.startswith("win")
CHUNK = 32 * 1024  # data-channel message size for frame pieces

QUALITY = {"low": (960, 45, 8), "medium": (1366, 60, 12), "high": (1920, 75, 15)}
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
def grab(max_w, quality):
    with _MSS() as sct:
        shot = sct.grab(sct.monitors[1])
    img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    if img.width > max_w:
        img = img.resize((max_w, round(img.height * max_w / img.width)), Image.BILINEAR)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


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
        for s in self.cfg["ice_servers"]:
            servers.append(RTCIceServer(urls=s["urls"], username=s.get("username"),
                                        credential=s.get("credential")))
        pc = RTCPeerConnection(RTCConfiguration(iceServers=servers))
        self.pc = pc

        @pc.on("datachannel")
        def on_datachannel(dc):
            self.serve(dc)

        @pc.on("connectionstatechange")
        async def on_state():
            log(f"Viewer connection: {pc.connectionState}")
            if pc.connectionState in ("failed", "closed") and self.pc is pc:
                await self.close()

        await pc.setRemoteDescription(RTCSessionDescription(sdp=p["sdp"], type=p.get("type", "offer")))
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)  # aiortc gathers all ICE candidates here
        await self.channel.broadcast("answer", {
            "sid": self.sid, "sdp": pc.localDescription.sdp, "type": pc.localDescription.type,
        })
        log("Viewer is connecting…")

    def serve(self, dc):
        settings = {"w": 1366, "q": 60, "fps": 12}
        ack = asyncio.Event()
        ack.set()
        inputs = asyncio.Queue()

        async def sender():
            loop = asyncio.get_running_loop()
            while dc.readyState == "connecting":
                await asyncio.sleep(0.05)
            while dc.readyState == "open":
                try:
                    await asyncio.wait_for(ack.wait(), timeout=3)
                except asyncio.TimeoutError:
                    pass
                ack.clear()
                start = loop.time()
                frame = await asyncio.to_thread(grab, settings["w"], settings["q"])
                if dc.readyState != "open":
                    break
                n = math.ceil(len(frame) / CHUNK)
                dc.send(json.dumps({"t": "frame", "n": n, "size": len(frame)}))
                for i in range(n):
                    dc.send(frame[i * CHUNK:(i + 1) * CHUNK])
                await asyncio.sleep(max(0.0, 1 / settings["fps"] - (loop.time() - start)))

        async def input_worker():
            while True:
                ev = await inputs.get()
                try:
                    await asyncio.to_thread(handle, ev)
                except Exception as e:
                    log(f"Input error: {e}")

        tasks = [asyncio.ensure_future(sender()), asyncio.ensure_future(input_worker())]

        @dc.on("open")
        def on_open():
            log("Viewer connected. Streaming screen.")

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
                ack.set()
            elif t == "quality" and ev.get("v") in QUALITY:
                settings["w"], settings["q"], settings["fps"] = QUALITY[ev["v"]]
            elif inputs.qsize() < 500:
                inputs.put_nowait(ev)

        @dc.on("close")
        def on_close():
            log("Viewer disconnected.")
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
