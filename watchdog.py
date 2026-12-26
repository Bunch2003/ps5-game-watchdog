"""PS5 watchdog: watches the game video and pokes the Monstrix robots when an event shows up.

Usage:
    python watchdog.py                 # watch and react
    python watchdog.py --debug         # also show a preview window with live match scores
    python watchdog.py --dry-run       # detect and log, but don't contact the robots
    python watchdog.py --fire kill     # send one 'kill' event to the robots and exit
    python watchdog.py --connect-only  # only auto-start chiaki-ng when you're on your PS5
    python watchdog.py --install       # run in the background now and at every Windows sign-in
    python watchdog.py --stop          # stop the background watchdog
"""
import argparse
import json
import logging
import socket
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import cv2
import numpy as np
import requests

HERE = Path(__file__).resolve().parent
log = logging.getLogger("watchdog")


def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def normalize(frame, width):
    """Resize a frame to a fixed width so templates match no matter the window size."""
    h, w = frame.shape[:2]
    if w != width:
        frame = cv2.resize(frame, (width, round(h * width / w)), interpolation=cv2.INTER_AREA)
    return frame


# ---------------------------------------------------------------- frame sources

def crop_to_aspect(frame, aspect):
    """chiaki-ng keeps the PS5 picture at 16:9 and fills the rest of its window with
    black bars. Cut back to the centred 16:9 picture so screen positions line up."""
    if not aspect:
        return frame
    h, w = frame.shape[:2]
    if w / h > aspect * 1.01:          # bars left and right
        cw = int(round(h * aspect))
        x = (w - cw) // 2
        return frame[:, x:x + cw]
    if w / h < aspect / 1.01:          # bars top and bottom
        ch = int(round(w / aspect))
        y = (h - ch) // 2
        return frame[y:y + ch]
    return frame


class WindowSource:
    """Captures the chiaki-ng window itself (Windows only), not the screen, so other
    windows on top of it and parts pushed off-screen don't matter. It can't be
    minimized, because Windows stops drawing minimized windows.

    Methods, tried in this order with "capture_method": "auto":
      "wgc"         Windows Graphics Capture (what OBS uses), needs `pip install windows-capture`
      "printwindow" asks the window to draw itself into an image
      "screen"      the old way: grabs that area of the screen (window must be uncovered)"""

    METHODS = ("wgc", "printwindow", "screen")

    def __init__(self, title_starts_with, method="auto", aspect=16 / 9):
        import ctypes
        from ctypes import wintypes

        self.ctypes, self.wintypes = ctypes, wintypes
        self.user32 = ctypes.windll.user32
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # real pixels on scaled displays
        except Exception:
            pass
        self.prefix = title_starts_with.lower()
        self.aspect = aspect
        self.hwnd = None
        self.title = ""
        self.order = list(self.METHODS) if method == "auto" else [method]
        self.method = None
        self._wgc = None
        self._sct = None
        self._black_since = None

    # -- finding the window
    def _find(self):
        ctypes, wintypes, user32 = self.ctypes, self.wintypes, self.user32
        found = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def callback(hwnd, _):
            if user32.IsWindowVisible(hwnd):
                n = user32.GetWindowTextLengthW(hwnd)
                if n:
                    buf = ctypes.create_unicode_buffer(n + 1)
                    user32.GetWindowTextW(hwnd, buf, n + 1)
                    if buf.value.lower().startswith(self.prefix):
                        found.append((hwnd, buf.value))
                        return False
            return True

        user32.EnumWindows(callback, 0)
        return found[0] if found else (None, "")

    def _client_box(self):
        """Client area size and its offset inside the window's captured image."""
        ctypes, wintypes, user32 = self.ctypes, self.wintypes, self.user32
        rect = wintypes.RECT()
        user32.GetClientRect(self.hwnd, ctypes.byref(rect))
        pt = wintypes.POINT(0, 0)
        user32.ClientToScreen(self.hwnd, ctypes.byref(pt))
        frame = wintypes.RECT()
        try:  # the visible window bounds, without the invisible resize border
            ctypes.windll.dwmapi.DwmGetWindowAttribute(
                self.hwnd, 9, ctypes.byref(frame), ctypes.sizeof(frame))  # DWMWA_EXTENDED_FRAME_BOUNDS
        except Exception:
            user32.GetWindowRect(self.hwnd, ctypes.byref(frame))
        return rect.right, rect.bottom, pt.x - frame.left, pt.y - frame.top, pt

    # -- capture methods
    def _grab_wgc(self, w, h, ox, oy):
        if self._wgc is None or self._wgc.closed:
            self._wgc = _WgcCapture(self.title)
        img = self._wgc.latest()
        if img is None:
            return None
        if img.shape[0] >= oy + h and img.shape[1] >= ox + w:
            img = img[oy:oy + h, ox:ox + w]  # drop the title bar and borders
        return img

    def _grab_printwindow(self, w, h):
        ctypes, wintypes, user32 = self.ctypes, self.wintypes, self.user32
        gdi32 = ctypes.windll.gdi32
        hdc_win = user32.GetWindowDC(self.hwnd)
        hdc = gdi32.CreateCompatibleDC(hdc_win)
        bmp = gdi32.CreateCompatibleBitmap(hdc_win, w, h)
        old = gdi32.SelectObject(hdc, bmp)
        try:
            # PW_CLIENTONLY | PW_RENDERFULLCONTENT: just the client area, GPU content included
            if not user32.PrintWindow(self.hwnd, hdc, 1 | 2):
                return None

            class BITMAPINFOHEADER(ctypes.Structure):
                _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                            ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                            ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                            ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                            ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                            ("biClrImportant", wintypes.DWORD)]
            bi = BITMAPINFOHEADER()
            bi.biSize = ctypes.sizeof(bi)
            bi.biWidth, bi.biHeight = w, -h  # negative: rows top to bottom
            bi.biPlanes, bi.biBitCount = 1, 32
            buf = (ctypes.c_ubyte * (w * h * 4))()
            if not gdi32.GetDIBits(hdc, bmp, 0, h, buf, ctypes.byref(bi), 0):
                return None
            return np.frombuffer(buf, np.uint8).reshape(h, w, 4)[:, :, :3].copy()
        finally:
            gdi32.SelectObject(hdc, old)
            gdi32.DeleteObject(bmp)
            gdi32.DeleteDC(hdc)
            user32.ReleaseDC(self.hwnd, hdc_win)

    def _grab_screen(self, w, h, pt):
        if self._sct is None:
            import mss
            self._sct = mss.mss()
        shot = self._sct.grab({"left": pt.x, "top": pt.y, "width": w, "height": h})
        return np.ascontiguousarray(np.asarray(shot)[:, :, :3])

    def grab(self, method):
        """One frame with a specific method (used by --capture-test), or None."""
        w, h, ox, oy, pt = self._client_box()
        if w < 100 or h < 100:
            return None
        if method == "wgc":
            return self._grab_wgc(w, h, ox, oy)
        if method == "printwindow":
            return self._grab_printwindow(w, h)
        return self._grab_screen(w, h, pt)

    def _pick_method(self):
        for m in self.order:
            try:
                if m == "wgc":
                    import windows_capture  # noqa: F401
                self.method = m
                log.info("Capturing the chiaki-ng window with: %s", m)
                return
            except ImportError:
                log.info("Window capture '%s' not available (pip install windows-capture)", m)
        self.method = "screen"

    def read(self):
        user32 = self.user32
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            self.hwnd, self.title = self._find()
            if not self.hwnd:
                return None
            if self._wgc is not None:
                self._wgc.stop()
                self._wgc = None
        if user32.IsIconic(self.hwnd):  # minimized: Windows doesn't draw it
            return None
        if self.method is None:
            self._pick_method()
        try:
            img = self.grab(self.method)
        except Exception as e:
            log.warning("Capture with %s failed (%s); trying the next method", self.method, e)
            img = None
            self._next_method()
        if img is None:
            return None
        # A method that only ever returns black isn't working for this window.
        if img.max() < 8:
            self._black_since = self._black_since or time.time()
            if time.time() - self._black_since > 5:
                log.warning("Capture with %s only gives a black picture; trying the next method",
                            self.method)
                self._next_method()
            return None
        self._black_since = None
        return crop_to_aspect(img, self.aspect)

    def _next_method(self):
        if self._wgc is not None:
            self._wgc.stop()
            self._wgc = None
        i = self.order.index(self.method) if self.method in self.order else -1
        self.method = self.order[i + 1] if i + 1 < len(self.order) else "screen"
        self._black_since = None
        log.info("Capturing the chiaki-ng window with: %s", self.method)


class _WgcCapture:
    """Windows Graphics Capture of one window, via the windows-capture package.
    Frames arrive on a background thread; latest() returns the newest one."""

    def __init__(self, title):
        from windows_capture import WindowsCapture
        self.closed = False
        self._img = None
        self._lock = threading.Lock()
        self._control = None
        try:  # hiding the yellow capture border isn't allowed on every Windows version
            self._cap = WindowsCapture(cursor_capture=False, draw_border=False, window_name=title)
        except Exception:
            self._cap = WindowsCapture(cursor_capture=False, draw_border=None, window_name=title)

        @self._cap.event
        def on_frame_arrived(frame, capture_control):
            self._control = capture_control
            arr = getattr(frame, "frame_buffer", None)
            if arr is None and hasattr(frame, "to_numpy"):
                arr = frame.to_numpy()
            if arr is None:
                return
            arr = np.asarray(arr)
            img = np.ascontiguousarray(arr[:, :, :3]) if arr.ndim == 3 else None  # BGRA -> BGR
            with self._lock:
                self._img = img

        @self._cap.event
        def on_closed():
            self.closed = True

        if hasattr(self._cap, "start_free_threaded"):
            self._control = self._cap.start_free_threaded()
        else:
            threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            self._cap.start()
        except Exception as e:
            log.warning("Window capture stopped: %s", e)
        self.closed = True

    def latest(self):
        with self._lock:
            return self._img

    def stop(self):
        try:
            if self._control is not None:
                self._control.stop()
        except Exception:
            pass
        self.closed = True


