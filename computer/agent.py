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

VERSION = "3.3"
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
SMOOTH = {"low": (960, 24, 1_500_000), "medium": (1280, 30, 3_500_000), "high": (1920, 30, 7_000_000),
          "game": (1280, 60, 10_000_000)}  # Game mode: 720p at 60 fps
SHARP["game"] = SHARP["medium"]
GAME_EVENTS = {"rel", "gbtn", "gkey", "gwheel", "release"}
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
    for k in ("supabase_url", "supabase_key", "ice_servers", "audio_device", "auto_update"):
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
# ---------------------------------------------------------------- game input
# Games read raw hardware-style input: relative mouse movement and keys held down by
# scan code. pyautogui only does absolute moves and quick key taps, so Game mode uses
# SendInput on Windows (and XTest on Linux) instead.

# Browser KeyboardEvent.code -> (Windows set-1 scan code, extended key?)
SCANCODES = {
    "Escape": (0x01, False), "Digit1": (0x02, False), "Digit2": (0x03, False), "Digit3": (0x04, False),
    "Digit4": (0x05, False), "Digit5": (0x06, False), "Digit6": (0x07, False), "Digit7": (0x08, False),
    "Digit8": (0x09, False), "Digit9": (0x0A, False), "Digit0": (0x0B, False), "Minus": (0x0C, False),
    "Equal": (0x0D, False), "Backspace": (0x0E, False), "Tab": (0x0F, False),
    "KeyQ": (0x10, False), "KeyW": (0x11, False), "KeyE": (0x12, False), "KeyR": (0x13, False),
    "KeyT": (0x14, False), "KeyY": (0x15, False), "KeyU": (0x16, False), "KeyI": (0x17, False),
    "KeyO": (0x18, False), "KeyP": (0x19, False), "BracketLeft": (0x1A, False), "BracketRight": (0x1B, False),
    "Enter": (0x1C, False), "ControlLeft": (0x1D, False),
    "KeyA": (0x1E, False), "KeyS": (0x1F, False), "KeyD": (0x20, False), "KeyF": (0x21, False),
    "KeyG": (0x22, False), "KeyH": (0x23, False), "KeyJ": (0x24, False), "KeyK": (0x25, False),
    "KeyL": (0x26, False), "Semicolon": (0x27, False), "Quote": (0x28, False), "Backquote": (0x29, False),
    "ShiftLeft": (0x2A, False), "Backslash": (0x2B, False),
    "KeyZ": (0x2C, False), "KeyX": (0x2D, False), "KeyC": (0x2E, False), "KeyV": (0x2F, False),
    "KeyB": (0x30, False), "KeyN": (0x31, False), "KeyM": (0x32, False), "Comma": (0x33, False),
    "Period": (0x34, False), "Slash": (0x35, False), "ShiftRight": (0x36, False),
    "NumpadMultiply": (0x37, False), "AltLeft": (0x38, False), "Space": (0x39, False), "CapsLock": (0x3A, False),
    "F1": (0x3B, False), "F2": (0x3C, False), "F3": (0x3D, False), "F4": (0x3E, False), "F5": (0x3F, False),
    "F6": (0x40, False), "F7": (0x41, False), "F8": (0x42, False), "F9": (0x43, False), "F10": (0x44, False),
    "NumLock": (0x45, False), "ScrollLock": (0x46, False),
    "Numpad7": (0x47, False), "Numpad8": (0x48, False), "Numpad9": (0x49, False), "NumpadSubtract": (0x4A, False),
    "Numpad4": (0x4B, False), "Numpad5": (0x4C, False), "Numpad6": (0x4D, False), "NumpadAdd": (0x4E, False),
    "Numpad1": (0x4F, False), "Numpad2": (0x50, False), "Numpad3": (0x51, False), "Numpad0": (0x52, False),
    "NumpadDecimal": (0x53, False), "IntlBackslash": (0x56, False), "F11": (0x57, False), "F12": (0x58, False),
    "NumpadEnter": (0x1C, True), "ControlRight": (0x1D, True), "NumpadDivide": (0x35, True),
    "AltRight": (0x38, True), "Home": (0x47, True), "ArrowUp": (0x48, True), "PageUp": (0x49, True),
    "ArrowLeft": (0x4B, True), "ArrowRight": (0x4D, True), "End": (0x4F, True), "ArrowDown": (0x50, True),
    "PageDown": (0x51, True), "Insert": (0x52, True), "Delete": (0x53, True),
    "MetaLeft": (0x5B, True), "MetaRight": (0x5C, True), "ContextMenu": (0x5D, True),
}

