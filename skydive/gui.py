"""Native always-on-top Windows Desktop GUI for Skydive Companion (Edge WebView2 via pywebview).

Features:
- True transparent, frameless, always-on-top floating blue cloud companion anchored top-center.
- Grows cleanly downward when the floating white speech bubble, Helium Medium warning,
  or minimal command drawer opens (the cloud orb never jumps vertically).
- One-click switch between Floating Companion and Full Studio Cockpit view.
- Never applies WDA_EXCLUDEFROMCAPTURE to the transparent companion window (prevents
  black-box GPU driver bugs on Windows 11); only applies it to opaque Cockpit windows.
- Global `Alt+Space` hotkey to toggle/summon the companion from any Windows app.
"""

from __future__ import annotations

import asyncio
import ctypes
import threading
import time
from ctypes import wintypes
from pathlib import Path

from aiohttp import web

from .config import BUNDLE_DIR, RuntimeConfig
from .native_win import IS_WINDOWS
from .server import SkydiveServer

PILL_W = 360
PILL_COMPACT_H = 112
PILL_BUBBLE_H = 196
PILL_EXPANDED_H = 376
COCKPIT_W = 1220
COCKPIT_H = 760

WDA_EXCLUDEFROMCAPTURE = 0x00000011
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_ROUND = 2
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_ASYNCWINDOWPOS = 0x4000


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class _MARGINS(ctypes.Structure):
    _fields_ = [
        ("cxLeftWidth", ctypes.c_int),
        ("cxRightWidth", ctypes.c_int),
        ("cyTopHeight", ctypes.c_int),
        ("cyBottomHeight", ctypes.c_int),
    ]


def _get_hwnd_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    if not IS_WINDOWS or not hwnd:
        return None
    try:
        rc = _RECT()
        if ctypes.windll.user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc)):
            return int(rc.left), int(rc.top), int(rc.right - rc.left), int(rc.bottom - rc.top)
    except Exception:
        pass
    return None


def _set_hwnd_topmost_async(hwnd: int, topmost: bool) -> None:
    """Non-blocking async topmost update (never deadlocks the WinForms/WebView2 UI thread)."""
    if not IS_WINDOWS or not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        z = wintypes.HWND(HWND_TOPMOST if topmost else HWND_NOTOPMOST)
        user32.SetWindowPos(
            wintypes.HWND(hwnd),
            z,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_ASYNCWINDOWPOS,
        )
    except Exception:
        pass


def _move_resize_hwnd_async(hwnd: int, x: int, y: int, w: int, h: int, topmost: bool) -> bool:
    """Single atomic non-blocking move + resize + z-order call (zero Control.Invoke stall)."""
    if not IS_WINDOWS or not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        z = wintypes.HWND(HWND_TOPMOST if topmost else HWND_NOTOPMOST)
        return bool(
            user32.SetWindowPos(
                wintypes.HWND(hwnd),
                z,
                int(x),
                int(y),
                int(w),
                int(h),
                SWP_NOACTIVATE | SWP_ASYNCWINDOWPOS,
            )
        )
    except Exception:
        return False


_LOGO_CONTOUR_CACHE: dict[tuple[str, float], list[tuple[float, float]]] = {}


