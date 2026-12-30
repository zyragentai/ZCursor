"""Always-On Hands-Free Live Voice Engine powered by local VAD + Groq Whisper Turbo.

Hardened for Windows audio reliability:
1. Re-scans PortAudio devices on demand (supports hot-plugging USB/webcam/Voicemod mics
   without restarting Skydive).
2. Strictly prefers active Windows WASAPI / MME / DirectSound endpoints and rejects
   broken/unplugged WDM-KS pins that emit garbage memory bytes.
3. Removes DC offset before RMS computation, supports native stereo-to-mono downmix,
   and uses adaptive noise-floor tracking with 300ms pre-roll + 600ms end-of-speech pause.
4. Sends compact 16kHz mono WAV over persistent HTTP/2 to Groq `whisper-large-v3-turbo`
   while speculatively pre-capturing the desktop frame the instant you start talking.
"""

from __future__ import annotations

import asyncio
import collections
import io
import math
import ssl
import time
import wave
from typing import Any, Awaitable, Callable

import httpx
import numpy as np

from .config import RuntimeConfig

GROQ_TRANSCRIBE_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
_WHISPER_PROMPT = (
    "ZCursor desktop voice commands: open Chrome, open another tab, search for a good "
    "gaming laptop under 80k, Notepad, YouTube, GitHub, VS Code, scroll down, type, click, stop."
)
_WHISPER_FALLBACK_MODEL = "whisper-large-v3-turbo"

_HALLUCINATIONS = frozenset(
    {
        "thank you",
        "thank you.",
        "thanks.",
        "thanks for watching",
        "thanks for watching.",
        "thank you for watching",
        "thank you for watching.",
        "you",
        "you.",
        "bye",
        "bye.",
        "...",
        ".",
        "uh",
        "um",
        "hmm",
        "subtitles by the amara.org community",
    }
)

# Host API priority: reliable Windows Audio Session / MME / DirectSound first.
# Raw WDM-KS is intentionally excluded because unplugged Realtek WDM-KS pins return garbage memory.
_GOOD_HOSTAPI_ORDER = ("Windows WASAPI", "MME", "Windows DirectSound", "Core Audio", "ALSA", "PulseAudio")


def refresh_audio_devices() -> None:
    """Re-initialize PortAudio device table so newly plugged-in mics appear immediately."""
    try:
        import sounddevice as sd

        sd._terminate()
        sd._initialize()
    except Exception:
        pass


def list_active_microphones(rescan: bool = False) -> list[dict[str, Any]]:
    """Return usable active microphones (WASAPI/MME/DirectSound), excluding WDM-KS garbage pins."""
    if rescan:
        refresh_audio_devices()
    import sounddevice as sd

    hostapis = sd.query_hostapis()
    devices = sd.query_devices()

    ranked: list[tuple[int, int, dict[str, Any]]] = []
    for idx, dev in enumerate(devices):
        if dev.get("max_input_channels", 0) <= 0:
            continue
        ha_name = str(hostapis[dev["hostapi"]]["name"])
        if "WDM-KS" in ha_name:
            continue
        name = str(dev.get("name") or f"Device {idx}")
        if "stereo mix" in name.lower():
            continue
        try:
            prio = _GOOD_HOSTAPI_ORDER.index(ha_name)
        except ValueError:
            prio = 50
        is_ingenic = "ingenic" in name.lower()
        is_default = hostapis[dev["hostapi"]].get("default_input_device") == idx
        ranked.append((0 if is_ingenic else (1 if is_default else 2), prio, {
            "index": idx,
            "name": name,
            "hostapi": ha_name,
            "channels": int(dev.get("max_input_channels") or 1),
            "samplerate": int(dev.get("default_samplerate") or 44100),
            "is_default": is_default,
        }))

    ranked.sort(key=lambda t: (t[0], t[1]))
    return [item for _, _, item in ranked]