class CaptureCardSource:
    """Reads a USB capture card, which shows up as a webcam."""

    def __init__(self, index, width=1280, height=720):
        self.index, self.size, self.cap = index, (width, height), None

    def _open(self):
        backend = cv2.CAP_DSHOW if sys.platform == "win32" else (
            cv2.CAP_AVFOUNDATION if sys.platform == "darwin" else cv2.CAP_ANY)
        cap = cv2.VideoCapture(self.index, backend)
        if not cap.isOpened():
            cap.release()
            return None
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))  # needed on USB 2.0
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.size[0])
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.size[1])
        return cap

    def read(self):
        if self.cap is None:
            self.cap = self._open()
            if self.cap is None:
                return None
        ok, frame = self.cap.read()
        if not ok:
            self.cap.release()
            self.cap = None
            return None
        return frame


class VideoFileSource:
    """Reads a saved clip (e.g. a PS5 capture) frame by frame, for testing."""

    def __init__(self, path):
        self.cap = cv2.VideoCapture(str(path))
        if not self.cap.isOpened():
            raise SystemExit(f"Couldn't open video {path}")
        self.fps = self.cap.get(cv2.CAP_PROP_FPS) or 30.0

    def read(self):
        ok, frame = self.cap.read()
        return frame if ok else None


def make_source(cfg):
    if cfg.get("source", "window") == "capture_card":
        return CaptureCardSource(int(cfg.get("capture_card_index", 1)))
    return WindowSource(cfg.get("window_title_starts_with", "chiaki-ng"),
                        method=cfg.get("capture_method", "auto"),
                        aspect=cfg.get("video_aspect", 16 / 9))



# ---------------------------------------------------------------- --save-hits

class HitSaver:
    """Saves --save-hits screenshots as JPGs, keeps the hits folder under a size cap
    by removing the oldest folders/files it made, and stops quietly if the disk is full."""

    def __init__(self, folder, max_mb=300, quality=85):
        self.folder, self.max_bytes, self.quality = Path(folder), int(max_mb * 1024 * 1024), int(quality)
        self.enabled, self._used = True, None

    def _entries(self):
        """Things the watchdog made in hits/, oldest first, with their size."""
        out = []
        if not self.folder.exists():
            return out
        for p in self.folder.iterdir():
            try:
                files = [p] if p.is_file() else [f for f in p.rglob("*") if f.is_file()]
                size = sum(f.stat().st_size for f in files)
                out.append((p.stat().st_mtime, p, size))
            except OSError:
                pass
        return sorted(out)

    def _make_room(self, need):
        if self._used is None:
            self._used = sum(e[2] for e in self._entries())
        if self._used + need <= self.max_bytes:
            return
        for _, p, size in self._entries():
            if self._used + need <= self.max_bytes:
                break
            try:
                if p.is_file():
                    p.unlink()
                else:
                    for f in sorted(p.rglob("*"), reverse=True):
                        f.unlink() if f.is_file() else f.rmdir()
                    p.rmdir()
                self._used -= size
            except OSError:
                pass

    def save(self, path, frame):
        """Write one frame as a JPG. Returns False (and turns saving off) if it can't."""
        if not self.enabled or frame is None:
            return False
        path = Path(path).with_suffix(".jpg")
        try:
            ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, self.quality])
            if not ok:
                raise OSError("couldn't encode the image")
            self._make_room(len(buf))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(buf.tobytes())  # also raises when the disk is full
            self._used = (self._used or 0) + len(buf)
            return True
        except OSError as e:
            self.enabled = False
            log.warning("Couldn't save screenshots (%s; is the disk full?). --save-hits is paused, "
                        "detection keeps running. Clear out the hits folder and restart to save again.", e)
            return False


# ---------------------------------------------------------------- detection

def video_state(frame):
    """Is the chiaki-ng picture OK? Returns "ok", "broken" or "dark".

    The decoding glitch first loses the green channel: dark reds and blues and no
    white at all, not even HUD text ("broken"). Measured on real clips, the glitch
    has a green ratio of 0-0.25 and ~0% white pixels; normal Fortnite frames never
    went below 0.57 and 0.46%. It can then sink to an almost black picture ("dark"),
    which on its own could also be a short fade or loading screen, so the caller
    should only act on "dark" if it lasts a long time."""
    small = cv2.resize(frame, (320, 180), interpolation=cv2.INTER_AREA).astype(np.float32)
    b, g, r = small[..., 0].mean(), small[..., 1].mean(), small[..., 2].mean()
    white = float((small.min(axis=2) > 150).mean())
    if white >= 0.002:
        return "ok"  # real screens always have some white (text, HUD, icons)
    top = max(r, g, b)
    if top < 12:
        return "dark"
    # A dim but normal screen has red, green and blue at similar levels; the glitch
    # keeps red and/or blue but almost no green.
    return "broken" if g / max(r, b, 1e-6) < 0.4 else "ok"


def video_looks_broken(frame):
    return video_state(frame) == "broken"


class BadVideoWatch:
    """Decides when chiaki-ng's picture has been bad long enough to reconnect.
    A colour-glitched ("broken") picture counts after `broken_s`; an almost black one
    with no text only after `dark_s`, since a fade or loading screen can be black for
    a moment. Glitched video flashes a clean-looking frame now and then, so it has to
    look fine for a whole second before the timer resets. Returns "ok", "bad" (skip
    this frame) or "reconnect"."""

    def __init__(self, broken_s=4.0, dark_s=15.0):
        self.broken_s, self.dark_s = broken_s, dark_s
        self.bad_since = None
        self.saw_broken = False
        self.ok_since = None

    def update(self, frame, now):
        if self.broken_s <= 0:
            return "ok"  # turned off
        state = video_state(frame)
        if state == "ok":
            self.ok_since = self.ok_since or now
            if self.bad_since is None or now - self.ok_since >= 1.0:
                self.bad_since, self.saw_broken = None, False
                return "ok"
            return "bad"
        self.ok_since = None
        self.bad_since = self.bad_since or now
        self.saw_broken = self.saw_broken or state == "broken"
        limit = self.broken_s if self.saw_broken else self.dark_s
        if now - self.bad_since >= limit:
            self.bad_since, self.saw_broken = None, False
            return "reconnect"
        return "bad"


_group_last = {}

# OpenCV HSV ranges: (hue lo, hue hi, min saturation, min brightness)
COLOURS = {
    "blue": (95, 115, 120, 150),
    "green": (28, 75, 120, 140),
    "yellow": (18, 35, 120, 150),
}


def colour_fraction(frame, box, colour):
    """Fraction of pixels in box (x0, y0, x1, y1 as fractions of the frame) that are
    the named colour."""
    h, w = frame.shape[:2]
    x0, y0, x1, y1 = int(box[0] * w), int(box[1] * h), int(box[2] * w), int(box[3] * h)
    hsv = cv2.cvtColor(frame[y0:y1, x0:x1], cv2.COLOR_BGR2HSV).astype(np.int16)
    lo, hi, smin, vmin = COLOURS[colour]
    m = ((hsv[..., 0] >= lo) & (hsv[..., 0] <= hi) & (hsv[..., 1] >= smin) & (hsv[..., 2] >= vmin))
    return float(m.mean()) if m.size else 0.0


class Event:
    """One thing to watch for: a template image inside a region of the screen."""

    def __init__(self, cfg):
        self.name = cfg["name"]
        self.threshold = float(cfg.get("threshold", 0.8))
        self.rearm_below = self.threshold - float(cfg.get("rearm_margin", 0.15))
        self.cooldown = float(cfg.get("cooldown_s", 3))
        self.roi = cfg.get("roi", [0, 0, 1, 1])  # x, y, width, height as fractions of the frame
        self.urls = cfg.get("urls", [])
        self.method = cfg.get("method", "GET").upper()
        # Only watch for this while playing one of these games (empty = any game).
        self.games = [g.lower() for g in cfg.get("games", []) if g]
        self.game_label = cfg.get("_game", "")  # which game section it came from
        self.key = cfg.get("_key", self.name)   # e.g. "marvel_rivals.kill"
        # One template, or several ("templates") where any of them counts, e.g. the
        # different multi-kill banner texts.
        paths = cfg.get("templates") or [cfg.get("template", f"templates/{self.name}.png")]
        self.templates = []
        for tp in paths:
            if (HERE / tp).exists():
                img = cv2.imread(str(HERE / tp), cv2.IMREAD_GRAYSCALE)
                if img is not None:
                    self.templates.append(img)
        self.template = self.templates[0] if self.templates else None
        self.armed, self.last_fire, self.score = True, -1e9, 0.0
        self.group = cfg.get("group")  # events in one group share the cooldown

    def usable(self):
        return self.template is not None

    @property
    def label(self):
        return f"{self.name} [{self.game_label}]" if self.game_label else self.name

    def ready(self, now):
        last = _group_last.get(self.group, -1e9) if self.group else self.last_fire
        return now - last >= self.cooldown

    def mark_fired(self, now):
        self.last_fire = now
        if self.group:
            _group_last[self.group] = now

    def applies_to(self, game):
        """game is the PSN game title, "" when not in a game, or None when unknown."""
        if not self.games or game is None:
            return True  # untagged event, or no PSN info: always watch
        game = game.lower()
        return any(g in game for g in self.games)

    def region(self, shape):
        h, w = shape[:2]
        x, y, rw, rh = self.roi
        x0, y0 = int(x * w), int(y * h)
        return x0, y0, min(w, x0 + int(rw * w)), min(h, y0 + int(rh * h))

    def update(self, gray, now, frame=None):
        """Score this frame. Returns True once per appearance of the event."""
        x0, y0, x1, y1 = self.region(gray.shape)
        area = gray[y0:y1, x0:x1]
        self.score = 0.0
        if area.std() >= 3:  # not a blank/black screen
            for tpl in self.templates:
                th, tw = tpl.shape
                if area.shape[0] >= th and area.shape[1] >= tw:
                    res = cv2.matchTemplate(area, tpl, cv2.TM_CCOEFF_NORMED)
                    self.score = max(self.score, float(np.nan_to_num(res).max()))

        if not self.armed and self.score < self.rearm_below:
            self.armed = True  # the popup went away, ready for the next one
        if self.armed and self.score >= self.threshold and self.ready(now):
            self.armed = False
            self.mark_fired(now)
            return True
        return False