def extract_logo_contour(
    logo_path: Path | None = None,
    inset_px: float = 1.5,
) -> list[tuple[float, float]]:
    """Extract normalized (0..1) outer alpha contour of the logo PNG for Form.Region clipping."""
    path = Path(logo_path) if logo_path is not None else (BUNDLE_DIR / "static" / "skydive-logo.png")
    cache_key = (str(path), float(inset_px))
    if cache_key in _LOGO_CONTOUR_CACHE:
        return _LOGO_CONTOUR_CACHE[cache_key]

    try:
        import cv2
        import numpy as np
        from PIL import Image

        if not path.is_file():
            return []
        rgba = np.asarray(Image.open(path).convert("RGBA"))
        h, w = rgba.shape[:2]
        if h <= 0 or w <= 0:
            return []
        alpha = rgba[:, :, 3]
        mask = (alpha >= 140).astype(np.uint8) * 255
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        if not contours:
            return []
        cnt = max(contours, key=cv2.contourArea)
        eps = 0.0028 * cv2.arcLength(cnt, True)
        approx = cv2.approxPolyDP(cnt, eps, True).reshape(-1, 2).astype(np.float64)
        if len(approx) < 8:
            return []

        cx = float(np.mean(approx[:, 0]))
        cy = float(np.mean(approx[:, 1]))
        inset = float(inset_px)
        pts: list[tuple[float, float]] = []
        for px, py in approx:
            dx = px - cx
            dy = py - cy
            dist = (dx * dx + dy * dy) ** 0.5
            if dist > inset and inset > 0.0:
                scale = (dist - inset) / dist
                px = cx + dx * scale
                py = cy + dy * scale
            nx = max(0.0, min(1.0, px / float(w)))
            ny = max(0.0, min(1.0, py / float(h)))
            pts.append((round(nx, 4), round(ny, 4)))

        _LOGO_CONTOUR_CACHE[cache_key] = pts
        return pts
    except Exception:
        return []


def _build_round_rect_path(path_cls, x: float, y: float, w: float, h: float, radius: float):
    """Build a GraphicsPath rounded rectangle inset cleanly inside (x, y, w, h)."""
    path = path_cls()
    w = max(2.0, float(w))
    h = max(2.0, float(h))
    r = max(0.0, min(float(radius), w * 0.5, h * 0.5))
    if r < 2.0:
        from System.Drawing import RectangleF

        path.AddRectangle(RectangleF(float(x), float(y), w, h))
        return path
    d = r * 2.0
    path.AddArc(float(x), float(y), d, d, 180.0, 90.0)
    path.AddArc(float(x + w - d), float(y), d, d, 270.0, 90.0)
    path.AddArc(float(x + w - d), float(y + h - d), d, d, 0.0, 90.0)
    path.AddArc(float(x), float(y + h - d), d, d, 90.0, 90.0)
    path.CloseFigure()
    return path


def _clear_winforms_region(window, opaque_hex: str = "#fcfbf8") -> None:
    """Restore a full rectangular opaque WinForms window (used when switching to Cockpit)."""
    if not IS_WINDOWS or window is None:
        return
    try:
        import clr

        clr.AddReference("System.Drawing")
        from System import Action
        from System.Drawing import Color, ColorTranslator

        form = window.native
        if form is None:
            return

        def _apply() -> None:
            old = form.Region
            form.Region = None
            if old is not None:
                old.Dispose()
            form.TransparencyKey = Color.Empty
            form.AllowTransparency = False
            form.BackColor = ColorTranslator.FromHtml(opaque_hex)

        form.BeginInvoke(Action(_apply))
    except Exception:
        pass


