"""Sub-millisecond native Windows input automation + global double-Esc kill switch.

Uses Win32 `SendInput` directly through `ctypes` instead of `pyautogui`'s
100ms-per-call pauses, delivering <1ms input dispatch and DPI-accurate 0..1000
normalized coordinate mapping.
"""

from __future__ import annotations

import ctypes
import math
import os
import sys
import threading
import time
from ctypes import wintypes
from typing import Callable

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    # Enable Per-Monitor DPI awareness v2 so screen metrics & coordinates stay 1:1.
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass

    INPUT_MOUSE = 0
    INPUT_KEYBOARD = 1

    MOUSEEVENTF_MOVE = 0x0001
    MOUSEEVENTF_LEFTDOWN = 0x0002
    MOUSEEVENTF_LEFTUP = 0x0004
    MOUSEEVENTF_RIGHTDOWN = 0x0008
    MOUSEEVENTF_RIGHTUP = 0x0010
    MOUSEEVENTF_MIDDLEDOWN = 0x0020
    MOUSEEVENTF_MIDDLEUP = 0x0040
    MOUSEEVENTF_WHEEL = 0x0800
    MOUSEEVENTF_ABSOLUTE = 0x8000
    MOUSEEVENTF_VIRTUALDESK = 0x4000

    KEYEVENTF_EXTENDEDKEY = 0x0001
    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_UNICODE = 0x0004

    SM_CXSCREEN = 0
    SM_CYSCREEN = 1
    WHEEL_DELTA = 120

    ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

    class POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [
            ("mi", MOUSEINPUT),
            ("ki", KEYBDINPUT),
            ("hi", HARDWAREINPUT),
        ]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]

    user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
    user32.SendInput.restype = wintypes.UINT

    GW_HWNDNEXT = 2
    GWL_EXSTYLE = -20
    WS_EX_TOOLWINDOW = 0x00000080
    SW_RESTORE = 9
    _SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}


def get_hwnd_pid(hwnd: int) -> int:
    """Return the owning process ID for a Win32 window handle (0 if unavailable)."""
    if not IS_WINDOWS or not hwnd:
        return 0
    pid = wintypes.DWORD(0)
    try:
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    except Exception:
        return 0
    return int(pid.value)


def is_valid_external_window(hwnd: int, own_pid: int) -> bool:
    """Return True if hwnd is a visible, non-minimized, non-shell window owned by another app."""
    if not IS_WINDOWS or not hwnd:
        return False
    h = wintypes.HWND(hwnd)
    try:
        if not user32.IsWindow(h) or not user32.IsWindowVisible(h) or user32.IsIconic(h):
            return False
        if get_hwnd_pid(hwnd) == own_pid:
            return False
        ex_style = user32.GetWindowLongW(h, GWL_EXSTYLE)
        if ex_style & WS_EX_TOOLWINDOW:
            return False
        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(h, cls_buf, 128)
        if cls_buf.value in _SHELL_CLASSES:
            return False
        rc = wintypes.RECT()
        if not user32.GetWindowRect(h, ctypes.byref(rc)):
            return False
        if (rc.right - rc.left) < 40 or (rc.bottom - rc.top) < 40:
            return False
        return True
    except Exception:
        return False


def find_top_external_window(own_pid: int, title_hint: str = "") -> int:
    """Walk Z-order to find the topmost valid external window (optionally matching title_hint)."""
    if not IS_WINDOWS:
        return 0
    hint = (title_hint or "").strip().lower()
    fallback = 0
    try:
        hwnd = int(user32.GetTopWindow(None) or 0)
        seen = 0
        while hwnd and seen < 250:
            seen += 1
            if is_valid_external_window(hwnd, own_pid):
                if not fallback:
                    fallback = hwnd
                if hint:
                    buf = ctypes.create_unicode_buffer(256)
                    user32.GetWindowTextW(wintypes.HWND(hwnd), buf, 256)
                    if hint in buf.value.lower():
                        return hwnd
                else:
                    return hwnd
            hwnd = int(user32.GetWindow(wintypes.HWND(hwnd), GW_HWNDNEXT) or 0)
    except Exception:
        pass
    return 0 if hint else fallback