# Browser code -> X11 keysym name (Linux) / pyautogui key name (fallback)
def _keysym_name(code):
    if code.startswith("Key"):
        return code[3:].lower()
    if code.startswith("Digit"):
        return code[5:]
    if code.startswith("Numpad") and code[6:].isdigit():
        return "KP_" + code[6:]
    return {
        "Space": "space", "Enter": "Return", "Escape": "Escape", "Tab": "Tab", "Backspace": "BackSpace",
        "ShiftLeft": "Shift_L", "ShiftRight": "Shift_R", "ControlLeft": "Control_L", "ControlRight": "Control_R",
        "AltLeft": "Alt_L", "AltRight": "Alt_R", "MetaLeft": "Super_L", "MetaRight": "Super_R",
        "CapsLock": "Caps_Lock", "ArrowUp": "Up", "ArrowDown": "Down", "ArrowLeft": "Left", "ArrowRight": "Right",
        "Minus": "minus", "Equal": "equal", "BracketLeft": "bracketleft", "BracketRight": "bracketright",
        "Backslash": "backslash", "Semicolon": "semicolon", "Quote": "apostrophe", "Backquote": "grave",
        "Comma": "comma", "Period": "period", "Slash": "slash", "Home": "Home", "End": "End",
        "PageUp": "Prior", "PageDown": "Next", "Insert": "Insert", "Delete": "Delete",
    }.get(code, code if code.startswith("F") and code[1:].isdigit() else None)


PYAUTOGUI_KEYS = {"Space": "space", "Enter": "enter", "Escape": "esc", "Tab": "tab", "Backspace": "backspace",
                  "ShiftLeft": "shiftleft", "ShiftRight": "shiftright", "ControlLeft": "ctrlleft",
                  "ControlRight": "ctrlright", "AltLeft": "altleft", "AltRight": "altright",
                  "MetaLeft": "command" if IS_MAC else "winleft", "ArrowUp": "up", "ArrowDown": "down",
                  "ArrowLeft": "left", "ArrowRight": "right", "CapsLock": "capslock"}


