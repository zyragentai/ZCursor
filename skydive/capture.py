"""Zero-idle-CPU screen capture buffer with speculative pre-capture & BGRX decode.

Optimizations for zero lag:
1. When idle (no Studio preview, no active task), the worker sleeps completely (0% CPU).
2. Supports `trigger_speculative_capture()` — called the instant Live Voice hears speech,
   so a fresh ~28 KB JPEG is already encoded in RAM before Groq Whisper finishes!
3. Uses `mss.MSS` + C-level `BGRX` decode + strided `zlib.crc32` diff skipping.
"""

from __future__ import annotations

import base64
import io
import threading
import time
import zlib
from dataclasses import dataclass
from typing import Callable

import mss
from PIL import Image

from .config import SpeedProfile


@dataclass(frozen=True, slots=True)
class CapturedFrame:
    seq: int
    timestamp: float
    jpeg_bytes: bytes
    b64: str
    width: int
    height: int
    screen_w: int
    screen_h: int
    capture_ms: float
    encode_ms: float
    reused: bool = False

    @property
    def size_kb(self) -> float:
        return len(self.jpeg_bytes) / 1024.0


class ScreenBuffer:
    """On-demand + speculative desktop capture buffer (0% idle CPU)."""

    def __init__(
        self,
        get_profile: Callable[[], SpeedProfile],
        monitor_index: int = 1,
    ) -> None:
        self._get_profile = get_profile
        self._monitor_index = monitor_index
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._wake_evt = threading.Event()
        self._fresh_done_evt = threading.Event()
        self._thread: threading.Thread | None = None

        self._latest: CapturedFrame | None = None
        self._last_crc: int | None = None
        self._last_profile_key: tuple[int, int, int] | None = None
        self._seq = 0
        self._active_consumers = 0
        self._screen_w = 1440
        self._screen_h = 900
        self._force_next = False
        self._speculative_next = False

    @property
    def screen_size(self) -> tuple[int, int]:
        return self._screen_w, self._screen_h

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="skydive-capture", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        self._wake_evt.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def set_active(self, active: bool) -> None:
        """Enable gentle preview capture only while Studio Cockpit preview is open."""
        with self._lock:
            self._active_consumers = max(0, self._active_consumers + (1 if active else -1))
        if active:
            self._wake_evt.set()

    def trigger_speculative_capture(self) -> None:
        """Non-blocking background capture (e.g. when voice VAD detects speech onset)."""
        self._speculative_next = True
        self._wake_evt.set()

    def latest(self) -> CapturedFrame | None:
        with self._lock:
            return self._latest

    def get_or_capture_now(self, max_age_s: float = 0.85) -> CapturedFrame:
        """Return hot cached frame in <0.1ms if fresh enough, else capture immediately."""
        frame = self.latest()
        if frame is not None and (time.monotonic() - frame.timestamp) <= max_age_s:
            return frame
        return self.capture_fresh(timeout_s=2.0)

    def capture_fresh(self, timeout_s: float = 2.0) -> CapturedFrame:
        """Force an immediate capture on the worker thread and wait for it."""
        self._fresh_done_evt.clear()
        self._force_next = True
        self._wake_evt.set()
        self._fresh_done_evt.wait(timeout=timeout_s)
        frame = self.latest()
        if frame is not None:
            return frame
        return self._grab_once_standalone()

    def _grab_once_standalone(self) -> CapturedFrame:
        with mss.MSS() as sct:
            return self._grab_with_sct(sct, self._get_profile(), force_encode=True)

    def _run_loop(self) -> None:
        with mss.MSS() as sct:
            # Grab one initial warm frame at boot so screen dimensions are known immediately
            try:
                frame = self._grab_with_sct(sct, self._get_profile(), force_encode=True)
                with self._lock:
                    self._latest = frame
            except Exception:
                pass
            self._fresh_done_evt.set()

            while not self._stop_evt.is_set():
                with self._lock:
                    active = self._active_consumers > 0

                if not active and not self._force_next and not self._speculative_next:
                    # 0.0% idle CPU: sleep until explicitly woken by a prompt, voice onset, or preview client
                    self._wake_evt.wait(timeout=10.0)
                    self._wake_evt.clear()
                    if self._stop_evt.is_set():
                        break
                    with self._lock:
                        active = self._active_consumers > 0
                    if not active and not self._force_next and not self._speculative_next:
                        continue

                profile = self._get_profile()
                force = self._force_next
                speculative = self._speculative_next
                self._force_next = False
                self._speculative_next = False

                try:
                    frame = self._grab_with_sct(sct, profile, force_encode=force)
                    with self._lock:
                        self._latest = frame
                except Exception:
                    pass

                if force or speculative:
                    self._fresh_done_evt.set()

                if active:
                    fps = min(2.0, profile.preview_fps)
                    self._wake_evt.wait(timeout=1.0 / max(fps, 0.5))
                    self._wake_evt.clear()

    def _grab_with_sct(
        self, sct: mss.MSS, profile: SpeedProfile, force_encode: bool = False
    ) -> CapturedFrame:
        monitors = sct.monitors
        idx = self._monitor_index if 1 <= self._monitor_index < len(monitors) else 1
        mon = monitors[idx]

        t0 = time.perf_counter()
        raw = sct.grab(mon)
        t1 = time.perf_counter()
        capture_ms = (t1 - t0) * 1000.0

        self._screen_w, self._screen_h = raw.size
        profile_key = (profile.max_width, profile.max_height, profile.jpeg_quality)

        crc = zlib.crc32(raw.bgra[::2048])

        prev = self._latest
        if (
            not force_encode
            and prev is not None
            and crc == self._last_crc
            and profile_key == self._last_profile_key
        ):
            return CapturedFrame(
                seq=prev.seq,
                timestamp=time.monotonic(),
                jpeg_bytes=prev.jpeg_bytes,
                b64=prev.b64,
                width=prev.width,
                height=prev.height,
                screen_w=prev.screen_w,
                screen_h=prev.screen_h,
                capture_ms=round(capture_ms, 1),
                encode_ms=0.0,
                reused=True,
            )

        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        if img.width > profile.max_width or img.height > profile.max_height:
            scale = min(profile.max_width / img.width, profile.max_height / img.height)
            nw = max(1, int(img.width * scale))
            nh = max(1, int(img.height * scale))
            img = img.resize((nw, nh), Image.Resampling.BILINEAR)

        out = io.BytesIO()
        img.save(out, format="JPEG", quality=profile.jpeg_quality, subsampling=2, optimize=False)
        jpeg_bytes = out.getvalue()
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        t2 = time.perf_counter()
        encode_ms = (t2 - t1) * 1000.0

        self._seq += 1
        self._last_crc = crc
        self._last_profile_key = profile_key

        return CapturedFrame(
            seq=self._seq,
            timestamp=time.monotonic(),
            jpeg_bytes=jpeg_bytes,
            b64=b64,
            width=img.width,
            height=img.height,
            screen_w=self._screen_w,
            screen_h=self._screen_h,
            capture_ms=round(capture_ms, 1),
            encode_ms=round(encode_ms, 1),
            reused=False,
        )