class CounterEvent(Event):
    """Fires when the number next to an icon goes up, e.g. Fortnite's elimination
    counter (the number beside the skull at the top right).

    The icon is found by template matching inside "roi", and the digits are read
    just to its left. Only the bright, digit-sized shapes are compared, so scenery
    behind the counter doesn't matter, and a change must hold for "hold_s" so a
    name tag sliding past isn't counted. A change to the "zero" glyph (new match)
    is accepted silently instead of firing."""

    def __init__(self, cfg):
        super().__init__(cfg)
        self.threshold = float(cfg.get("threshold", 0.7))  # icon match needed to trust the HUD
        self.hold_s = float(cfg.get("hold_s", 0.4))
        self.digit_width = float(cfg.get("digits_width", 2.2))  # in icon widths, room for 2-3 digits
        self.zero = None
        zp = cfg.get("zero_template")
        if zp and (HERE / zp).exists():
            self.zero = cv2.imread(str(HERE / zp), cv2.IMREAD_GRAYSCALE)
        self.current = None
        self.cand, self.cand_since = None, None
        self.zero_mask = None
        # Optional: only count a change if a confirming banner shows up close to it
        # (Fortnite's ELIMINATION! banner). This rules out the counter of someone
        # you're spectating, or the killer's counter on your death screen.
        self.confirm = None
        cp = cfg.get("confirm_template")
        if cp and (HERE / cp).exists():
            self.confirm = cv2.imread(str(HERE / cp), cv2.IMREAD_GRAYSCALE)
        self.confirm_roi = cfg.get("confirm_roi", [0, 0, 1, 1])
        self.confirm_threshold = float(cfg.get("confirm_threshold", 0.75))
        self.confirm_window = float(cfg.get("confirm_window_s", 2.0))   # banner after the change
        # Banner before the change: on busy backgrounds the counter can take a few
        # seconds to read, by which time the banner has gone.
        self.confirm_lookback = float(cfg.get("confirm_lookback_s", 8.0))
        self.confirm_seen = -1e9
        self.confirm_on = False
        self.banner_count = 0   # how many separate banners have appeared
        self.banners_used = 0   # each banner confirms at most one kill
        self.pending = None  # time of an accepted change still waiting for the banner
        self.pending_frame = None
        self.review = None  # (label, frame) for --save-hits to keep

    _KERNEL = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))

    def _mask(self, crop):
        # Top-hat keeps thin bright strokes (the digits) whatever the background
        # brightness, so a "1" isn't lost against a bright sky.
        tophat = cv2.morphologyEx(crop, cv2.MORPH_TOPHAT, self._KERNEL)
        m = (tophat > 45) & (crop > 150)
        n, lab, st, _ = cv2.connectedComponentsWithStats(m.astype(np.uint8), 8)
        keep = np.zeros(m.shape, bool)
        ih = self.template.shape[0]
        for k in range(1, n):
            h = st[k, cv2.CC_STAT_HEIGHT]
            if 0.45 * ih <= h <= 0.95 * ih and st[k, cv2.CC_STAT_AREA] >= 5:
                keep |= lab == k
        return keep

    @staticmethod
    def _same(a, b):
        if a.shape != b.shape:
            return False
        uni = (a | b).sum()
        return uni == 0 or (a & b).sum() / uni > 0.7

    def _digits(self, gray, x, y):
        ih, iw = self.template.shape
        x0 = max(0, x - int(self.digit_width * iw))
        return gray[y:y + ih, x0:x - 1]

    def _confirm_visible(self, gray):
        h, w = gray.shape[:2]
        x, y, rw, rh = self.confirm_roi
        area = gray[int(y * h):int((y + rh) * h), int(x * w):int((x + rw) * w)]
        th, tw = self.confirm.shape
        if area.shape[0] < th or area.shape[1] < tw:
            return False
        res = cv2.matchTemplate(area, self.confirm, cv2.TM_CCOEFF_NORMED)
        return float(np.nan_to_num(res).max()) >= self.confirm_threshold

    def _fire(self, now):
        if not self.ready(now):
            return False
        self.mark_fired(now)
        return True

    def _banner_available(self, change_time):
        """An unused banner seen from `confirm_lookback` s before the change onwards."""
        return (self.banner_count > self.banners_used and
                self.confirm_seen >= change_time - self.confirm_lookback)

    def _use_banner(self):
        self.banners_used = self.banner_count

    def update(self, gray, now, frame=None):
        if self.confirm is not None:
            if self._confirm_visible(gray):
                if not self.confirm_on:
                    self.banner_count += 1  # a new banner (not the same one still showing)
                self.confirm_on = True
                self.confirm_seen = now
            else:
                self.confirm_on = False
            if self.pending is not None:
                if self._banner_available(self.pending):
                    self.pending = None
                    self._use_banner()
                    return self._fire(now)
                if now - self.pending > self.confirm_window:
                    log.info("%s: counter changed but no confirming banner, ignored", self.name)
                    self.review = ("ignored", self.pending_frame)
                    self.pending = None
        x0, y0, x1, y1 = self.region(gray.shape)
        area = gray[y0:y1, x0:x1]
        th, tw = self.template.shape
        if area.shape[0] < th or area.shape[1] < tw:
            self.score = 0.0
            return False
        res = cv2.matchTemplate(area, self.template, cv2.TM_CCOEFF_NORMED)
        _, self.score, _, loc = cv2.minMaxLoc(np.nan_to_num(res))
        if self.score < self.threshold:
            self.cand = None  # counter not visible (menus, map, loading)
            return False
        mask = self._mask(self._digits(gray, x0 + loc[0], y0 + loc[1]))
        if not mask.any():
            self.cand = None
            return False
        if self.current is None or self.current.shape != mask.shape:
            self.current = mask  # first look: remember the number, don't fire
            return False
        if self._same(mask, self.current):
            self.cand = None
            return False
        if self.cand is None or not self._same(mask, self.cand):
            self.cand, self.cand_since = mask, now
            return False
        if now - self.cand_since < self.hold_s:
            return False
        # The new number has held: accept it.
        self.current, self.cand = self.cand, None
        if self._is_zero(mask):
            log.info("%s: counter reset to 0 (new match)", self.name)
            return False
        if self.confirm is not None:
            if self._banner_available(now):
                self._use_banner()
                return self._fire(now)
            self.pending = now  # wait a moment for the banner
            self.pending_frame = frame.copy() if frame is not None else None
            return False
        return self._fire(now)

    def _is_zero(self, mask):
        if self.zero is None:
            return False
        if self.zero_mask is None:
            zm = self._mask(self.zero)
            # right-align the zero glyph in a box the size of the digit area
            box = np.zeros(mask.shape, bool)
            h, w = min(zm.shape[0], box.shape[0]), min(zm.shape[1], box.shape[1])
            box[:h, box.shape[1] - w:] = zm[:h, zm.shape[1] - w:]
            self.zero_mask = box
        n_blobs = cv2.connectedComponents(mask.astype(np.uint8), connectivity=8)[0] - 1
        if n_blobs != 1:
            return False
        uni = (mask | self.zero_mask).sum()
        return uni > 0 and (mask & self.zero_mask).sum() / uni > 0.8