def pick_microphone_device(rescan: bool = False) -> tuple[int | None, str, int, int]:
    """Select the best active Windows microphone. Returns (index, name, samplerate, channels)."""
    mics = list_active_microphones(rescan=rescan)
    if not mics:
        return None, "", 16000, 1

    import sounddevice as sd

    chosen = mics[0]
    idx = chosen["index"]
    native_sr = chosen["samplerate"]
    max_ch = max(1, min(2, chosen["channels"]))

    for ch in (1, max_ch):
        for sr in (16000, native_sr, 48000, 44100):
            try:
                sd.check_input_settings(device=idx, channels=ch, samplerate=sr, dtype="int16")
                return idx, chosen["name"], sr, ch
            except Exception:
                continue

    return idx, chosen["name"], native_sr, 1


def pcm16_to_wav_bytes(samples: np.ndarray, src_sr: int, dst_sr: int = 16000) -> bytes:
    """Convert mono int16 PCM array (resampling if needed) to compact in-memory WAV."""
    if src_sr != dst_sr and len(samples) > 1:
        n_out = max(1, int(round(len(samples) * (dst_sr / float(src_sr)))))
        x_old = np.linspace(0.0, 1.0, len(samples), dtype=np.float32)
        x_new = np.linspace(0.0, 1.0, n_out, dtype=np.float32)
        samples = np.interp(x_new, x_old, samples.astype(np.float32)).astype(np.int16)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(dst_sr)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


class GroqWhisperClient:
    """Persistent HTTP/2 Groq Whisper Turbo transcription client."""

    def __init__(self, config: RuntimeConfig) -> None:
        self._config = config
        self._client: httpx.AsyncClient | None = None
        self._ssl_ctx: ssl.SSLContext | None = None

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            def _build() -> httpx.AsyncClient:
                if self._ssl_ctx is None:
                    self._ssl_ctx = ssl.create_default_context()
                return httpx.AsyncClient(
                    http2=True,
                    verify=self._ssl_ctx,
                    limits=httpx.Limits(max_connections=4, max_keepalive_connections=2, keepalive_expiry=120.0),
                    timeout=httpx.Timeout(connect=5.0, read=15.0, write=10.0, pool=5.0),
                )

            self._client = await asyncio.to_thread(_build)
        return self._client

    async def warmup(self) -> float:
        if not self._config.has_groq_key:
            return 0.0
        t0 = time.perf_counter()
        try:
            client = await self._ensure_client()
            await client.get(
                "https://api.groq.com/openai/v1/models",
                headers={"Authorization": f"Bearer {self._config.groq_api_key}"},
                timeout=3.0,
            )
        except Exception:
            pass
        return round((time.perf_counter() - t0) * 1000.0, 1)

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def transcribe_audio(
        self, audio_bytes: bytes, *, filename: str = "speech.wav", mime: str = "audio/wav"
    ) -> tuple[str, float, str | None]:
        """Transcribe WAV/WebM audio bytes via Groq whisper-large-v3 (turbo fallback on 429/5xx)."""
        if not self._config.has_groq_key:
            return "", 0.0, "Missing GROQ_API_KEY"
        client = await self._ensure_client()
        primary = self._config.groq_whisper_model or "whisper-large-v3"
        models = [primary]
        if primary != _WHISPER_FALLBACK_MODEL:
            models.append(_WHISPER_FALLBACK_MODEL)

        t0 = time.perf_counter()
        last_err: str | None = None
        for idx, model_name in enumerate(models):
            try:
                resp = await client.post(
                    GROQ_TRANSCRIBE_URL,
                    headers={"Authorization": f"Bearer {self._config.groq_api_key}"},
                    files={"file": (filename, audio_bytes, mime)},
                    data={
                        "model": model_name,
                        "response_format": "verbose_json",
                        "temperature": "0",
                        "prompt": _WHISPER_PROMPT,
                    },
                )
                ms = round((time.perf_counter() - t0) * 1000.0, 1)
                if resp.status_code != 200:
                    last_err = f"Groq HTTP {resp.status_code}: {resp.text[:200]}"
                    if idx + 1 < len(models) and (resp.status_code == 429 or resp.status_code >= 500):
                        continue
                    return "", ms, last_err
                data = resp.json()
                segments = data.get("segments")
                if isinstance(segments, list) and segments:
                    all_noise = all(
                        float(s.get("no_speech_prob", 0.0)) > 0.80
                        and float(s.get("avg_logprob", 0.0)) < -1.15
                        for s in segments
                        if isinstance(s, dict)
                    )
                    if all_noise:
                        return "", ms, None
                text = str(data.get("text") or "").strip()
                return text, ms, None
            except Exception as exc:
                ms = round((time.perf_counter() - t0) * 1000.0, 1)
                last_err = f"Groq network error: {exc}"
                if idx + 1 < len(models):
                    continue
                return "", ms, last_err
        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return "", ms, last_err or "Groq transcription failed"

    async def transcribe_wav(self, wav_bytes: bytes) -> tuple[str, float, str | None]:
        return await self.transcribe_audio(wav_bytes, filename="speech.wav", mime="audio/wav")