class GameInput:
    """Relative mouse + held keys. Tracks what's held so everything can be released at once."""

    def __init__(self):
        self.keys = set()
        self.buttons = set()
        self.backend = "windows" if IS_WIN else "x11" if sys.platform.startswith("linux") else "basic"
        if self.backend == "windows":
            self._init_windows()

    # ---- Windows: SendInput
    def _init_windows(self):
        import ctypes
        # fixed-size types (same layout as the Windows headers: INPUT is 40 bytes on 64-bit)
        LONG, DWORD, WORD, UINT = ctypes.c_int32, ctypes.c_uint32, ctypes.c_uint16, ctypes.c_uint32
        ULONG_PTR = ctypes.c_size_t

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [("dx", LONG), ("dy", LONG), ("mouseData", DWORD),
                        ("dwFlags", DWORD), ("time", DWORD), ("dwExtraInfo", ULONG_PTR)]

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", WORD), ("wScan", WORD), ("dwFlags", DWORD),
                        ("time", DWORD), ("dwExtraInfo", ULONG_PTR)]

        class HARDWAREINPUT(ctypes.Structure):
            _fields_ = [("uMsg", DWORD), ("wParamL", WORD), ("wParamH", WORD)]

        class _U(ctypes.Union):
            _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", DWORD), ("u", _U)]

        self._ct, self._INPUT, self._U, self._MI, self._KI = ctypes, INPUT, _U, MOUSEINPUT, KEYBDINPUT
        if hasattr(ctypes, "windll"):
            self._send = ctypes.windll.user32.SendInput
            self._send.argtypes = [UINT, ctypes.POINTER(INPUT), ctypes.c_int]
            self._send.restype = UINT

    def _win_mouse(self, dx=0, dy=0, flags=0, data=0):
        inp = self._INPUT(type=0, u=self._U(mi=self._MI(dx=dx, dy=dy, mouseData=data & 0xFFFFFFFF,
                                                        dwFlags=flags, time=0, dwExtraInfo=0)))
        self._send(1, self._ct.byref(inp), self._ct.sizeof(inp))

    def _win_key(self, code, down):
        scan, ext = SCANCODES[code]
        flags = 0x0008 | (0 if down else 0x0002) | (0x0001 if ext else 0)  # SCANCODE | KEYUP | EXTENDED
        inp = self._INPUT(type=1, u=self._U(ki=self._KI(wVk=0, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)))
        self._send(1, self._ct.byref(inp), self._ct.sizeof(inp))

    # ---- Linux: XTest (also what the automated tests use)
    def _x11(self):
        if not hasattr(self, "_xd"):
            from Xlib import X, XK, display
            from Xlib.ext import xtest
            self._xd, self._X, self._XK, self._xtest = display.Display(), X, XK, xtest
        return self._xd

    # ---- public
    def move(self, dx, dy):
        dx, dy = int(max(-2000, min(2000, dx))), int(max(-2000, min(2000, dy)))
        if not dx and not dy:
            return
        if self.backend == "windows":
            self._win_mouse(dx, dy, 0x0001)  # MOUSEEVENTF_MOVE (relative)
        elif self.backend == "x11":
            d = self._x11()
            self._xtest.fake_input(d, self._X.MotionNotify, detail=True, x=dx, y=dy)  # detail=True: relative
            d.sync()
        else:
            pyautogui.moveRel(dx, dy)

    def button(self, b, down):
        if b not in BUTTONS:
            return
        (self.buttons.add if down else self.buttons.discard)(b)
        if self.backend == "windows":
            flag = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}[b]
            self._win_mouse(flags=flag[0] if down else flag[1])
        elif self.backend == "x11":
            d = self._x11()
            num = {"left": 1, "middle": 2, "right": 3}[b]
            self._xtest.fake_input(d, self._X.ButtonPress if down else self._X.ButtonRelease, num)
            d.sync()
        else:
            (pyautogui.mouseDown if down else pyautogui.mouseUp)(button=b)

    def wheel(self, notches):
        notches = max(-20, min(20, int(notches)))
        if not notches:
            return
        if self.backend == "windows":
            self._win_mouse(flags=0x0800, data=notches * 120)  # MOUSEEVENTF_WHEEL
        else:
            pyautogui.scroll(notches)

    def key(self, code, down):
        if code in self.keys and down:
            return  # already held
        if self.backend == "windows":
            if code not in SCANCODES:
                return
            self._win_key(code, down)
        elif self.backend == "x11":
            name = _keysym_name(code)
            if not name:
                return
            d = self._x11()
            kc = d.keysym_to_keycode(self._XK.string_to_keysym(name))
            if not kc:
                return
            self._xtest.fake_input(d, self._X.KeyPress if down else self._X.KeyRelease, kc)
            d.sync()
        else:
            name = PYAUTOGUI_KEYS.get(code) or _keysym_name(code)
            if not name or name.lower() not in pyautogui.KEYBOARD_KEYS:
                return
            (pyautogui.keyDown if down else pyautogui.keyUp)(name.lower())
        (self.keys.add if down else self.keys.discard)(code)

    def release_all(self):
        for code in list(self.keys):
            self.key(code, False)
        for b in list(self.buttons):
            self.button(b, False)


GAME = None  # created on first use, in the input thread


def handle_game(ev):
    global GAME
    if GAME is None:
        GAME = GameInput()
    t = ev.get("t")
    if t == "rel":
        GAME.move(ev.get("dx", 0), ev.get("dy", 0))
    elif t == "gbtn":
        GAME.button(ev.get("b", "left"), bool(ev.get("down")))
    elif t == "gkey":
        GAME.key(str(ev.get("code", "")), bool(ev.get("down")))
    elif t == "gwheel":
        GAME.wheel(ev.get("dy", 0))
    elif t == "release":
        GAME.release_all()


# ---------------------------------------------------------------- game controllers
# The website reads your controller with the browser's Gamepad API; here each one becomes a
# virtual Xbox 360 controller (ViGEmBus driver), so games see a real controller.