def _apply_winforms_hit_region(
    window,
    payload: dict,
    logo_contour: list[tuple[float, float]],
) -> None:
    """Clip the frameless WebView2 window strictly to the union of visible UI element shapes.

    Using Form.Region (instead of TransparencyKey=Magenta) keeps DirectComposition
    WebView2 surfaces 100% clickable, hoverable, draggable, and keyboard-typable while
    everything outside the visible shapes is cut out and completely click-through.
    Always uses BeginInvoke (never blocking Invoke) and region.Union per shape (never
    single FillMode.Alternate GraphicsPath which punches holes where shapes overlap).
    """
    if not IS_WINDOWS or window is None:
        return
    shapes = payload.get("shapes") or []
    if not shapes:
        return
    try:
        import clr

        clr.AddReference("System.Drawing")
        from System import Action, Array
        from System.Drawing import PointF, Region
        from System.Drawing.Drawing2D import GraphicsPath

        form = window.native
        if form is None:
            return

        vw = float(payload.get("vw") or 0.0)
        dpr = float(payload.get("dpr") or 1.0)

        def _apply() -> None:
            try:
                client_w = float(form.ClientSize.Width)
                scale = (client_w / vw) if (vw > 0.0 and client_w > 0.0) else dpr
                if scale <= 0.0:
                    scale = 1.0

                region = Region()
                region.MakeEmpty()
                added = 0

                for s in shapes:
                    kind = str(s.get("kind") or "roundrect")
                    sx = float(s.get("x") or 0.0) * scale
                    sy = float(s.get("y") or 0.0) * scale
                    sw = float(s.get("w") or 0.0) * scale
                    sh = float(s.get("h") or 0.0) * scale
                    if sw < 2.0 or sh < 2.0:
                        continue

                    path = None
                    try:
                        if kind == "logo" and logo_contour:
                            path = GraphicsPath()
                            pts = [
                                PointF(float(sx + nx * sw), float(sy + ny * sh))
                                for nx, ny in logo_contour
                            ]
                            path.AddPolygon(Array[PointF](pts))
                        elif kind == "ellipse" or kind == "logo":
                            path = GraphicsPath()
                            path.AddEllipse(
                                float(sx + 1.0),
                                float(sy + 1.0),
                                max(4.0, float(sw - 2.0)),
                                max(4.0, float(sh - 2.0)),
                            )
                        else:
                            sr = float(s.get("r") or 0.0) * scale
                            path = _build_round_rect_path(
                                GraphicsPath,
                                sx,
                                sy,
                                max(4.0, sw),
                                max(4.0, sh),
                                sr,
                            )
                        region.Union(path)
                        added += 1
                    finally:
                        if path is not None:
                            path.Dispose()

                if added == 0:
                    region.Dispose()
                    return

                old = form.Region
                form.Region = region
                if old is not None:
                    old.Dispose()
            except Exception:
                pass

        form.BeginInvoke(Action(_apply))
    except Exception:
        pass


def _initial_compact_payload(vw: int = PILL_W, vh: int = PILL_COMPACT_H) -> dict:
    """Fallback compact silhouette region applied immediately before JS reports exact DOM rects."""
    cx = vw * 0.5
    return {
        "vw": vw,
        "vh": vh,
        "dpr": 1.0,
        "shapes": [
            {"kind": "logo", "x": cx - 33.0, "y": 7.0, "w": 66.0, "h": 66.0},
            {"kind": "roundrect", "x": cx - 44.0, "y": 62.0, "w": 88.0, "h": 30.0, "r": 15.0},
        ],
    }


def _apply_win32_window_polish(
    title: str,
    *,
    transparent: bool = False,
    exclude_from_capture: bool = False,
    topmost: bool = True,
) -> int | None:
    """Apply async HWND_TOPMOST and optional capture exclusion / rounded corners for opaque windows."""
    if not IS_WINDOWS:
        return None
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, title)
        if not hwnd:
            return None

        if topmost:
            _set_hwnd_topmost_async(int(hwnd), True)

        if not transparent:
            if exclude_from_capture:
                try:
                    user32.SetWindowDisplayAffinity(
                        wintypes.HWND(hwnd), wintypes.DWORD(WDA_EXCLUDEFROMCAPTURE)
                    )
                except Exception:
                    pass
            try:
                pref = ctypes.c_int(DWMWCP_ROUND)
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    wintypes.HWND(hwnd),
                    wintypes.DWORD(DWMWA_WINDOW_CORNER_PREFERENCE),
                    ctypes.byref(pref),
                    ctypes.sizeof(pref),
                )
            except Exception:
                pass
        return int(hwnd)
    except Exception:
        return None


class TopmostWatchdog:
    """Non-blocking async topmost reinforcement (only fires if WS_EX_TOPMOST was stripped)."""

    def __init__(self, get_hwnd, get_enabled) -> None:
        self._get_hwnd = get_hwnd
        self._get_enabled = get_enabled
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not IS_WINDOWS or (self._thread and self._thread.is_alive()):
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, name="skydive-topmost", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.5)

    def _loop(self) -> None:
        GWL_EXSTYLE = -20
        WS_EX_TOPMOST = 0x00000008
        user32 = ctypes.windll.user32
        while not self._stop_evt.is_set():
            if self._get_enabled():
                hwnd = self._get_hwnd()
                if hwnd:
                    ex = user32.GetWindowLongW(wintypes.HWND(hwnd), GWL_EXSTYLE)
                    if not (ex & WS_EX_TOPMOST):
                        _set_hwnd_topmost_async(hwnd, True)
            self._stop_evt.wait(1.5)