def focus_window(hwnd: int, settle_ms: int = 50) -> bool:
    """Reliably bring hwnd to the Windows foreground via AttachThreadInput + SetForegroundWindow."""
    if not IS_WINDOWS or not hwnd:
        return False
    h = wintypes.HWND(hwnd)
    if not user32.IsWindow(h):
        return False
    try:
        if user32.IsIconic(h):
            user32.ShowWindow(h, SW_RESTORE)
        fg = user32.GetForegroundWindow()
        fg_tid = int(user32.GetWindowThreadProcessId(fg, None)) if fg else 0
        tgt_tid = int(user32.GetWindowThreadProcessId(h, None))
        cur_tid = int(ctypes.windll.kernel32.GetCurrentThreadId())

        attached_fg = False
        attached_tgt = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            if tgt_tid and tgt_tid != cur_tid and tgt_tid != fg_tid:
                attached_tgt = bool(user32.AttachThreadInput(cur_tid, tgt_tid, True))
            user32.BringWindowToTop(h)
            user32.SetForegroundWindow(h)
        finally:
            if attached_tgt:
                user32.AttachThreadInput(cur_tid, tgt_tid, False)
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        if settle_ms > 0:
            time.sleep(settle_ms / 1000.0)
        return True
    except Exception:
        return False


VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "option": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "printscreen": 0x2C,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "win": 0x5B,
    "super": 0x5B,
    "cmd": 0x5B,
    "meta": 0x5B,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    "volumemute": 0xAD,
    "mute": 0xAD,
    "volumedown": 0xAE,
    "volumeup": 0xAF,
    "nexttrack": 0xB0,
    "prevtrack": 0xB1,
    "mediastop": 0xB2,
    "playpause": 0xB3,
}


def denormalize(x: int, y: int, screen_w: int, screen_h: int) -> tuple[int, int]:
    """Convert Gemini normalized 0..1000 coordinates into exact pixel coordinates."""
    cx = max(0, min(1000, int(x)))
    cy = max(0, min(1000, int(y)))
    px = int(round((cx / 1000.0) * max(1, screen_w - 1)))
    py = int(round((cy / 1000.0) * max(1, screen_h - 1)))
    return px, py


def _send_inputs(items: list["INPUT"]) -> None:
    if not IS_WINDOWS or not items:
        return
    arr = (INPUT * len(items))(*items)
    user32.SendInput(len(items), arr, ctypes.sizeof(INPUT))


def _mouse_abs(px: int, py: int, screen_w: int, screen_h: int) -> tuple[int, int]:
    ax = int(round(px * 65535 / max(1, screen_w - 1)))
    ay = int(round(py * 65535 / max(1, screen_h - 1)))
    return max(0, min(65535, ax)), max(0, min(65535, ay))