class LiveVoiceEngine:
    """Always-on hands-free microphone listener with adaptive VAD + Groq Whisper."""

    def __init__(
        self,
        config: RuntimeConfig,
        whisper: GroqWhisperClient,
        on_speech_start: Callable[[], Awaitable[None]],
        on_transcript: Callable[[str, float], Awaitable[None]],
        on_voice_state: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        self._config = config
        self._whisper = whisper
        self._on_speech_start = on_speech_start
        self._on_transcript = on_transcript
        self._on_voice_state = on_voice_state

        self._enabled = False
        self._stream = None
        self._worker_task: asyncio.Task[None] | None = None
        self._audio_q: asyncio.Queue[np.ndarray] | None = None
        self._device_name = ""
        self._last_error = ""
        self._sample_rate = 16000

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def device_name(self) -> str:
        return self._device_name

    @property
    def last_error(self) -> str:
        return self._last_error

    async def start(self, rescan: bool = True) -> tuple[bool, str]:
        if self._enabled:
            return True, f"Live voice active ({self._device_name})"
        if not self._config.has_groq_key:
            self._last_error = "Missing GROQ_API_KEY in .env"
            return False, self._last_error

        try:
            import sounddevice as sd
        except Exception as exc:
            self._last_error = f"sounddevice unavailable: {exc}"
            return False, self._last_error

        dev_idx, dev_name, sr, ch = await asyncio.to_thread(pick_microphone_device, rescan)
        if dev_idx is None:
            self._device_name = ""
            self._last_error = "No active Windows mic found — plug in/enable your microphone & click Live"
            await self._on_voice_state({"live": False, "state": "off", "error": self._last_error, "level": 0.0})
            return False, self._last_error

        self._device_name = dev_name
        self._last_error = ""
        self._sample_rate = sr
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[np.ndarray] = asyncio.Queue(maxsize=120)
        self._audio_q = q

        block_samples = max(256, int(sr * 0.03))  # 30ms frames

        def audio_cb(indata, frames, time_info, status) -> None:
            if ch > 1:
                mono = np.mean(indata.astype(np.float32), axis=1).astype(np.int16)
            else:
                mono = indata[:, 0].copy()
            try:
                loop.call_soon_threadsafe(q.put_nowait, mono)
            except Exception:
                pass

        try:
            self._stream = sd.InputStream(
                device=dev_idx,
                channels=ch,
                samplerate=sr,
                dtype="int16",
                blocksize=block_samples,
                callback=audio_cb,
            )
            self._stream.start()
        except Exception as exc:
            self._stream = None
            self._last_error = f"Could not open mic ({dev_name}): {exc}"
            await self._on_voice_state({"live": False, "state": "off", "error": self._last_error, "level": 0.0})
            return False, self._last_error

        self._enabled = True
        self._worker_task = asyncio.create_task(self._vad_loop(q, sr), name="skydive-live-voice")
        await self._on_voice_state({"live": True, "state": "listening", "device": dev_name, "level": 0.0})
        return True, f"Live voice active ({dev_name})"

    async def stop(self) -> None:
        self._enabled = False
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(self._worker_task), timeout=0.6)
            except Exception:
                pass
        self._worker_task = None
        self._audio_q = None
        await self._on_voice_state({"live": False, "state": "off", "device": self._device_name, "level": 0.0})

    async def _vad_loop(self, q: asyncio.Queue[np.ndarray], sr: int) -> None:
        frame_ms = 30.0
        pre_roll: collections.deque[np.ndarray] = collections.deque(maxlen=10)
        speech_buf: list[np.ndarray] = []

        # Calibrate ambient noise floor on first 10 frames (~300ms)
        noise_floor = 220.0
        calibrated = 0
        min_abs_threshold = 300.0
        in_speech = False
        speech_frames = 0
        silence_frames = 0
        onset_frames_needed = 3      # ~90ms speech onset
        end_silence_frames = 20      # ~600ms pause ends utterance
        max_speech_frames = int(14000 / frame_ms)
        last_level_emit = 0.0

        try:
            while self._enabled:
                chunk = await q.get()
                f = chunk.astype(np.float32)
                # Remove any DC bias before RMS calculation
                ac = f - float(np.mean(f))
                rms = float(math.sqrt(float(np.mean(ac * ac)) + 1e-6))

                if calibrated < 10:
                    calibrated += 1
                    noise_floor = (noise_floor * (calibrated - 1) + rms) / calibrated
                    pre_roll.append(chunk)
                    continue

                threshold = max(min_abs_threshold, noise_floor * 2.4)
                is_voice = rms > threshold

                now = time.monotonic()
                if now - last_level_emit >= 0.14:
                    last_level_emit = now
                    norm_lvl = min(1.0, rms / max(threshold * 2.5, 1600.0))
                    await self._on_voice_state(
                        {
                            "live": True,
                            "state": "speaking" if in_speech else "listening",
                            "level": round(norm_lvl, 2),
                            "device": self._device_name,
                        }
                    )

                if not in_speech:
                    pre_roll.append(chunk)
                    if is_voice:
                        speech_frames += 1
                        if speech_frames >= onset_frames_needed:
                            in_speech = True
                            silence_frames = 0
                            speech_buf = list(pre_roll)
                            pre_roll.clear()
                            await self._on_voice_state(
                                {"live": True, "state": "speaking", "level": 0.75, "device": self._device_name}
                            )
                            try:
                                await self._on_speech_start()
                            except Exception:
                                pass
                    else:
                        speech_frames = 0
                        noise_floor = noise_floor * 0.95 + rms * 0.05
                else:
                    speech_buf.append(chunk)
                    if is_voice:
                        silence_frames = 0
                    else:
                        silence_frames += 1

                    if silence_frames >= end_silence_frames or len(speech_buf) >= max_speech_frames:
                        pcm = np.concatenate(speech_buf)
                        speech_buf = []
                        in_speech = False
                        speech_frames = 0
                        silence_frames = 0

                        dur_s = len(pcm) / float(sr)
                        if dur_s < 0.30:
                            await self._on_voice_state(
                                {"live": True, "state": "listening", "level": 0.0, "device": self._device_name}
                            )
                            continue

                        await self._on_voice_state(
                            {"live": True, "state": "transcribing", "level": 0.0, "device": self._device_name}
                        )
                        wav_bytes = await asyncio.to_thread(pcm16_to_wav_bytes, pcm, sr, 16000)
                        text, stt_ms, err = await self._whisper.transcribe_wav(wav_bytes)

                        if err:
                            await self._on_voice_state(
                                {"live": True, "state": "listening", "error": err, "device": self._device_name}
                            )
                            continue

                        cleaned = text.strip()
                        if cleaned and len(cleaned) >= 2 and cleaned.lower() not in _HALLUCINATIONS:
                            await self._on_transcript(cleaned, stt_ms)

                        await self._on_voice_state(
                            {"live": True, "state": "listening", "level": 0.0, "device": self._device_name}
                        )
        except asyncio.CancelledError:
            raise