class GlobalSummonHotkey:
    """Lightweight global Alt+Space listener to show/hide the floating Skydive companion."""

    def __init__(self, on_toggle) -> None:
        self._on_toggle = on_toggle
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not IS_WINDOWS or (self._thread and self._thread.is_alive()):
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, name="skydive-summon", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.5)

    def _loop(self) -> None:
        user32 = ctypes.windll.user32
        vk_menu = 0x12  # Alt
        vk_space = 0x20
        was_pressed = False
        while not self._stop_evt.is_set():
            alt_down = bool(user32.GetAsyncKeyState(vk_menu) & 0x8000)
            space_down = bool(user32.GetAsyncKeyState(vk_space) & 0x8000)
            combo = alt_down and space_down
            if combo and not was_pressed:
                try:
                    self._on_toggle()
                except Exception:
                    pass
            was_pressed = combo
            self._stop_evt.wait(0.03)


class EmbeddedServerThread:
    """Runs SkydiveServer's aiohttp event loop on a dedicated background thread."""

    def __init__(self, config: RuntimeConfig, dry_run_input: bool = False) -> None:
        self.config = config
        self.dry_run_input = dry_run_input
        self.server = SkydiveServer(config, dry_run_input=dry_run_input)
        self.port: int = config.port
        self._ready_evt = threading.Event()
        self._error: BaseException | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_async_evt: asyncio.Event | None = None
        self._thread: threading.Thread | None = None

    def start(self, timeout_s: float = 10.0) -> str:
        self._thread = threading.Thread(target=self._run, name="skydive-http", daemon=True)
        self._thread.start()
        if not self._ready_evt.wait(timeout=timeout_s):
            raise TimeoutError("Timed out starting embedded Skydive server")
        if self._error is not None:
            raise self._error
        return f"http://{self.config.host}:{self.port}"

    def stop(self) -> None:
        if self._loop and self._stop_async_evt and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._stop_async_evt.set)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._serve())
        except BaseException as exc:
            self._error = exc
            self._ready_evt.set()
        finally:
            loop.close()

    async def _serve(self) -> None:
        self._stop_async_evt = asyncio.Event()
        app = self.server.create_app()
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            site = web.TCPSite(runner, self.config.host, self.config.port)
            await site.start()
        except OSError:
            site = web.TCPSite(runner, self.config.host, 0)
            await site.start()
        sockets = site._server.sockets if site._server else []
        if sockets:
            self.port = int(sockets[0].getsockname()[1])
        self._ready_evt.set()

        await self._stop_async_evt.wait()
        await runner.cleanup()