class NativeInputController:
    """Direct Win32 input dispatcher with Skydive's own independent virtual cursor mode.

    When `own_input=True`, mouse clicks and scrolls execute in a single atomic Win32
    `SendInput` batch that saves the user's real cursor position, clicks/scrolls at
    Skydive's target, and restores the user's real cursor in <1ms — while Skydive's
    own glowing AI mouse cursor stays visibly parked on the overlay!
    """

    def __init__(self, dry_run: bool = False) -> None:
        self.dry_run = dry_run
        self.ai_x: int = 500
        self.ai_y: int = 500
        self._own_pid: int = os.getpid()
        self._last_external_hwnd: int = 0

    def get_foreground_hwnd(self) -> int:
        if not IS_WINDOWS:
            return 0
        try:
            return int(user32.GetForegroundWindow() or 0)
        except Exception:
            return 0

    def ensure_external_focus(self, settle_ms: int = 45) -> bool:
        """Ensure a real external app (never Skydive itself) holds keyboard focus before typing."""
        if self.dry_run or not IS_WINDOWS:
            return True
        fg = self.get_foreground_hwnd()
        if fg and get_hwnd_pid(fg) != self._own_pid and is_valid_external_window(fg, self._own_pid):
            self._last_external_hwnd = fg
            return True

        target = 0
        if self._last_external_hwnd and is_valid_external_window(self._last_external_hwnd, self._own_pid):
            target = self._last_external_hwnd
        else:
            target = find_top_external_window(self._own_pid)

        if target:
            ok = focus_window(target, settle_ms=settle_ms)
            if ok:
                self._last_external_hwnd = target
            return ok
        return False

    def wait_and_focus_new_window(
        self,
        prev_hwnd: int,
        app_hint: str = "",
        timeout_s: float = 1.4,
    ) -> bool:
        """Wait for a freshly launched app window to appear, focus it, and let its input initialize."""
        if self.dry_run or not IS_WINDOWS:
            return True
        deadline = time.monotonic() + max(0.15, float(timeout_s))
        t0 = time.monotonic()
        while time.monotonic() < deadline:
            fg = self.get_foreground_hwnd()
            if fg and fg != prev_hwnd and get_hwnd_pid(fg) != self._own_pid:
                self._last_external_hwnd = fg
                time.sleep(0.065)
                return True
            if app_hint:
                hit = find_top_external_window(self._own_pid, title_hint=app_hint)
                if hit and (hit != prev_hwnd or (time.monotonic() - t0) > 0.25):
                    ok = focus_window(hit, settle_ms=65)
                    if ok:
                        self._last_external_hwnd = hit
                    return ok
            time.sleep(0.04)
        return self.ensure_external_focus(settle_ms=60)

    def get_screen_size(self) -> tuple[int, int]:
        if not IS_WINDOWS:
            return 1440, 900
        return int(user32.GetSystemMetrics(SM_CXSCREEN)), int(user32.GetSystemMetrics(SM_CYSCREEN))

    def get_cursor_pos(self) -> tuple[int, int]:
        if not IS_WINDOWS:
            return 0, 0
        pt = POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        return int(pt.x), int(pt.y)

    def move_to(self, x: int, y: int, screen_w: int, screen_h: int, glide_ms: int = 0) -> tuple[int, int]:
        tx, ty = denormalize(x, y, screen_w, screen_h)
        if self.dry_run or not IS_WINDOWS:
            return tx, ty

        if glide_ms <= 0:
            ax, ay = _mouse_abs(tx, ty, screen_w, screen_h)
            inp = INPUT(
                type=INPUT_MOUSE,
                union=_INPUT_UNION(
                    mi=MOUSEINPUT(dx=ax, dy=ay, mouseData=0, dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, time=0, dwExtraInfo=0)
                ),
            )
            _send_inputs([inp])
            return tx, ty

        sx, sy = self.get_cursor_pos()
        steps = max(4, min(14, glide_ms // 12))
        dt = (glide_ms / 1000.0) / steps
        for i in range(1, steps + 1):
            # Cubic ease-out for crisp Skydive cursor glide
            t = 1.0 - math.pow(1.0 - i / steps, 3)
            cx = int(round(sx + (tx - sx) * t))
            cy = int(round(sy + (ty - sy) * t))
            ax, ay = _mouse_abs(cx, cy, screen_w, screen_h)
            inp = INPUT(
                type=INPUT_MOUSE,
                union=_INPUT_UNION(
                    mi=MOUSEINPUT(dx=ax, dy=ay, mouseData=0, dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, time=0, dwExtraInfo=0)
                ),
            )
            _send_inputs([inp])
            time.sleep(dt)
        return tx, ty

    def click(
        self,
        x: int,
        y: int,
        screen_w: int,
        screen_h: int,
        button: str = "left",
        clicks: int = 1,
        glide_ms: int = 0,
        own_input: bool = True,
    ) -> tuple[int, int]:
        self.ai_x, self.ai_y = int(x), int(y)
        px, py = denormalize(x, y, screen_w, screen_h)
        if self.dry_run or not IS_WINDOWS:
            return px, py

        btn = (button or "left").lower()
        if btn == "right":
            down_f, up_f = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
        elif btn == "middle":
            down_f, up_f = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
        else:
            down_f, up_f = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP

        count = max(1, min(3, int(clicks or 1)))

        if own_input:
            # Save user's real mouse, warp + click target, and restore user's real mouse atomically!
            ux, uy = self.get_cursor_pos()
            tx_abs, ty_abs = _mouse_abs(px, py, screen_w, screen_h)
            ux_abs, uy_abs = _mouse_abs(ux, uy, screen_w, screen_h)
            move_to_target = INPUT(
                type=INPUT_MOUSE,
                union=_INPUT_UNION(mi=MOUSEINPUT(tx_abs, ty_abs, 0, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, 0, 0)),
            )
            restore_user = INPUT(
                type=INPUT_MOUSE,
                union=_INPUT_UNION(mi=MOUSEINPUT(ux_abs, uy_abs, 0, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, 0, 0)),
            )
            if count == 1:
                _send_inputs(
                    [
                        move_to_target,
                        INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, down_f, 0, 0))),
                        INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, up_f, 0, 0))),
                        restore_user,
                    ]
                )
            else:
                _send_inputs([move_to_target])
                for idx in range(count):
                    _send_inputs(
                        [
                            INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, down_f, 0, 0))),
                            INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, up_f, 0, 0))),
                        ]
                    )
                    if idx + 1 < count:
                        time.sleep(0.03)
                _send_inputs([restore_user])
            return px, py

        self.move_to(x, y, screen_w, screen_h, glide_ms=glide_ms)
        for idx in range(count):
            _send_inputs(
                [
                    INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, down_f, 0, 0))),
                    INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, up_f, 0, 0))),
                ]
            )
            if idx + 1 < count:
                time.sleep(0.035)
        return px, py

    def scroll(
        self,
        x: int,
        y: int,
        delta_y: int,
        screen_w: int,
        screen_h: int,
        own_input: bool = True,
    ) -> tuple[int, int]:
        self.ai_x, self.ai_y = int(x), int(y)
        px, py = denormalize(x, y, screen_w, screen_h)
        if self.dry_run or not IS_WINDOWS:
            return px, py
        amount = int(-delta_y * WHEEL_DELTA)
        wheel_data = ctypes.c_uint32(amount & 0xFFFFFFFF).value

        if own_input:
            ux, uy = self.get_cursor_pos()
            tx_abs, ty_abs = _mouse_abs(px, py, screen_w, screen_h)
            ux_abs, uy_abs = _mouse_abs(ux, uy, screen_w, screen_h)
            _send_inputs(
                [
                    INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(tx_abs, ty_abs, 0, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, 0, 0))),
                    INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, wheel_data, MOUSEEVENTF_WHEEL, 0, 0))),
                    INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(ux_abs, uy_abs, 0, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, 0, 0))),
                ]
            )
            return px, py

        self.move_to(x, y, screen_w, screen_h, glide_ms=0)
        inp = INPUT(
            type=INPUT_MOUSE,
            union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, wheel_data, MOUSEEVENTF_WHEEL, 0, 0)),
        )
        _send_inputs([inp])
        return px, py

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        screen_w: int,
        screen_h: int,
        glide_ms: int = 90,
        own_input: bool = True,
    ) -> tuple[tuple[int, int], tuple[int, int]]:
        self.ai_x, self.ai_y = int(x2), int(y2)
        if self.dry_run or not IS_WINDOWS:
            return denormalize(x1, y1, screen_w, screen_h), denormalize(x2, y2, screen_w, screen_h)
        saved = self.get_cursor_pos() if own_input else None
        p1 = self.move_to(x1, y1, screen_w, screen_h, glide_ms=0)
        _send_inputs([INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTDOWN, 0, 0)))])
        p2 = self.move_to(x2, y2, screen_w, screen_h, glide_ms=max(60, glide_ms))
        _send_inputs([INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTUP, 0, 0)))])
        if saved is not None:
            ux_abs, uy_abs = _mouse_abs(saved[0], saved[1], screen_w, screen_h)
            _send_inputs(
                [INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(ux_abs, uy_abs, 0, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, 0, 0)))]
            )
        return p1, p2

    def type_text(self, text: str, enter: bool = False) -> None:
        if self.dry_run or not IS_WINDOWS or not text:
            return
        self.ensure_external_focus()
        events: list[INPUT] = []
        for ch in text:
            if ch == "\n":
                events.append(INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(0x0D, 0, 0, 0, 0))))
                events.append(INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(0x0D, 0, KEYEVENTF_KEYUP, 0, 0))))
                continue
            code = ord(ch)
            events.append(INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(0, code, KEYEVENTF_UNICODE, 0, 0))))
            events.append(
                INPUT(
                    type=INPUT_KEYBOARD,
                    union=_INPUT_UNION(ki=KEYBDINPUT(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0)),
                )
            )
        if enter:
            events.append(INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(0x0D, 0, 0, 0, 0))))
            events.append(INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(0x0D, 0, KEYEVENTF_KEYUP, 0, 0))))
        # Send in one atomic SendInput batch (~0.5ms for a whole sentence!)
        _send_inputs(events)

    def press_keys(self, keys: list[str]) -> None:
        if self.dry_run or not IS_WINDOWS or not keys:
            return
        self.ensure_external_focus()
        vks: list[int] = []
        for raw_key in keys:
            k = raw_key.strip().lower()
            if k in VK_MAP:
                vks.append(VK_MAP[k])
            elif len(k) == 1:
                vk = user32.VkKeyScanW(ord(k)) & 0xFF
                if vk != 0xFF:
                    vks.append(vk)
        if not vks:
            return
        events: list[INPUT] = []
        for vk in vks:
            events.append(INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(vk, 0, 0, 0, 0))))
        for vk in reversed(vks):
            events.append(INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, 0))))
        _send_inputs(events)


class KillSwitchMonitor:
    """Global Double-Esc kill switch (matches ChatGPT Skydive's safety halt).

    Uses Win32 `GetAsyncKeyState(VK_ESCAPE)` polling every 25ms — zero global hooks,
    zero impact on system input latency.
    """

    def __init__(self, on_kill: Callable[[], None], window_s: float = 0.65) -> None:
        self._on_kill = on_kill
        self._window_s = window_s
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not IS_WINDOWS or (self._thread and self._thread.is_alive()):
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(
            target=self._loop, name="skydive-killswitch", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.5)

    def _loop(self) -> None:
        vk_esc = 0x1B
        was_down = False
        last_press = 0.0
        while not self._stop_evt.is_set():
            state = user32.GetAsyncKeyState(vk_esc)
            is_down = bool(state & 0x8000)
            if is_down and not was_down:
                now = time.monotonic()
                if (now - last_press) <= self._window_s:
                    last_press = 0.0
                    try:
                        self._on_kill()
                    except Exception:
                        pass
                else:
                    last_press = now
            was_down = is_down
            self._stop_evt.wait(0.025)