# Standard Gamepad button index -> Xbox button flag (6 and 7 are the analog triggers)
PAD_BUTTONS = [0x1000, 0x2000, 0x4000, 0x8000,   # A B X Y
               0x0100, 0x0200, None, None,       # LB RB (LT RT are analog)
               0x0020, 0x0010,                   # Back/View, Start/Menu
               0x0040, 0x0080,                   # left stick click, right stick click
               0x0001, 0x0002, 0x0004, 0x0008,   # D-pad up down left right
               0x0400]                           # Guide/Xbox/PS button


class Controllers:
    def __init__(self):
        self.pads = {}
        self.vg = None
        self.available, self.reason = self._probe()

    def _probe(self):
        if not IS_WIN:
            return False, "controllers work when the home computer runs Windows"
        try:
            import vgamepad  # importing connects to the ViGEmBus driver
            self.vg = vgamepad
            return True, "ready"
        except ImportError:
            return False, "controller support isn't included in this copy (pip install vgamepad)"
        except Exception:
            return False, ("the PC needs the free ViGEmBus controller driver once: on the PC, right-click the "
                           "Remote Screen tray icon → Install controller driver (or type c + Enter), then restart Remote Screen")

    @staticmethod
    def installer_path():
        try:
            import importlib.util
            spec = importlib.util.find_spec("vgamepad")
            base = os.path.dirname(spec.origin) if spec and spec.origin else None
        except Exception:
            base = None
        if not base:
            return None
        arch = "x64" if sys.maxsize > 2 ** 32 else "x86"
        path = os.path.join(base, "win", "vigem", "install", arch, f"ViGEmBusSetup_{arch}.msi")
        return path if os.path.exists(path) else None

    def install_driver(self):
        if self.available:
            log("The controller driver is already installed.")
            return
        path = self.installer_path()
        if not (IS_WIN and path):
            log("Couldn't find the controller driver installer. Download ViGEmBus from "
                "https://github.com/nefarius/ViGEmBus/releases and install it.")
            return
        log("Opening the controller driver installer. Click through it on this PC, then restart Remote Screen.")
        os.startfile(path)

    def update(self, ev):
        """Runs on the input thread. ev: {i, b (button bits), lt, rt (0-255), lx, ly, rx, ry (-32768..32767)}"""
        if not self.available:
            return
        i = int(ev.get("i", 0))
        if ev.get("gone"):
            self.remove(i)
            return
        pad = self.pads.get(i)
        if pad is None:
            if len(self.pads) >= 4:
                return
            pad = self.vg.VX360Gamepad()
            self.pads[i] = pad
            log(f"Controller {i + 1} plugged in on this PC (as an Xbox controller).")
        bits, flags = int(ev.get("b", 0)), 0
        for n, flag in enumerate(PAD_BUTTONS):
            if flag and bits & (1 << n):
                flags |= flag
        axis = lambda v: max(-32768, min(32767, int(v or 0)))
        trig = lambda v: max(0, min(255, int(v or 0)))
        pad.report.wButtons = flags
        pad.left_trigger(trig(ev.get("lt")))
        pad.right_trigger(trig(ev.get("rt")))
        pad.left_joystick(axis(ev.get("lx")), axis(ev.get("ly")))
        pad.right_joystick(axis(ev.get("rx")), axis(ev.get("ry")))
        pad.update()

    def remove(self, i):
        pad = self.pads.pop(i, None)
        if pad is not None:
            try:
                pad.reset()
                pad.update()
            except Exception:
                pass
            del pad  # unplugs the virtual controller
            log(f"Controller {i + 1} unplugged.")

    def remove_all(self):
        for i in list(self.pads):
            self.remove(i)


CONTROLLERS = None  # created in main()


# ---------------------------------------------------------------- graphics-card (hardware) video encoding
# aiortc encodes H.264 with libx264 on the processor. With the switch on, the same video is
# made by the graphics card instead (less delay, steadier 60 fps, less CPU), falling back to
# the processor automatically if no supported graphics card is found.
GPU = {"on": True, "active": None}
HW_H264 = (
    [("h264_nvenc", "NVIDIA graphics"), ("h264_amf", "AMD graphics"), ("h264_qsv", "Intel graphics"),
     ("h264_mf", "Windows graphics (Media Foundation)")] if IS_WIN else
    [("h264_videotoolbox", "Mac graphics")] if IS_MAC else
    [("h264_nvenc", "NVIDIA graphics")]
)
HW_OPTIONS = {
    "h264_nvenc": ({"preset": "p1", "tune": "ull", "zerolatency": "1", "rc": "cbr", "delay": "0",
                    "forced-idr": "1"}, "yuv420p"),
    "h264_amf": ({"usage": "ultralowlatency", "quality": "speed", "rc": "cbr"}, "yuv420p"),
    "h264_qsv": ({"preset": "veryfast", "async_depth": "1", "look_ahead": "0"}, "nv12"),
    "h264_mf": ({"rate_control": "cbr", "scenario": "display_remoting", "hw_encoding": "1"}, "nv12"),
    "h264_videotoolbox": ({"realtime": "1", "allow_sw": "0"}, "nv12"),
}
_hw_broken = set()