class DesktopWindowBridge:
    """JS-to-Python bridge exposed as `window.pywebview.api` inside the native GUI."""

    def __init__(self, base_url: str, screen_w: int, screen_h: int) -> None:
        self._base_url = base_url
        self._screen_w = screen_w
        self._screen_h = screen_h
        self._window = None
        self._hwnd: int | None = None
        self._view_mode = "pill"  # "pill" | "cockpit"
        self._visible = True
        self._always_on_top = True
        self._pill_height = PILL_COMPACT_H
        self._logo_contour = extract_logo_contour(BUNDLE_DIR / "static" / "skydive-logo.png")
        self._last_region_sig = None

    def attach(self, window) -> None:
        self._window = window

    def set_hwnd(self, hwnd: int | None) -> None:
        self._hwnd = hwnd

    @property
    def always_on_top(self) -> bool:
        return self._always_on_top

    def set_hit_regions(self, payload: dict) -> dict:
        """Dynamically clip the pill window to the exact union of visible DOM elements."""
        if not self._window or self._view_mode != "pill" or not isinstance(payload, dict):
            return {"ok": False}
        shapes = payload.get("shapes") or []
        if not shapes:
            return {"ok": False}
        sig = (
            round(float(payload.get("vw") or 0.0)),
            tuple(
                (
                    str(s.get("kind") or "roundrect"),
                    round(float(s.get("x") or 0.0)),
                    round(float(s.get("y") or 0.0)),
                    round(float(s.get("w") or 0.0)),
                    round(float(s.get("h") or 0.0)),
                    round(float(s.get("r") or 0.0)),
                )
                for s in shapes
            ),
        )
        if sig == self._last_region_sig:
            return {"ok": True, "cached": True}
        self._last_region_sig = sig
        _apply_winforms_hit_region(self._window, payload, self._logo_contour)
        return {"ok": True, "count": len(shapes)}

    def set_always_on_top(self, enabled: bool) -> dict:
        self._always_on_top = bool(enabled)
        if self._hwnd:
            _set_hwnd_topmost_async(self._hwnd, self._always_on_top)
        elif self._window:
            try:
                self._window.on_top = self._always_on_top
            except Exception:
                pass
        return {"ok": True, "always_on_top": self._always_on_top}

    def _top_center_xy(self, width: int) -> tuple[int, int]:
        x = max(16, (self._screen_w - width) // 2)
        y = 18
        return x, y

    def set_pill_height(self, height: int) -> dict:
        """Top-anchored downward resize so the mouse logo never jumps vertically."""
        if not self._window or self._view_mode != "pill":
            return {"ok": False}
        h = max(PILL_COMPACT_H, min(520, int(height)))
        if h == self._pill_height:
            return {"ok": True, "height": h}
        self._pill_height = h
        self._last_region_sig = None

        if self._hwnd:
            rc = _get_hwnd_rect(self._hwnd)
            if rc:
                cur_x, cur_y, _, _ = rc
                _move_resize_hwnd_async(self._hwnd, cur_x, cur_y, PILL_W, h, self._always_on_top)
                return {"ok": True, "height": h}

        try:
            self._window.resize(PILL_W, h)
        except Exception:
            pass
        return {"ok": True, "height": h}

    def open_cockpit(self) -> dict:
        """Expand floating companion into the full Skydive Studio Cockpit window."""
        if not self._window:
            return {"ok": False}
        self._view_mode = "cockpit"
        self._last_region_sig = None
        _clear_winforms_region(self._window, "#fcfbf8")
        w = min(COCKPIT_W, max(920, self._screen_w - 80))
        h = min(COCKPIT_H, max(600, self._screen_h - 90))
        x = max(20, (self._screen_w - w) // 2)
        y = max(20, (self._screen_h - h) // 2)
        if self._hwnd:
            _move_resize_hwnd_async(self._hwnd, x, y, w, h, self._always_on_top)
        else:
            try:
                self._window.resize(w, h)
                self._window.move(x, y)
            except Exception:
                pass
        try:
            self._window.load_url(f"{self._base_url}/?native=1")
        except Exception:
            pass
        return {"ok": True, "view": "cockpit"}

    def open_pill(self) -> dict:
        """Snap back to the floating top-center Skydive mouse companion."""
        if not self._window:
            return {"ok": False}
        self._view_mode = "pill"
        self._pill_height = PILL_COMPACT_H
        self._last_region_sig = None
        x, y = self._top_center_xy(PILL_W)
        if self._hwnd:
            _move_resize_hwnd_async(self._hwnd, x, y, PILL_W, PILL_COMPACT_H, self._always_on_top)
        else:
            try:
                self._window.resize(PILL_W, PILL_COMPACT_H)
                self._window.move(x, y)
            except Exception:
                pass
        _apply_winforms_hit_region(
            self._window, _initial_compact_payload(PILL_W, PILL_COMPACT_H), self._logo_contour
        )
        try:
            self._window.load_url(f"{self._base_url}/pill")
        except Exception:
            pass
        return {"ok": True, "view": "pill"}

    def toggle_visibility(self) -> dict:
        if not self._window:
            return {"ok": False}
        try:
            if self._visible:
                self._window.hide()
                self._visible = False
            else:
                self._window.show()
                self._visible = True
        except Exception:
            pass
        return {"ok": True, "visible": self._visible}

    def hide_window(self) -> dict:
        if not self._window:
            return {"ok": False}
        try:
            self._window.hide()
            self._visible = False
        except Exception:
            pass
        return {"ok": True}

    def close_app(self) -> dict:
        if not self._window:
            return {"ok": False}
        try:
            self._window.destroy()
        except Exception:
            pass
        return {"ok": True}


def launch_desktop_gui(
    config: RuntimeConfig,
    *,
    start_view: str = "pill",
    dry_run_input: bool = False,
) -> None:
    """Start embedded Skydive server + native always-on-top Edge WebView2 floating GUI."""
    config.native_overlay = True
    embedded = EmbeddedServerThread(config, dry_run_input=dry_run_input)
    base_url = embedded.start()

    import webview

    screen_w, screen_h = embedded.server.controller.get_screen_size()
    bridge = DesktopWindowBridge(base_url=base_url, screen_w=screen_w, screen_h=screen_h)

    title = "ZCursor"
    is_pill = start_view != "cockpit"
    if is_pill:
        w, h = PILL_W, PILL_COMPACT_H
        x = max(16, (screen_w - w) // 2)
        y = 18
        url = f"{base_url}/pill"
        on_top = True
        frameless = True
        transparent = False
        shadow = False
        resizable = False
        bg_color = "#ebf6ff"
        bridge._view_mode = "pill"
    else:
        w = min(COCKPIT_W, max(920, screen_w - 80))
        h = min(COCKPIT_H, max(600, screen_h - 90))
        x = max(20, (screen_w - w) // 2)
        y = max(20, (screen_h - h) // 2)
        url = f"{base_url}/?native=1"
        on_top = True
        frameless = False
        transparent = False
        shadow = True
        resizable = True
        bg_color = "#fcfbf8"
        bridge._view_mode = "cockpit"

    window = webview.create_window(
        title=title,
        url=url,
        js_api=bridge,
        width=w,
        height=h,
        x=x,
        y=y,
        resizable=resizable,
        min_size=(260, 96) if is_pill else (900, 560),
        frameless=frameless,
        easy_drag=False,
        shadow=shadow,
        transparent=transparent,
        on_top=on_top,
        background_color=bg_color,
        text_select=True,
    )
    bridge.attach(window)

    summon = GlobalSummonHotkey(on_toggle=bridge.toggle_visibility)
    topmost_guard = TopmostWatchdog(
        get_hwnd=lambda: bridge._hwnd,
        get_enabled=lambda: bridge.always_on_top and bridge._visible,
    )

    def _on_loaded() -> None:
        time.sleep(0.08)
        hwnd = _apply_win32_window_polish(
            title,
            transparent=is_pill,
            exclude_from_capture=not is_pill,
            topmost=True,
        )
        bridge.set_hwnd(hwnd)
        if is_pill and hwnd:
            _move_resize_hwnd_async(hwnd, x, y, PILL_W, PILL_COMPACT_H, True)
            _apply_winforms_hit_region(
                window,
                _initial_compact_payload(PILL_W, PILL_COMPACT_H),
                bridge._logo_contour,
            )
        topmost_guard.start()

    def _on_shown() -> None:
        threading.Thread(target=_on_loaded, daemon=True).start()
        summon.start()

    window.events.shown += _on_shown

    ico_path = BUNDLE_DIR / "static" / "zcursor.ico"
    try:
        webview.start(
            gui="edgechromium" if IS_WINDOWS else None,
            debug=False,
            icon=str(ico_path) if ico_path.is_file() else None,
        )
    finally:
        topmost_guard.stop()
        summon.stop()
        embedded.stop()