class BarEvent(Event):
    """Fires when a coloured bar (e.g. Fortnite's shield or health bar) goes down
    or up by at least "min_change" (fraction of the full bar).

    The fill is measured by colour along the bar ("box": x0, y0, x1, y1 as
    fractions of the frame), so it works the same at any resolution. The bar is
    only trusted while its icon ("template", searched in "roi") is visible: when
    the HUD is hidden (map, menus, death screen) or the icon changes (Fortnite's
    "+" becomes an X while you're knocked), the bar is ignored instead of looking
    like damage."""

    COLOURS = None  # see the module-level COLOURS

    def __init__(self, cfg):
        super().__init__(cfg)
        self.threshold = float(cfg.get("threshold", 0.75))  # icon match
        self.box = cfg["box"]
        self.colour = COLOURS[cfg.get("colour", "green")]
        self.direction = cfg.get("direction", "down")
        self.min_change = float(cfg.get("min_change", 0.04))
        self.hold_s = float(cfg.get("hold_s", 0.15))
        self.stable = None       # last settled fill (0..1)
        self.moved_since = None  # when the fill first moved away from it
        self.moved_vals = []
        self.last_drop = -1e9
        self.value = 0.0

    def measure(self, frame):
        h, w = frame.shape[:2]
        x0, y0, x1, y1 = (int(self.box[0] * w), int(self.box[1] * h),
                          int(self.box[2] * w), int(self.box[3] * h))
        hsv = cv2.cvtColor(frame[y0:y1, x0:x1], cv2.COLOR_BGR2HSV).astype(np.int16)
        lo, hi, smin, vmin = self.colour
        m = ((hsv[..., 0] >= lo) & (hsv[..., 0] <= hi) &
             (hsv[..., 1] >= smin) & (hsv[..., 2] >= vmin))
        cols = m.mean(axis=0) >= 0.6
        width = max(1, x1 - x0)
        # The filled run starts at the left; video compression can soften the very
        # first columns, so the run may begin a few pixels in.
        start = next((i for i, c in enumerate(cols[:max(3, width // 12)]) if c), None)
        if start is None:
            return 0.0
        n, gap = start + 1, 0  # end of the run, allowing tiny gaps
        for i in range(start, width):
            if cols[i]:
                n, gap = i + 1, 0
            else:
                gap += 1
                if gap > 3:
                    break
        return n / width

    def update(self, gray, now, frame=None):
        if frame is None:
            return False
        x0, y0, x1, y1 = self.region(gray.shape)
        area = gray[y0:y1, x0:x1]
        th, tw = self.template.shape
        if area.shape[0] < th or area.shape[1] < tw:
            self.score = 0.0
            return False
        res = cv2.matchTemplate(area, self.template, cv2.TM_CCOEFF_NORMED)
        self.score = float(np.nan_to_num(res).max())
        if self.score < self.threshold:
            return False  # HUD hidden or icon changed: skip this frame, keep state
        v = self.value = self.measure(frame)
        if self.stable is None:
            self.stable = v  # first look: remember the level, don't fire
            return False
        delta = v - self.stable
        if abs(delta) < self.min_change:
            self.moved_since, self.moved_vals = None, []
            return False
        if self.moved_since is None:
            self.moved_since, self.moved_vals = now, []
        self.moved_vals.append(v)
        if delta > 0:
            # Rises must be steady: the bar flickers while it's being hit, and
            # bounces right after damage aren't heals.
            if now - self.last_drop < 1.0:
                return False
            if max(self.moved_vals) - min(self.moved_vals) > self.min_change / 2:
                self.moved_since, self.moved_vals = now, [v]
                return False
            if now - self.moved_since < max(self.hold_s, 0.3):
                return False
        elif now - self.moved_since < self.hold_s:
            return False  # must stay moved for a moment (not a one-frame glitch)
        self.stable, self.moved_since, self.moved_vals = v, None, []
        if delta < 0:
            self.last_drop = now
        wanted = delta < 0 if self.direction == "down" else delta > 0
        if wanted and self.ready(now):
            self.mark_fired(now)
            return True
        return False


class StateEvent(Event):
    """Follows something that switches between states, like Marvel Rivals' ultimate
    box (charging, with a "%" / ready, yellow), and fires on one change, e.g. from
    "charging" to "ready" (ult ready) or from "ready" to "charging" (ult used).

    Each state is recognised either by a template ("template", "roi", "threshold")
    or by a colour filling part of a box ("colour", "box", "min_fraction"). When no
    state is recognised (abilities blocked, HUD hidden, menus) the last known state
    is kept, so being stunned or dying with the ult ready doesn't look like using it."""

    def __init__(self, cfg):
        super().__init__({**cfg, "templates": [], "template": "-"})
        self.states = {}
        for name, sc in cfg["states"].items():
            st = dict(sc)
            if "template" in st:
                st["img"] = cv2.imread(str(HERE / st["template"]), cv2.IMREAD_GRAYSCALE) \
                    if (HERE / st["template"]).exists() else None
            self.states[name] = st
        self.from_state, self.to_state = cfg["from"], cfg["to"]
        self.hold_s = float(cfg.get("hold_s", 0.2))
        first = next(iter(self.states.values()))
        self.roi = first.get("roi", self.roi)
        self.known = None             # last state seen for long enough
        self.cand, self.cand_since = None, None
        self.current = None

    def usable(self):
        return all(st.get("img") is not None for st in self.states.values() if "template" in st)

    def _visible_state(self, gray, frame):
        h, w = gray.shape[:2]
        for name, st in self.states.items():
            if "colour" in st:
                if frame is not None and colour_fraction(frame, st["box"], st["colour"]) >= \
                        float(st.get("min_fraction", 0.3)):
                    return name
            else:
                x, y, rw, rh = st["roi"]
                area = gray[int(y * h):int((y + rh) * h), int(x * w):int((x + rw) * w)]
                th, tw = st["img"].shape
                if area.shape[0] >= th and area.shape[1] >= tw:
                    res = cv2.matchTemplate(area, st["img"], cv2.TM_CCOEFF_NORMED)
                    if float(np.nan_to_num(res).max()) >= float(st.get("threshold", 0.75)):
                        return name
        return None

    def update(self, gray, now, frame=None):
        state = self.current = self._visible_state(gray, frame)
        self.score = 1.0 if state == self.to_state else 0.0
        if state is None or state == self.known:
            self.cand = None
            return False
        if state != self.cand:
            self.cand, self.cand_since = state, now
            return False
        if now - self.cand_since < self.hold_s:
            return False
        previous, self.known, self.cand = self.known, state, None
        if previous == self.from_state and state == self.to_state and self.ready(now):
            self.mark_fired(now)
            return True
        return False


def load_events(cfg):
    """Events come from per-game sections:
        "games": {"fortnite": {"name": "Fortnite", "match": ["Fortnite"], "events": [...]},
                  "marvel_rivals": {...}}
    Each section's events only run while the robot's PSN status says you're playing a
    game whose title contains one of its "match" words, so each game is measured
    against its own screens. A plain top-level "events" list still works too."""
    events = []
    for key, prof in cfg.get("games", {}).items():
        label = prof.get("name", key)
        for e in prof.get("events", []):
            ec = dict(e)
            ec.setdefault("games", prof.get("match", [label]))
            ec["_game"], ec["_key"] = label, f"{key}.{e['name']}"
            events.append(make_event(ec))
    for e in cfg.get("events", []):
        events.append(make_event(e))
    return events


def find_event(events, name):
    """--fire NAME: "kill" if only one game has it, otherwise "marvel_rivals.kill"."""
    exact = [e for e in events if e.key == name]
    if exact:
        return exact[0]
    by_name = [e for e in events if e.name == name]
    if len(by_name) == 1:
        return by_name[0]
    if not by_name:
        sys.exit(f"No event named '{name}'. Events: " + ", ".join(e.key for e in events))
    sys.exit(f"'{name}' is in more than one game; use one of: " + ", ".join(e.key for e in by_name))


def make_event(cfg):
    kind = cfg.get("type")
    if kind == "state":
        return StateEvent(cfg)
    if kind == "counter":
        return CounterEvent(cfg)
    if kind == "bar":
        return BarEvent(cfg)
    return Event(cfg)


IP_CACHE = HERE / "robot_ips.json"
_ip_lock = threading.Lock()


def _load_ips():
    try:
        with open(IP_CACHE, "r", encoding="utf-8") as f:
            return dict(json.load(f))
    except (OSError, ValueError):
        return {}


_resolved = _load_ips()


def _save_ips():
    try:
        with open(IP_CACHE, "w", encoding="utf-8") as f:
            json.dump(_resolved, f, indent=2)
    except OSError as e:
        log.warning("could not save %s: %s", IP_CACHE.name, e)


def forget_ip(host):
    """Drop a saved address so the next send looks the robot up again."""
    with _ip_lock:
        if _resolved.pop(host, None) is not None:
            _save_ips()


def fast_url(url):
    """Swap a hostname like monstrix.local for its IP address.
    Looking up .local names on Windows takes seconds and Windows forgets them after
    about 30 s, so the address is saved to robot_ips.json and reused across runs."""
    parts = urlsplit(url)
    host = parts.hostname
    if not host:
        return url
    with _ip_lock:
        ip = _resolved.get(host)
    if ip is None:
        try:
            ip = socket.gethostbyname(host)
        except OSError as e:
            log.warning("could not find %s on the network: %s", host, e)
            return url  # try again next time
        log.info("%s is at %s", host, ip)
        with _ip_lock:
            if _resolved.get(host) != ip:
                _resolved[host] = ip
                _save_ips()
    netloc = ip + (f":{parts.port}" if parts.port else "")
    return urlunsplit(parts._replace(netloc=netloc))


def notify(event, dry_run=False):
    """Tell every robot about the event, without slowing down the detection loop.
    Returns the sending threads so a caller can wait for them."""
    if dry_run or not event.urls:
        log.info("(not sending %s: %s)", event.name, "dry run" if dry_run else "no urls set")
        return []

    def send(url):
        host = urlsplit(url).hostname
        for attempt in (1, 2):
            target = fast_url(url)
            try:
                r = requests.request(event.method, target, timeout=1.5)
                log.info("  %s -> %s [%s]", event.name, url, r.status_code)
                return
            except requests.RequestException as e:
                if attempt == 1 and target != url:
                    # The saved address may be stale (robot got a new IP): look it up again.
                    log.info("  %s didn't answer at %s, looking it up again", host, urlsplit(target).hostname)
                    forget_ip(host)
                    continue
                log.warning("  could not reach %s: %s", url, e)
                return

    threads = [threading.Thread(target=send, args=(url,), daemon=True) for url in event.urls]
    for t in threads:
        t.start()
    return threads


def draw_debug(frame, events):
    view = frame.copy()
    for ev in events:
        x0, y0, x1, y1 = ev.region(view.shape)
        color = (0, 200, 0) if ev.armed else (0, 140, 255)
        cv2.rectangle(view, (x0, y0), (x1, y1), color, 2)
        cv2.putText(view, f"{ev.name}: {ev.score:.2f}", (x0 + 4, max(y0 - 6, 14)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)
    return cv2.resize(view, (view.shape[1] // 2, view.shape[0] // 2))


# ---------------------------------------------------------------- auto-connect

# ---------------------------------------------------------------- keeping the watchdog's chiaki-ng out of the way

OWNED_FILE = HERE / "chiaki_owned.json"  # which chiaki-ng the watchdog started, so a restart still knows


def _read_owned():
    try:
        return json.loads(OWNED_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_owned(data):
    try:
        if data:
            OWNED_FILE.write_text(json.dumps(data), encoding="utf-8")
        elif OWNED_FILE.exists():
            OWNED_FILE.unlink()
    except OSError:
        pass


class _Win:
    """Small Windows helpers for a process's windows."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ctypes, self.wt = ctypes, wintypes
        self.u = ctypes.WinDLL("user32")
        self.k = ctypes.WinDLL("kernel32")
        H = wintypes.HWND
        self.u.SetWindowPos.argtypes = [H, H, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        self.u.GetWindowRect.argtypes = [H, ctypes.POINTER(wintypes.RECT)]
        self.u.GetWindowThreadProcessId.argtypes = [H, ctypes.POINTER(wintypes.DWORD)]
        self.u.IsWindowVisible.argtypes = [H]
        self.u.IsZoomed.argtypes = [H]
        self.u.ShowWindow.argtypes = [H, ctypes.c_int]
        self.u.SetForegroundWindow.argtypes = [H]
        self.k.OpenProcess.restype = wintypes.HANDLE
        self.k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        self.k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                      wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        self.k.CloseHandle.argtypes = [wintypes.HANDLE]
        self._taskbar = None

    def exe_of(self, pid):
        """The program a running process was started from, or None if it isn't running."""
        ctypes, wt = self.ctypes, self.wt
        h = self.k.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            code = wt.DWORD()
            if not self.k.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
                return None
            buf, n = ctypes.create_unicode_buffer(1024), wt.DWORD(1024)
            if not self.k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                return None
            return buf.value
        finally:
            self.k.CloseHandle(h)

    def windows_of(self, pid):
        ctypes, wt, u = self.ctypes, self.wt, self.u
        found = []

        @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def callback(hwnd, _):
            owner = wt.DWORD()
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid and u.IsWindowVisible(hwnd):
                found.append(hwnd)
            return True

        u.EnumWindows(callback, 0)
        return found

    def _rect(self, hwnd):
        r = self.wt.RECT()
        self.u.GetWindowRect(hwnd, self.ctypes.byref(r))
        return r.left, r.top, r.right, r.bottom

    def _screens(self):
        m = self.u.GetSystemMetrics
        left, top = m(76), m(77)  # the area covered by all monitors together
        return left, top, left + m(78), top + m(79)

    def on_screen(self, hwnd):
        l, t, r, b = self._rect(hwnd)
        sl, st, sr, sb = self._screens()
        return l < sr and r > sl and t < sb and b > st

    def move_off(self, hwnd):
        """Park the window just left of all monitors. Windows keeps drawing it there
        (unlike a minimized window), so it can still be captured."""
        if self.u.IsZoomed(hwnd):
            self.u.ShowWindow(hwnd, 9)  # SW_RESTORE: a maximized window can't be moved
        l, t, r, b = self._rect(hwnd)
        sl, st, _, _ = self._screens()
        self.u.SetWindowPos(hwnd, None, sl - (r - l) - 500, st, 0, 0, 0x1 | 0x4 | 0x10 | 0x200)

    def move_on(self, hwnd):
        self.u.SetWindowPos(hwnd, None, 80, 80, 0, 0, 0x1 | 0x4 | 0x200)
        self.u.ShowWindow(hwnd, 5)  # SW_SHOW
        self.u.SetForegroundWindow(hwnd)

    def taskbar(self, hwnd, show):
        """Remove (or put back) the window's taskbar button. Needs comtypes (comes with pycaw)."""
        try:
            if self._taskbar is None:
                import comtypes
                from comtypes import COMMETHOD, GUID, HRESULT, IUnknown
                H = self.wt.HWND

                class ITaskbarList(IUnknown):
                    _iid_ = GUID("{56FDF342-FD6D-11d0-958A-006097C9A090}")
                    _methods_ = [COMMETHOD([], HRESULT, "HrInit"),
                                 COMMETHOD([], HRESULT, "AddTab", (["in"], H, "hwnd")),
                                 COMMETHOD([], HRESULT, "DeleteTab", (["in"], H, "hwnd")),
                                 COMMETHOD([], HRESULT, "ActivateTab", (["in"], H, "hwnd")),
                                 COMMETHOD([], HRESULT, "SetActiveAlt", (["in"], H, "hwnd"))]

                tb = comtypes.CoCreateInstance(GUID("{56FDF344-FD6D-11d0-958A-006097C9A090}"),
                                               interface=ITaskbarList)
                tb.HrInit()
                self._taskbar = tb
            (self._taskbar.AddTab if show else self._taskbar.DeleteTab)(hwnd)
        except Exception:
            self._taskbar = False if self._taskbar is None else self._taskbar


class QuietChiaki:
    """Keeps the chiaki-ng the watchdog started out of sight (moved off-screen, no
    taskbar button) and silent (muted in the Windows volume mixer). A chiaki-ng you
    open yourself is left alone, and if Windows remembered the mute for it, its
    sound is turned back on."""

    def __init__(self, exe_name, hide=True, mute=True):
        self.on = sys.platform == "win32" and (hide or mute)
        self.hide, self.mute = hide, mute
        self.name = (exe_name or "chiaki.exe").lower()
        self.pid = None
        self.hidden, self.muted, self.unmuted_others = set(), set(), set()
        self._stop = threading.Event()
        self._warned_audio = False
        self._win = None

    def _is_chiaki(self, pid):
        exe = self._win.exe_of(pid) if pid else None
        return bool(exe) and exe.replace("\\", "/").rsplit("/", 1)[-1].lower() == self.name

    def adopt(self, pid):
        """Called right after the watchdog starts chiaki-ng."""
        self.pid = pid
        self.hidden.clear()
        _write_owned({"pid": pid, "shown": False})

    def forget(self, pid):
        """Called when the watchdog's chiaki-ng has exited."""
        if self.pid == pid:
            self.pid = None
            _write_owned({})

    def start(self):
        if self.on:
            threading.Thread(target=self._loop, daemon=True).start()

    def stop(self):
        self._stop.set()

    def _loop(self):
        try:
            import comtypes
            comtypes.CoInitialize()
        except Exception:
            pass
        try:
            self._win = _Win()
        except Exception:
            log.exception("Couldn't start hiding/muting chiaki-ng")
            return
        owned = _read_owned()  # a chiaki-ng started by an earlier run of the watchdog
        if owned.get("pid") and self.pid is None:
            if self._is_chiaki(owned["pid"]):
                self.pid = int(owned["pid"])
            else:
                _write_owned({})
        shown, last_file, last_audio, last_tab = False, 0.0, 0.0, 0.0
        while not self._stop.wait(0.3):
            try:
                now = time.time()
                pid = self.pid
                if pid and now - last_file >= 1:
                    last_file = now
                    shown = bool(_read_owned().get("shown"))  # set by --show-chiaki
                if self.hide and pid and not shown:
                    retab = now - last_tab >= 5
                    for hwnd in self._win.windows_of(pid):
                        if self._win.on_screen(hwnd):
                            self._win.move_off(hwnd)
                            self._win.taskbar(hwnd, False)
                            if pid not in self.hidden:
                                log.info("Moved the watchdog's chiaki-ng out of sight "
                                         "(python watchdog.py --show-chiaki to see it)")
                                self.hidden.add(pid)
                        elif retab:
                            self._win.taskbar(hwnd, False)  # it can come back when the title changes
                    if retab:
                        last_tab = now
                if self.mute and now - last_audio >= 2:
                    last_audio = now
                    self._fix_sound(pid)
            except Exception:
                log.exception("Hiding/muting chiaki-ng failed")
                self._stop.wait(10)

    def _fix_sound(self, mine):
        try:
            from pycaw.pycaw import AudioUtilities
        except ImportError:
            if not self._warned_audio:
                log.warning("Can't mute chiaki-ng: run  pip install pycaw  and restart the watchdog")
                self._warned_audio = True
            return
        for session in AudioUtilities.GetAllSessions():
            spid = session.ProcessId
            if not spid:
                continue
            volume = session.SimpleAudioVolume
            if spid == mine:
                if not volume.GetMute():
                    volume.SetMute(1, None)
                    if spid not in self.muted:
                        log.info("Muted the watchdog's chiaki-ng")
                        self.muted.add(spid)
            elif spid not in self.unmuted_others and self._is_chiaki(spid):
                # One you opened yourself. Windows may remember the mute per program,
                # so turn it back on once; after that, its volume is yours.
                self.unmuted_others.add(spid)
                if volume.GetMute():
                    volume.SetMute(0, None)
                    log.info("Turned the sound back on for the chiaki-ng you opened")


def show_chiaki(show):
    """--show-chiaki / --hide-chiaki: bring the watchdog's chiaki-ng window back, or hide it again."""
    if sys.platform != "win32":
        sys.exit("Only on Windows.")
    owned, win = _read_owned(), _Win()
    pid = owned.get("pid")
    if not pid or not win.exe_of(pid):
        log.info("The watchdog's chiaki-ng isn't running.")
        return
    owned["shown"] = show
    _write_owned(owned)
    for hwnd in win.windows_of(int(pid)):
        if show:
            win.move_on(hwnd)
            win.taskbar(hwnd, True)
    log.info("chiaki-ng is %s.", "back on screen (python watchdog.py --hide-chiaki hides it again)"
             if show else "hidden again (the running watchdog moves it within a second)")


class ChiakiAutoConnect:
    """Follows your PSN status through the robot (online? which game?) and, unless
    launching is turned off, starts a chiaki-ng stream when you're online on your
    PS5 and restarts it if it drops.

    It never closes chiaki-ng while the PS5 is on: closing the stream leaves the
    watcher account signed in on the console, and the PS5 then refuses new
    connections until the watcher is logged out or the PS5 goes to rest."""

    QUICK_FAIL_S = 20  # a stream that ends this fast was probably refused by the PS5

    def __init__(self, cfg, launch=True):
        self.launching = launch
        self.game = None  # PSN game title; None until the robot first answers
        self.status_url = cfg.get("status_url", "http://monstrix.local/status")
        self.every = float(cfg.get("check_every_s", 10))
        self.retry = float(cfg.get("retry_after_s", 10))
        self.settle = float(cfg.get("wait_after_sign_in_s", 15))
        self.online_since = -1e9
        self.ended_at = None
        self.adopted = False  # a chiaki-ng we didn't start is open
        self.restarts = []          # times of reconnects for a bad picture
        self.restart_reason = None  # set by request_restart()
        self.restart_gave_up = False
        self._wake = threading.Event()
        self.blocked_retry = float(cfg.get("retry_when_refused_s", 60))
        self.offline_grace = float(cfg.get("close_after_offline_s", 0))  # 0 = never close it
        self.quick_fails = 0
        self.warned = False
        self.exe = self._find_exe(cfg.get("chiaki_exe", "")) if launch else None
        self.cmd = None
        if self.exe:
            self.cmd = [self.exe]
            if cfg.get("profile"):
                self.cmd.append(f"--profile={cfg['profile']}")
            if cfg.get("passcode"):
                self.cmd += ["--passcode", str(cfg["passcode"])]
            self.cmd += list(cfg.get("extra_args", []))
            self.cmd += ["stream", cfg["console_nickname"], cfg["console_host"]]
        self.quiet = None
        if self.exe:
            import os
            self.quiet = QuietChiaki(os.path.basename(self.exe), hide=bool(cfg.get("hide_window", True)),
                                     mute=bool(cfg.get("mute", True)))
        self.host = cfg.get("console_host", "")
        self.power = None  # last answer from the PS5 itself: "on", "rest" or None
        self.proc = None
        self.last_launch = -1e9
        self.last_online = -1e9
        self.was_online = None
        self._stop = threading.Event()

    @staticmethod
    def _find_exe(configured):
        import os
        import shutil
        candidates = [configured] if configured else []
        for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                     os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")):
            for name in ("chiaki.exe", "chiaki-ng.exe"):
                candidates.append(os.path.join(base, "chiaki-ng", name))
        candidates += [shutil.which("chiaki-ng") or "", shutil.which("chiaki") or ""]
        for c in candidates:
            if c and os.path.isfile(c):
                return c
        log.warning("Auto-connect: couldn't find chiaki-ng. Set \"chiaki_exe\" in config.json.")
        return None

    DISCOVERY_PORT = 9302  # PS5 local discovery (the same check chiaki-ng uses to list consoles)

    def ps5_power(self, timeout=1.5):
        """Ask the PS5 directly whether it's on. Returns "on", "rest" or None (no answer).
        This only asks; unlike starting a stream, it never wakes the console."""
        if not self.host:
            return None
        msg = b"SRCH * HTTP/1.1\ndevice-discovery-protocol-version:00030010\n"
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(timeout)
        try:
            s.sendto(msg, (self.host, self.DISCOVERY_PORT))
            data, _ = s.recvfrom(2048)
        except OSError:
            return None
        finally:
            s.close()
        first = data.split(b"\n", 1)[0]
        if b" 200" in first:
            return "on"
        if b" 620" in first or b"standby" in first.lower():
            return "rest"
        return None

    def online_on_ps5(self):
        """True/False from the robot's PSN status, or None if the robot didn't answer."""
        try:
            r = requests.get(fast_url(self.status_url), timeout=3)
            psn = r.json().get("psn", {})
            online = bool(psn.get("online")) and str(psn.get("platform", "")).upper().startswith("PS5")
            game = str(psn.get("game") or "") if online else ""
            if game != self.game:
                if game:
                    log.info("Now playing: %s", game)
                elif self.game:
                    log.info("Left %s", self.game)
                self.game = game
            return online
        except (requests.RequestException, ValueError, AttributeError):
            forget_ip(urlsplit(self.status_url).hostname)
            return None

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def other_chiaki_open(self):
        """True if a chiaki-ng we didn't start is running, e.g. one left open after the
        watchdog was restarted. Starting a second stream next to it would fail."""
        return bool(self._other_chiaki_pids())

    def _other_chiaki_pids(self):
        import os
        import subprocess
        name = os.path.basename(self.exe or "chiaki.exe")
        try:
            if sys.platform == "win32":
                out = subprocess.run(["tasklist", "/FO", "CSV", "/NH", "/FI", f"IMAGENAME eq {name}"],
                                     capture_output=True, text=True, timeout=5,
                                     creationflags=0x08000000).stdout  # no console flash
                pids = [line.split('","')[1] for line in out.splitlines()
                        if line.lower().startswith(f'"{name.lower()}"')]
            else:
                out = subprocess.run(["pgrep", "-x", name], capture_output=True, text=True, timeout=5).stdout
                pids = out.split()
        except (OSError, subprocess.SubprocessError, IndexError):
            return []
        mine = str(self.proc.pid) if self.running() else None
        return [pid for pid in pids if pid != mine]

    def request_restart(self, reason):
        """Ask for chiaki-ng to be closed and reconnected (called from the main loop).
        Limited to one restart a minute and three in ten minutes, in case restarting
        doesn't help."""
        now = time.time()
        self.restarts = [t for t in self.restarts if now - t < 600]
        if self.restarts and now - self.restarts[-1] < 60:
            return False
        if len(self.restarts) >= 3:
            if not self.restart_gave_up:
                log.warning("Auto-connect: the video went bad again after 3 reconnects in 10 minutes; "
                            "not reconnecting again for now. Setting chiaki-ng's hardware decoder "
                            "to 'none' (software) in its Video settings usually stops this.")
                self.restart_gave_up = True
            return False
        self.restarts.append(now)
        self.restart_reason = reason
        self._wake.set()
        return True

    def _do_restart(self, now):
        import subprocess
        log.info("Auto-connect: %s, closing chiaki-ng to reconnect", self.restart_reason)
        self.restart_reason = None
        if self.running():
            self.close()
        for pid in self._other_chiaki_pids():  # a chiaki-ng we didn't start
            try:
                if sys.platform == "win32":
                    subprocess.run(["taskkill", "/PID", pid, "/F"], capture_output=True, timeout=10,
                                   creationflags=0x08000000)
                else:
                    subprocess.run(["kill", pid], capture_output=True, timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass
        self.adopted = False
        self.proc = None
        # Not a refusal by the PS5, so don't count it as a failed attempt; reconnect
        # after the normal retry delay so the PS5 can end the old session first.
        self.quick_fails = 0
        self.ended_at = now
        self.last_launch = now

    def launch(self):
        import subprocess
        log.info("Auto-connect: you're on your PS5, starting chiaki-ng: %s", " ".join(self.cmd[1:]))
        self.last_launch = time.time()
        self.ended_at = None
        try:
            self.proc = subprocess.Popen(self.cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            log.warning("Auto-connect: couldn't start chiaki-ng: %s", e)
            return
        if self.quiet:
            self.quiet.adopt(self.proc.pid)
        threading.Thread(target=self._watch_proc, args=(self.proc,), daemon=True).start()

    def _watch_proc(self, proc):
        """Notes the moment chiaki-ng exits and wakes the loop, so a failed attempt is
        retried in seconds instead of waiting for the next status check."""
        proc.wait()
        if self.quiet:
            self.quiet.forget(proc.pid)
        if proc is self.proc:
            self.ended_at = time.time()
            self._wake.set()

    def close(self):
        if self.running():
            log.info("Auto-connect: closing chiaki-ng")
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except Exception:
                self.proc.kill()
        self.proc = None

    def step(self):
        online = self.online_on_ps5()
        if online is None:
            return  # robot unreachable: change nothing
        now = time.time()
        if online != self.was_online:
            log.info("PSN says you're %s", "online on PS5" if online else "offline")
            if online:
                self.online_since = now
            self.was_online = online
        if not self.launching:
            return
        if online and self.restart_reason:
            self._do_restart(now)
            return
        if online:
            self.last_online = now
            if self.running():
                if now - self.last_launch >= self.QUICK_FAIL_S:
                    self.quick_fails, self.warned = 0, False  # the stream is up and holding
                return
            if self.proc is not None:
                ended = self.ended_at or now
                lasted = ended - self.last_launch
                if lasted < self.QUICK_FAIL_S:
                    self.quick_fails += 1
                else:
                    self.quick_fails = 0
                self.proc = None
                if not self.warned and self.quick_fails < 2:
                    log.info("Auto-connect: the stream ended after %ds", int(lasted))
            if self.other_chiaki_open():
                if not self.adopted:
                    log.info("Auto-connect: chiaki-ng is already open, leaving it alone")
                    self.adopted = True
                return
            if self.adopted:
                log.info("Auto-connect: the chiaki-ng that was already open has closed")
                self.adopted = False
                if self.quick_fails >= 2 and not self.warned:
                    log.warning("Auto-connect: the PS5 keeps refusing the watcher. It's probably still "
                                "signed in from the last stream. On the PS5 press the PS button, pick the "
                                "watcher's profile and choose Log Out (or put the PS5 in rest mode). "
                                "I'll keep retrying every %ds.", int(self.blocked_retry))
                    self.warned = True
            # PSN says "online" while the PS5 is still finishing your sign-in, and a
            # stream started then gets dropped. Give the console a moment first.
            if now - self.online_since < self.settle:
                return
            # Retry delays count from when the last attempt ended, not when it started.
            since = now - max(self.ended_at or self.last_launch, self.last_launch)
            wait = self.blocked_retry if self.quick_fails >= 2 else self.retry
            if since >= wait:
                # PSN lags up to a minute behind, so after rest mode it can still say
                # "online". Starting a stream would wake the PS5, so ask the console first.
                power = self.ps5_power()
                if power != self.power:
                    if power == "rest":
                        log.info("The PS5 is in rest mode, not connecting (that would wake it)")
                        self.quick_fails, self.warned = 0, False  # rest signs the watcher out
                    elif power is None:
                        log.warning("The PS5 at %s isn't answering; not connecting. Is the laptop "
                                    "on the same network as the PS5 (ethernet to the switch)?", self.host)
                    self.power = power
                if power == "on":
                    self.launch()
        else:
            # Off or in rest mode: the PS5 signs everyone out, so start fresh next time.
            self.quick_fails, self.warned = 0, False
            self.restart_reason = None
            if self.offline_grace > 0 and self.running() and now - self.last_online >= self.offline_grace:
                self.close()

    def _loop(self):
        log.info("Following PSN status at %s every %ds%s", self.status_url, int(self.every),
                 "" if self.launching else " (not launching chiaki-ng)")
        while not self._stop.is_set():
            try:
                self.step()
            except Exception:
                log.exception("Auto-connect: unexpected error")
            # Check more often while a connection is due (online but no stream yet).
            pending = self.launching and self.was_online and not self.running() and not self.adopted
            self._wake.wait(min(self.every, 2) if pending else self.every)
            self._wake.clear()

    def start(self):
        if self.launching and not self.cmd:
            return False
        threading.Thread(target=self._loop, daemon=True).start()
        if self.quiet:
            self.quiet.start()
        return True

    def stop(self):
        # Leave chiaki-ng running: closing it while the PS5 is on would leave the
        # watcher signed in and block the next connection.
        self._stop.set()
        self._wake.set()
        if self.quiet:
            self.quiet.stop()


# ---------------------------------------------------------------- background support

def setup_logging():
    """Log to logs/watchdog.log (kept small) and to the console when there is one.
    Under pythonw.exe there's no console, so the file is the only record."""
    from logging.handlers import RotatingFileHandler
    fmt = logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    try:
        (HERE / "logs").mkdir(exist_ok=True)
        fh = RotatingFileHandler(HERE / "logs" / "watchdog.log", maxBytes=1_000_000,
                                 backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except OSError:
        pass
    if sys.stderr is not None:
        sh = logging.StreamHandler()
        sh.setFormatter(logging.Formatter("%(asctime)s %(message)s", datefmt="%H:%M:%S"))
        root.addHandler(sh)


_instance_lock = None


def claim_single_instance(config_path):
    """Make sure only one watchdog runs per config file (e.g. startup task + manual run).
    Each config gets its own port, so a second player's config can run alongside."""
    global _instance_lock
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", _instance_port(config_path)))
        s.listen(1)
    except OSError:
        s.close()
        return False
    _instance_lock = s  # held until the process exits
    threading.Thread(target=_listen_for_stop, args=(s,), daemon=True).start()
    return True


def _instance_port(config_path):
    import zlib
    return 47000 + zlib.crc32(str(Path(config_path).resolve()).lower().encode()) % 1000


def _listen_for_stop(s):
    """Lets `python watchdog.py --stop` end a watchdog running in the background."""
    import _thread
    while True:
        try:
            conn, _ = s.accept()
        except OSError:
            return
        stop = False
        with conn:
            try:
                conn.settimeout(2)
                stop = conn.recv(16).strip() == b"stop"
                if stop:
                    conn.sendall(b"ok")
                conn.recv(16)  # let the other side hang up first, so the port is free to reuse
            except OSError:
                pass
        if stop:
            log.info("Asked to stop (--stop)")
            _thread.interrupt_main()  # same as Ctrl+C


def stop_running(config_path):
    """--stop: ask the watchdog running in the background to stop."""
    try:
        with socket.create_connection(("127.0.0.1", _instance_port(config_path)), timeout=3) as c:
            c.sendall(b"stop")
            c.settimeout(5)
            ok = c.recv(16) == b"ok"
    except OSError:
        ok = False
    log.info("Stopped the watchdog." if ok else "The watchdog wasn't running.")


STARTUP_LINK = "PS5 Watchdog.lnk"


def _startup_link():
    import os
    return Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / STARTUP_LINK


def _background_python():
    """pythonw.exe runs Python without a console window."""
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return w if w.exists() else exe


def install_autostart(config_path):
    """--install: start the watchdog in the background whenever you sign in to Windows
    (a shortcut in your Startup folder), and start it now."""
    import os
    import subprocess
    if sys.platform != "win32":
        sys.exit("--install is for Windows.")
    config_path = str(Path(config_path).resolve())
    target = _background_python()
    link = _startup_link()
    script = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:WD_LINK);"
              "$s.TargetPath=$env:WD_TARGET;$s.Arguments=$env:WD_ARGS;$s.WorkingDirectory=$env:WD_DIR;"
              "$s.Description='PS5 watchdog for Monstrix';$s.Save()")
    env = dict(os.environ, WD_LINK=str(link), WD_TARGET=str(target), WD_DIR=str(HERE),
               WD_ARGS=f'"{HERE / "watchdog.py"}" --config "{config_path}"')
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                       env=env, capture_output=True, text=True, creationflags=0x08000000)
    if r.returncode != 0 or not link.exists():
        sys.exit(f"Couldn't create the startup shortcut: {r.stderr.strip()}")
    log.info("The watchdog will now start in the background whenever you sign in to Windows.")
    log.info("  (shortcut: %s)", link)
    try:
        with socket.create_connection(("127.0.0.1", _instance_port(config_path)), timeout=1):
            log.info("It's already running; restart it (--stop, then --install) to pick up changes.")
            return
    except OSError:
        pass
    subprocess.Popen([str(target), str(HERE / "watchdog.py"), "--config", config_path], cwd=str(HERE),
                     creationflags=0x08000000 | 0x00000200, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    log.info("Started it in the background. Its log is logs\\watchdog.log; stop it with  python watchdog.py --stop")


def remove_autostart():
    link = _startup_link()
    if link.exists():
        link.unlink()
        log.info("Removed the startup shortcut. (A watchdog running now keeps running: --stop ends it.)")
    else:
        log.info("There was no startup shortcut.")


# ---------------------------------------------------------------- testing on clips

def test_video(path, cfg, events, args):
    """Run the events over a saved clip at the watchdog's normal frame rate and
    report when each one fires. The robots are never contacted."""
    game = getattr(args, "game", None)
    saver = HitSaver(HERE / "hits", float(cfg.get("save_hits_max_mb", 300))) if args.save_hits else None
    active = [e for e in events if e.usable() and (game is None or e.applies_to(game))]
    if not active:
        sys.exit("No events with templates to test" + (f" for {game}." if game else "."))
    if game is None and len({e.game_label for e in active}) > 1:
        log.info("Tip: add --game \"Fortnite\" or --game \"Marvel Rivals\" to test only that game's events")
    src = VideoFileSource(path)
    width = int(cfg.get("frame_width", 1280))
    every = max(1, round(src.fps / float(cfg.get("fps", 20))))  # sample like the live watchdog
    log.info("Testing %s on %s", ", ".join(e.name for e in active), Path(path).name)
    hits, n, t = [], -1, 0.0
    while True:
        frame = src.read()
        if frame is None:
            break
        n += 1
        if n % every:
            continue
        t = n / src.fps
        frame = normalize(frame, width)
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        for ev in active:
            if ev.update(gray, t, frame):
                hits.append((t, ev.name, ev.score))
                log.info("  %5.1fs  %s (score %.2f)", t, ev.label, ev.score)
                if saver:
                    saver.save(HERE / "hits" / f"{Path(path).stem}_{ev.key}_{t:.1f}s.jpg", frame)
        if args.debug:
            cv2.imshow("watchdog test (q to quit)", draw_debug(frame, active))
            if cv2.waitKey(1) & 0xFF == ord("q"):
                break
    cv2.destroyAllWindows()
    log.info("Done: %d event(s) in %.0fs of video.", len(hits), t)
    return hits


def capture_test(cfg):
    """Try every capture method on the chiaki-ng window and save one picture from each
    to snapshots/, so you can see which ones work (put another window over chiaki-ng
    and push it partly off-screen first, to check that they really ignore that)."""
    src = WindowSource(cfg.get("window_title_starts_with", "chiaki-ng"),
                       aspect=cfg.get("video_aspect", 16 / 9))
    src.hwnd, src.title = src._find()
    if not src.hwnd:
        sys.exit("Couldn't find a window whose title starts with "
                 f"'{cfg.get('window_title_starts_with', 'chiaki-ng')}'. Is chiaki-ng streaming?")
    log.info("Found window: %s", src.title)
    out = HERE / "snapshots"
    out.mkdir(exist_ok=True)
    for m in WindowSource.METHODS:
        img, err = None, ""
        end = time.time() + 4  # Graphics Capture needs a moment for its first frame
        while time.time() < end:
            try:
                img = src.grab(m)
            except ImportError:
                err = "not installed (pip install windows-capture)"
                break
            except Exception as e:
                err = str(e)
                break
            if img is not None and img.max() >= 8:
                break
            time.sleep(0.2)
        if src._wgc is not None:
            src._wgc.stop()
            src._wgc = None
        if img is None or img.max() < 8:
            log.info("  %-12s didn't work%s", m, f": {err}" if err else " (no picture or all black)")
            continue
        img = crop_to_aspect(img, src.aspect)
        path = out / f"capture_{m}.png"
        cv2.imwrite(str(path), img)
        log.info("  %-12s works: %dx%d, saved %s", m, img.shape[1], img.shape[0], path.name)
    log.info("Open the pictures in snapshots/: the right one shows only the game, with "
             "nothing from other windows on top and no black bars.")


# ---------------------------------------------------------------- main loop

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--debug", action="store_true", help="show a preview window with live scores")
    ap.add_argument("--dry-run", action="store_true", help="detect but don't contact the robots")
    ap.add_argument("--save-hits", action="store_true", help="save a screenshot every time an event fires")
    ap.add_argument("--fire", metavar="EVENT", help="send one event to the robots and exit")
    ap.add_argument("--capture-test", action="store_true",
                    help="try each way of capturing the chiaki-ng window and save what each one sees")
    ap.add_argument("--video", metavar="CLIP",
                    help="test the events on a saved video clip (e.g. a PS5 capture) and exit")
    ap.add_argument("--game", metavar="TITLE",
                    help="with --video: which game the clip is from, e.g. \"Marvel Rivals\"")
    ap.add_argument("--connect-only", action="store_true",
                    help="only run the chiaki-ng auto-connect, no event watching")
    ap.add_argument("--install", action="store_true",
                    help="run the watchdog in the background whenever you sign in to Windows, starting now")
    ap.add_argument("--uninstall", action="store_true", help="stop starting the watchdog at sign-in")
    ap.add_argument("--stop", action="store_true", help="stop the watchdog running in the background")
    ap.add_argument("--show-chiaki", action="store_true", help="bring the watchdog's hidden chiaki-ng on screen")
    ap.add_argument("--hide-chiaki", action="store_true", help="hide the watchdog's chiaki-ng again")
    args = ap.parse_args()

    setup_logging()
    cfg = load_config(args.config)
    events = load_events(cfg)

    if args.install:
        return install_autostart(args.config)
    if args.uninstall:
        return remove_autostart()
    if args.stop:
        return stop_running(args.config)
    if args.show_chiaki or args.hide_chiaki:
        return show_chiaki(args.show_chiaki)
    if args.video:
        return test_video(args.video, cfg, events, args)
    if args.capture_test:
        return capture_test(cfg)

    if args.fire:
        ev = find_event(events, args.fire)
        log.info("Sending '%s' to %s", ev.label, ", ".join(ev.urls) or "nobody")
        for t in notify(ev):
            t.join(timeout=15)  # wait for the answer, including a slow .local lookup
        return

    if not claim_single_instance(args.config):
        log.info("The watchdog is already running for %s; not starting a second copy.",
                 Path(args.config).name)
        return

    active = [] if args.connect_only else [e for e in events if e.usable()]

    # PSN status (online? which game?) comes from the robot. It also drives auto-connect.
    auto = None
    ac_cfg = cfg.get("autoconnect", {})
    launch = bool(ac_cfg.get("enabled")) or args.connect_only
    needs_game = any(e.games for e in active)
    if launch or needs_game:
        auto = ChiakiAutoConnect(ac_cfg, launch=launch)
        if not auto.start():
            if needs_game:  # couldn't launch chiaki-ng, but still follow the game
                auto = ChiakiAutoConnect(ac_cfg, launch=False)
                auto.start()
            else:
                auto = None

    if not args.connect_only:
        for e in events:
            if not e.usable():
                log.warning("Event '%s' is missing its template image(s)", e.label)
    if not active:
        if auto is None:
            sys.exit("Nothing to watch for yet.")
        log.info("No events to watch, running auto-connect only (Ctrl+C to stop).")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            auto.stop()
            log.info("Stopped.")
        return

    for ev in active:  # look up robot addresses now, not during the first kill
        for url in ev.urls:
            fast_url(url)

    source = make_source(cfg)
    width = int(cfg.get("frame_width", 1280))
    period = 1.0 / float(cfg.get("fps", 20))
    hits_dir = HERE / "hits"
    saver = HitSaver(hits_dir, float(cfg.get("save_hits_max_mb", 300)))
    waiting = False
    from collections import deque
    recent = deque(maxlen=8)  # one frame every 0.5 s: the 4 s before a hit, for --save-hits
    last_kept = 0.0
    last_thumb, still_since, warned_still = None, time.time(), False

    def save_review(label, frame_now):
        """With --save-hits: save this frame and the 4 s before it to hits/<time>_<label>/."""
        if not args.save_hits:
            return
        if not saver.enabled:
            return
        d = hits_dir / f"{time.strftime('%Y%m%d_%H%M%S')}_{label}"
        for i, (tt, fr) in enumerate(recent):
            if not saver.save(d / f"before_{i}_{tt - t0:+.1f}s.jpg", fr):
                return
        saver.save(d / "moment.jpg", frame_now)

    video_watch = BadVideoWatch(float(cfg.get("reconnect_on_bad_video_s", 4)),
                                float(cfg.get("reconnect_on_dark_video_s", 15)))
    log.info("Watching for: %s", ", ".join(
        e.label for e in active))

    try:
        while True:
            t0 = time.time()
            frame = source.read()
            if frame is None:
                if not waiting:
                    log.info("No video right now (chiaki-ng closed/minimized or card unplugged). Waiting...")
                    waiting = True
                time.sleep(2)
                continue
            if waiting:
                log.info("Video found, watching again.")
                waiting = False

            frame = normalize(frame, width)
            game = auto.game if auto else None
            shown = [e for e in active if e.applies_to(game)]  # only this game's boxes in --debug
            verdict = video_watch.update(frame, t0)
            if verdict == "reconnect":
                save_review("reconnect", frame)
            if verdict == "reconnect" and auto and auto.launching:
                if auto.request_restart("the video looks broken"):
                    log.info("The stream picture has looked broken for a while")
            if verdict != "ok":
                if args.debug:
                    cv2.imshow("watchdog debug (q to quit)", draw_debug(frame, shown))
                    cv2.waitKey(1)
                time.sleep(max(0.0, period - (time.time() - t0)))
                continue  # don't look for events in a broken picture
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            for ev in active:
                if not ev.applies_to(game):
                    ev.score = 0.0
                    continue
                if ev.update(gray, t0, frame):
                    log.info("EVENT %s (score %.2f)", ev.label, ev.score)
                    notify(ev, args.dry_run)
                    save_review(ev.key, frame)
                review = getattr(ev, "review", None)
                if review:
                    ev.review = None
                    save_review(f"{ev.key}_{review[0]}", review[1])
            if t0 - last_kept >= 0.5:
                recent.append((t0, frame))
                last_kept = t0
                thumb = cv2.resize(gray, (64, 36), interpolation=cv2.INTER_AREA).astype(np.int16)
                if last_thumb is None or np.abs(thumb - last_thumb).mean() > 0.5:
                    still_since = t0
                elif t0 - still_since > 60 and not warned_still:
                    log.warning("The picture hasn't changed for a minute. If chiaki-ng is hidden and "
                                "this keeps happening during play, it may stop drawing while off-screen: "
                                "set \"hide_window\": false under autoconnect in config.json.")
                    warned_still = True
                last_thumb = thumb

            if args.debug:
                cv2.imshow("watchdog debug (q to quit)", draw_debug(frame, shown))
                if cv2.waitKey(1) & 0xFF == ord("q"):
                    break
            time.sleep(max(0.0, period - (time.time() - t0)))
    except KeyboardInterrupt:
        pass
    finally:
        if auto:
            auto.stop()
        cv2.destroyAllWindows()
        log.info("Stopped.")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        # In the background there's no console, so make sure crashes reach the log.
        log.exception("The watchdog crashed")
        raise