def make_h264(width, height, bitrate, use_gpu):
    """Open an H.264 encoder. Returns (codec, input pixel format, label)."""
    import av
    rate = fractions.Fraction(60, 1)
    if use_gpu:
        for name, label in HW_H264:
            if name in _hw_broken or name not in av.codecs_available:
                continue
            opts, pix = HW_OPTIONS[name]
            try:
                c = av.CodecContext.create(name, "w")
                c.width, c.height, c.bit_rate, c.pix_fmt = width, height, bitrate, pix
                c.framerate, c.time_base = rate, 1 / rate
                c.gop_size, c.max_b_frames = 600, 0
                c.options = dict(opts)
                try:
                    c.profile = "Baseline" if name != "h264_amf" else "Constrained Baseline"
                except Exception:
                    pass
                c.open()
                return c, pix, label
            except Exception as e:
                _hw_broken.add(name)  # don't retry a card that isn't there
                log(f"{label}: not available ({str(e)[:80]})")
    c = av.CodecContext.create("libx264", "w")
    c.width, c.height, c.bit_rate, c.pix_fmt = width, height, bitrate, "yuv420p"
    c.framerate, c.time_base = rate, 1 / rate
    c.options = {"level": "31", "tune": "zerolatency"}
    c.profile = "Baseline"
    return c, "yuv420p", "processor"


def _encode_frame_switchable(self, frame, force_keyframe):
    """Replacement for aiortc's H264Encoder._encode_frame that honours the graphics-card switch."""
    want = GPU["on"]
    if self.codec and (
        frame.width != self.codec.width or frame.height != self.codec.height
        or abs(self.target_bitrate - self.codec.bit_rate) / max(1, self.codec.bit_rate) > 0.1
        or getattr(self, "_rs_gpu", None) != want
    ):
        self.reset()
    if self.codec is None:
        self._rs_gpu = want
        self.codec, self._rs_pix, label = make_h264(frame.width, frame.height, self.target_bitrate, want)
        if GPU["active"] != label:
            log(f"Video encoder: {label}")
        GPU["active"] = label
        force_keyframe = True
    if frame.format.name != self._rs_pix:
        frame = frame.reformat(format=self._rs_pix)
    frame.pict_type = av_picture_type("I" if force_keyframe else "NONE")
    data = b"".join(bytes(p) for p in self.codec.encode(frame))
    if data:
        yield from self._split_bitstream(data)


def av_picture_type(name):
    import av
    pt = getattr(av.video.frame, "PictureType", None)
    return getattr(pt, name) if pt is not None else name


try:
    from aiortc.codecs import h264 as _aiortc_h264
    _aiortc_h264.H264Encoder._encode_frame = _encode_frame_switchable
except Exception as _e:  # keep streaming with aiortc's own encoder if its internals ever change
    print(f"(graphics-card switch unavailable: {_e})")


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
                "sound": {"available": SOUND.available, "detail": SOUND.reason},
                "controller": {"available": CONTROLLERS.available, "detail": CONTROLLERS.reason},
                "gpu": {"on": GPU["on"], "active": GPU["active"]}}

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
                    if ev.get("t") == "pad":
                        await asyncio.to_thread(CONTROLLERS.update, ev)
                    elif ev.get("t") in GAME_EVENTS:
                        await asyncio.to_thread(handle_game, ev)
                    else:
                        await asyncio.to_thread(handle, ev, session.geometry)
                except Exception as e:
                    log(f"Input error: {e}")

        async def gpu_status():
            sent = None
            while dc.readyState == "open":
                now = (GPU["on"], GPU["active"])
                if now != sent:
                    sent = now
                    dc.send(json.dumps({"t": "gpu", "on": GPU["on"], "active": GPU["active"]}))
                await asyncio.sleep(1)

        tasks = [asyncio.ensure_future(sharp_sender()), asyncio.ensure_future(input_worker()),
                 asyncio.ensure_future(gpu_status())]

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
            elif t == "gpu":
                GPU["on"] = bool(ev.get("v"))
                log("Graphics-card video " + ("on" if GPU["on"] else "off (using the processor)"))
            elif t == "game":
                on = bool(ev.get("v"))
                if on and session.quality != "game":
                    session.saved = (session.mode, session.quality)
                    session.mode, session.quality = "smooth", "game"
                elif not on and session.quality == "game":
                    session.mode, session.quality = getattr(session, "saved", ("smooth", "medium"))
                    inputs.put_nowait({"t": "release"})
                session.apply()
                log("Game mode " + ("on: raw mouse + held keys, 60 fps" if on else "off"))
            elif t == "sound":
                session.set_sound(ev.get("v"))
                log("Sound " + ("on" if session.sound else "off"))
            elif inputs.qsize() < 500:
                inputs.put_nowait(ev)

        @dc.on("close")
        def on_close():
            log("Viewer disconnected.")
            session.end()
            if GAME is not None:
                asyncio.ensure_future(asyncio.to_thread(handle_game, {"t": "release"}))  # no stuck keys
            if CONTROLLERS.pads:
                asyncio.ensure_future(asyncio.to_thread(CONTROLLERS.remove_all))
            for t in tasks:
                t.cancel()


# ---------------------------------------------------------------- automatic updates
# The app checks the repo's latest GitHub release. When a newer build is out it downloads it,
# checks the new copy runs (its --self-test), swaps it in and restarts, but only while nobody is
# connected. Turn off with "auto_update": false in config.json or the --no-update flag.
try:
    from build_info import BUILD  # written by the GitHub build; 0 when running from source
except Exception:
    BUILD = 0

UPDATE_URL = os.environ.get("RS_UPDATE_URL", "https://api.github.com/repos/Domuty/Jarvis/releases/latest")
UPDATE_ASSET = {"win": "RemoteScreen-Windows.exe", "mac": "RemoteScreen-Mac.zip", "linux": "RemoteScreen-Linux"}[
    "win" if IS_WIN else "mac" if IS_MAC else "linux"]
UPDATE_EVERY = 6 * 3600


class Updater:
    def __init__(self, http, host, cfg):
        self.http, self.host = http, host
        self.enabled = FROZEN and cfg.get("auto_update", True) and "--no-update" not in sys.argv
        self.exe = os.path.abspath(sys.executable)
        self.ready = None  # path of a downloaded, tested new build waiting to be swapped in
        self.ready_build = 0
        self.busy = False
        self.restart_args = None

    async def check(self, manual=False):
        """Look for a newer build; download and test it. Returns a short status string."""
        if not FROZEN:
            msg = "Running from source: update with  git pull  (automatic updates are for the app builds)."
            if manual:
                log(msg)
            return msg
        if self.busy:
            return "already checking"
        self.busy = True
        try:
            async with self.http.get(UPDATE_URL, headers={"Accept": "application/vnd.github+json",
                                                          "User-Agent": f"RemoteScreen/{VERSION}"},
                                     timeout=aiohttp.ClientTimeout(total=30)) as r:
                if r.status == 404:
                    raise RuntimeError("no public releases found (is the GitHub repo public?)")
                r.raise_for_status()
                rel = await r.json(content_type=None)
            tag = str(rel.get("tag_name", ""))
            latest = int(tag.rsplit("-", 1)[-1]) if tag.rsplit("-", 1)[-1].isdigit() else 0
            asset = next((a for a in rel.get("assets", []) if a.get("name") == UPDATE_ASSET), None)
            if latest <= BUILD or not asset:
                if manual:
                    log(f"Remote Screen is up to date (build {BUILD}).")
                return "up to date"
            if self.ready and self.ready_build >= latest:
                return "update ready"
            log(f"Downloading update: build {latest} (you have build {BUILD})…")
            new = await self._download(asset)
            log("Testing the update…")
            if not await self._self_test(new):
                os.remove(new)
                raise RuntimeError("the new build didn't pass its self-test; keeping this one")
            self.ready, self.ready_build = new, latest
            log(f"Update to build {latest} is ready. It installs the next time nobody is connected.")
            return "update ready"
        except Exception as e:
            if manual or str(e) != getattr(self, "last_error", None):
                log(f"Couldn't check for updates: {e}")
            self.last_error = str(e)
            return f"error: {e}"
        finally:
            self.busy = False

    async def _download(self, asset):
        folder = os.path.dirname(self.exe)
        part = os.path.join(folder, ".RemoteScreen-update.part")
        async with self.http.get(asset["browser_download_url"], headers={"User-Agent": f"RemoteScreen/{VERSION}"},
                                 timeout=aiohttp.ClientTimeout(total=1800)) as r:
            r.raise_for_status()
            total, got, shown = int(asset.get("size") or r.content_length or 0), 0, -1
            with open(part, "wb") as f:
                async for chunk in r.content.iter_chunked(1 << 20):
                    f.write(chunk)
                    got += len(chunk)
                    pct = got * 100 // total if total else -1
                    if pct >= 0 and pct // 25 != shown:
                        shown = pct // 25
                        log(f"  {pct}%")
        if total and got != total:
            raise RuntimeError(f"download incomplete ({got} of {total} bytes)")
        if UPDATE_ASSET.endswith(".zip"):
            import zipfile
            out = os.path.join(folder, ".RemoteScreen-update")
            with zipfile.ZipFile(part) as z:
                name = next(n for n in z.namelist() if n.rstrip("/").endswith("RemoteScreen"))
                with z.open(name) as src, open(out, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            os.remove(part)
            part = out
        else:
            final = os.path.join(folder, ".RemoteScreen-update" + (".exe" if IS_WIN else ""))
            os.replace(part, final)
            part = final
        if not IS_WIN:
            os.chmod(part, 0o755)
        return part

    async def _self_test(self, path):
        def run():
            flags = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW
            try:
                out = subprocess.run([path, "--self-test"], capture_output=True, text=True, timeout=180,
                                     creationflags=flags, stdin=subprocess.DEVNULL)
                return out.returncode == 0 and "self-test OK" in out.stdout
            except Exception:
                return False
        return await asyncio.get_running_loop().run_in_executor(None, run)

    def install_and_restart(self):
        """Swap the new build in and start it. Returns True if this process should now exit."""
        if not self.ready:
            return False
        try:
            old = self.exe + ".old"
            if os.path.exists(old):
                os.remove(old)
            os.replace(self.exe, old)        # a running program can be renamed, just not overwritten
            os.replace(self.ready, self.exe)
        except OSError as e:
            log(f"Couldn't install the update ({e}). Try moving Remote Screen to a folder like Documents.")
            self.ready = None
            return False
        log(f"Updated to build {self.ready_build}. Restarting…")
        self.restart_args = [self.exe] + [a for a in sys.argv[1:] if a != "--updated"] + ["--updated"]
        return True

    async def loop(self, stop):
        if not self.enabled:
            return
        await asyncio.sleep(20)  # let everything start first
        while not stop.is_set():
            await self.check()
            # install as soon as nobody is connected
            while self.ready and not stop.is_set():
                if self.host.pc is None and not self.host.paused:
                    if self.install_and_restart():
                        stop.set()
                        return
                    break
                await asyncio.sleep(30)
            try:
                await asyncio.wait_for(stop.wait(), timeout=UPDATE_EVERY)
            except asyncio.TimeoutError:
                pass


def clean_old_build():
    """After an update, remove the previous copy (it couldn't be deleted while it was running)."""
    if not FROZEN:
        return
    old = os.path.abspath(sys.executable) + ".old"
    for _ in range(10):
        try:
            if os.path.exists(old):
                os.remove(old)
            return
        except OSError:
            time.sleep(1)




def restart_into(args):
    """Start the updated build: a new window on Windows; on Mac/Linux replace this process in place."""
    sys.stdout.flush()
    if IS_WIN:
        subprocess.Popen(args, creationflags=0x00000010, close_fds=True)  # CREATE_NEW_CONSOLE
    else:
        os.execv(args[0], args)


# ---------------------------------------------------------------- tray icon + console controls
def tray_image(color):
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((4, 8, 60, 46), radius=6, fill=(30, 32, 38, 255), outline=color, width=5)
    d.rectangle((26, 46, 38, 54), fill=color)
    d.rounded_rectangle((16, 52, 48, 58), radius=3, fill=color)
    return img


COLORS = {"idle": (139, 143, 153, 255), "connected": (76, 211, 138, 255), "paused": (255, 107, 107, 255)}


def start_tray(loop, host, stop, updater=None):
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
        pystray.MenuItem("Install controller driver", lambda icon, item: CONTROLLERS.install_driver(),
                         visible=lambda item: not CONTROLLERS.available),
        pystray.MenuItem("Check for updates",
                         lambda icon, item: updater and asyncio.run_coroutine_threadsafe(updater.check(manual=True), loop)),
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


def start_console(loop, host, stop, updater=None):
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
            elif cmd in ("u", "update") and updater:
                asyncio.run_coroutine_threadsafe(updater.check(manual=True), loop)
            elif cmd in ("c", "controller"):
                CONTROLLERS.install_driver()
            elif cmd in ("q", "quit", "exit"):
                loop.call_soon_threadsafe(stop.set)
                return
            elif cmd:
                print("Commands:  d = disconnect everyone   a = allow again   c = install controller driver   "
                      "u = check for updates   q = quit")

    threading.Thread(target=run, daemon=True, name="console").start()


# ---------------------------------------------------------------- main
async def main():
    global SOUND, CONTROLLERS
    print(f"{APP_NAME} {VERSION}" + (f" (build {BUILD})" if BUILD else ""))
    if "--updated" in sys.argv:
        print("Updated successfully.")
    clean_old_build()
    cfg = load_config()
    SOUND = Sound(cfg.get("audio_device"))
    CONTROLLERS = Controllers()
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
        log("Controllers: " + ("ready" if CONTROLLERS.available else f"off — {CONTROLLERS.reason}"))

        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        host = Host(cfg)
        AWAKE.set(viewer_connected=False)
        updater = Updater(http, host, cfg)
        tray = start_tray(loop, host, stop, updater)
        start_console(loop, host, stop, updater)
        log("Keeping this computer awake while Remote Screen runs.")
        print("    Controls: " + ("tray icon near the clock, or type " if tray else "type ")
              + "d + Enter = disconnect everyone,  a + Enter = allow again,  u + Enter = check for updates,  q + Enter = quit")
        print("    Automatic updates: " + ("on" if updater.enabled else "off (running from source)" if not FROZEN else "off") + "\n")

        channel = Channel(http, cfg, auth, f"screen:{auth.user_id}", host.on_message)
        host.channel = channel
        auth.on_new_token = channel.send_new_token
        tasks = [asyncio.create_task(auth.keep_fresh()), asyncio.create_task(channel.run_forever()),
                 asyncio.create_task(updater.loop(stop))]
        try:
            await stop.wait()
        finally:
            for t in tasks:
                t.cancel()
            await host.close()
            AWAKE.release()
            if getattr(host, "_tray_stop", None):
                host._tray_stop()
            if updater.restart_args:
                global RESTART_ARGS
                RESTART_ARGS = updater.restart_args
            else:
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
    import av
    hw = [n for n, _ in HW_H264 if n in av.codecs_available]
    print("Graphics-card encoders built in: " + (", ".join(hw) or "none"), flush=True)
    codec, pix, label = make_h264(1280, 720, 4_000_000, True)
    print(f"Encoder chosen with the switch on (this machine): {label}", flush=True)
    if IS_WIN:
        try:
            import vgamepad  # noqa: F401
            print("Controller support: bundled, driver present", flush=True)
        except ImportError as e:
            raise AssertionError(f"controller support missing from the app: {e}")
        except Exception as e:
            print(f"Controller support: bundled (driver not installed on this machine: {e})", flush=True)
        assert Controllers.installer_path(), "controller driver installer missing from the app"
        print("Controller driver installer: bundled", flush=True)
    print(f"{APP_NAME} {VERSION} build {BUILD} self-test OK (H.264, VP8, Opus, JPEG)", flush=True)


RESTART_ARGS = None

if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
        os._exit(0)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        AWAKE.release()
        print("\nStopped.")
    if RESTART_ARGS:
        restart_into(RESTART_ARGS)
    elif FROZEN and IS_WIN:
        try:
            input("Press Enter to close.")
        except EOFError:
            pass
    sys.stdout.flush()
    os._exit(0)  # don't wait on the tray icon or idle worker threads
