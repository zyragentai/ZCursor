"""Single-process aiohttp HTTP + WebSocket server for Skydive-Flash.

Zero heavy middleware: serves the static zero-dependency HUD, REST config/health,
and bidirectional WebSocket streaming (live screen feed + token streaming +
action/annotation events + kill switch) all on one port.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
import webbrowser
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from .agent import SkydiveAgent
from .agy_client import AgyACPClient, resolve_agy_model_id
from .capture import ScreenBuffer
from .config import (
    BUNDLE_DIR,
    ROOT_DIR,
    THINKING_LEVELS,
    RuntimeConfig,
    save_api_key_to_dotenv,
    save_env_key,
)
from .gemini_client import GeminiStreamClient
from .native_win import KillSwitchMonitor, NativeInputController
from .overlay import NativeDesktopOverlay
from .voice_live import (
    _HALLUCINATIONS,
    GroqWhisperClient,
    LiveVoiceEngine,
    list_active_microphones,
)

STATIC_DIR = BUNDLE_DIR / "static"


class SkydiveServer:
    def __init__(self, config: RuntimeConfig, dry_run_input: bool = False) -> None:
        self.config = config
        self.started_at = time.perf_counter()
        self.warmup_ms: float | None = None

        self.screen = ScreenBuffer(
            get_profile=lambda: self.config.speed_profile,
            monitor_index=self.config.monitor_index,
        )
        self.gemini = GeminiStreamClient(self.config)
        self.agy = AgyACPClient(self.config)
        self.whisper = GroqWhisperClient(self.config)
        self.controller = NativeInputController(dry_run=dry_run_input)
        self.overlay = NativeDesktopOverlay()
        self.clients: set[web.WebSocketResponse] = set()
        self.preview_clients: set[web.WebSocketResponse] = set()
        self.agent = SkydiveAgent(
            config=self.config,
            screen=self.screen,
            gemini=self.gemini,
            agy=self.agy,
            controller=self.controller,
            overlay=self.overlay,
            emit=self.broadcast,
        )
        self.voice = LiveVoiceEngine(
            config=self.config,
            whisper=self.whisper,
            on_speech_start=self._on_voice_speech_start,
            on_transcript=self._on_voice_transcript,
            on_voice_state=self._on_voice_state,
        )
        self._loop: asyncio.AbstractEventLoop | None = None
        self._preview_task: asyncio.Task[None] | None = None
        self._killswitch = KillSwitchMonitor(on_kill=self._on_global_kill)

    def _on_global_kill(self) -> None:
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self._handle_global_kill(), self._loop
            )

    async def _handle_global_kill(self) -> None:
        await self.agent.stop(reason="Halted via global Double-Esc kill switch")
        await self.agent.clear_annotations()

    async def _on_voice_speech_start(self) -> None:
        # Speculatively grab a fresh screenshot while the user is still speaking (0ms wait!)
        self.screen.trigger_speculative_capture()

    async def _on_voice_transcript(self, text: str, stt_ms: float) -> None:
        await self.broadcast({"type": "voice_transcript", "text": text, "stt_ms": stt_ms})
        await self.agent.submit_prompt(text=text)

    async def _on_voice_state(self, vstate: dict[str, Any]) -> None:
        await self.broadcast({"type": "voice_state", **vstate})

    async def broadcast(self, payload: dict[str, Any], *, preview_only: bool = False) -> None:
        targets = self.preview_clients if preview_only else self.clients
        if not targets:
            return
        raw = json.dumps(payload, separators=(",", ":"))
        dead: list[web.WebSocketResponse] = []
        for ws in list(targets):
            try:
                await ws.send_str(raw)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)
            self.preview_clients.discard(ws)

    async def _preview_loop(self) -> None:
        """Push fresh desktop preview frames ONLY to Cockpit clients that subscribe."""
        last_sent_seq = -1
        while True:
            try:
                fps = self.config.speed_profile.preview_fps
                await asyncio.sleep(1.0 / max(fps, 1.0))
                if not self.preview_clients:
                    continue
                frame = self.screen.latest()
                if frame is None or frame.seq == last_sent_seq:
                    continue
                last_sent_seq = frame.seq
                await self.broadcast(
                    {
                        "type": "frame",
                        "seq": frame.seq,
                        "b64": frame.b64,
                        "w": frame.width,
                        "h": frame.height,
                        "screen_w": frame.screen_w,
                        "screen_h": frame.screen_h,
                        "capture_ms": frame.capture_ms,
                        "encode_ms": frame.encode_ms,
                        "kb": round(frame.size_kb, 1),
                    },
                    preview_only=True,
                )
            except asyncio.CancelledError:
                return
            except Exception:
                await asyncio.sleep(0.25)

    async def on_startup(self, app: web.Application) -> None:
        self._loop = asyncio.get_running_loop()
        self.screen.start()
        self._killswitch.start()
        if self.config.native_overlay:
            sw, sh = self.controller.get_screen_size()
            self.overlay.enable(sw, sh)
        self._preview_task = asyncio.create_task(self._preview_loop(), name="skydive-preview")

        # Non-blocking backend warmup (persistent `agy acp` session + Groq Whisper HTTP/2)
        async def _warm() -> None:
            if self.config.has_groq_key:
                asyncio.create_task(self.whisper.warmup(), name="skydive-groq-warmup")
            if self.config.provider == "agy" and not self.config.demo_mode and self.config.agy_available:
                self.warmup_ms = await self.agy.warmup()
            else:
                self.warmup_ms = await self.gemini.warmup()
            await self.broadcast(
                {
                    "type": "warmup",
                    "provider": self.config.provider,
                    "warmup_ms": self.warmup_ms,
                    "ready": self.agy.is_ready if self.config.provider == "agy" else True,
                }
            )

        asyncio.create_task(_warm(), name="skydive-backend-warmup")

    async def on_cleanup(self, app: web.Application) -> None:
        if self._preview_task:
            self._preview_task.cancel()
        await self.voice.stop()
        await self.agent.stop(silent=True)
        self._killswitch.stop()
        self.overlay.disable()
        self.screen.stop()
        await self.whisper.close()
        await self.agy.close()
        await self.gemini.close()

    # ---- HTTP handlers ----

    async def handle_index(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC_DIR / "index.html")

    async def handle_pill(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC_DIR / "pill.html")

    async def handle_health(self, request: web.Request) -> web.Response:
        frame = self.screen.latest()
        return web.json_response(
            {
                "ok": True,
                "status": self.agent.status,
                "provider": self.config.provider,
                "agy_available": self.config.agy_available,
                "agy_ready": self.agy.is_ready,
                "live_voice": self.voice.enabled,
                "mic_device": self.voice.device_name,
                "voice_error": self.voice.last_error,
                "model": self.config.model,
                "agy_model_id": resolve_agy_model_id(self.config.model, self.config.thinking_level),
                "thinking_level": self.config.thinking_level,
                "speed": self.config.speed,
                "mode": self.config.mode,
                "demo_mode": self.config.effective_demo,
                "has_api_key": self.config.has_api_key,
                "warmup_ms": self.warmup_ms,
                "uptime_s": round(time.perf_counter() - self.started_at, 2),
                "frame": {
                    "seq": frame.seq,
                    "screen_w": frame.screen_w,
                    "screen_h": frame.screen_h,
                    "capture_ms": frame.capture_ms,
                    "encode_ms": frame.encode_ms,
                    "kb": round(frame.size_kb, 1),
                }
                if frame
                else None,
            }
        )

    async def handle_get_config(self, request: web.Request) -> web.Response:
        return web.json_response(self.config.to_public_dict())

    async def handle_update_config(self, request: web.Request) -> web.Response:
        data = await request.json()
        await self._apply_config_patch(data)
        return web.json_response(self.config.to_public_dict())

    async def handle_mics(self, request: web.Request) -> web.Response:
        rescan = request.query.get("rescan", "1") != "0"
        mics = await asyncio.to_thread(list_active_microphones, rescan)
        return web.json_response(
            {
                "live": self.voice.enabled,
                "active_device": self.voice.device_name,
                "last_error": self.voice.last_error,
                "microphones": mics,
            }
        )

    async def handle_transcribe(self, request: web.Request) -> web.Response:
        """Accept raw audio/webm or audio/wav bytes from browser/WebView2 and transcribe via Groq Whisper."""
        data = await request.read()
        if not data:
            return web.json_response({"ok": False, "error": "Empty audio payload"}, status=400)
        ctype = (request.content_type or "audio/webm").split(";")[0].strip()
        ext = "wav" if "wav" in ctype else "webm"
        text, stt_ms, err = await self.whisper.transcribe_audio(data, filename=f"clip.{ext}", mime=ctype)
        if err:
            return web.json_response({"ok": False, "error": err, "stt_ms": stt_ms}, status=502)
        cleaned = (text or "").strip()
        if not cleaned or len(cleaned) < 2 or cleaned.lower() in _HALLUCINATIONS:
            return web.json_response({"ok": True, "text": "", "ignored": True, "stt_ms": stt_ms})
        auto_run = request.query.get("run", "1") != "0"
        if auto_run:
            await self._on_voice_transcript(cleaned, stt_ms)
        return web.json_response({"ok": True, "text": cleaned, "stt_ms": stt_ms})

    async def handle_benchmark(self, request: web.Request) -> web.Response:
        """Run a quick live 3-frame capture + encode microbenchmark."""
        samples = []
        for _ in range(3):
            t0 = time.perf_counter()
            frame = await asyncio.to_thread(self.screen.capture_fresh)
            wall = round((time.perf_counter() - t0) * 1000.0, 1)
            samples.append(
                {
                    "capture_ms": frame.capture_ms,
                    "encode_ms": frame.encode_ms,
                    "wall_ms": wall,
                    "kb": round(frame.size_kb, 1),
                    "resolution": f"{frame.width}x{frame.height}",
                }
            )
        return web.json_response(
            {
                "model": self.config.model,
                "thinking_level": self.config.thinking_level,
                "speed": self.config.speed,
                "tls_warmup_ms": self.warmup_ms,
                "samples": samples,
            }
        )

    async def _apply_config_patch(self, data: dict[str, Any]) -> None:
        model_changed = False
        if "provider" in data and data["provider"] in ("agy", "gemini_api"):
            self.config.provider = data["provider"]
            if self.config.provider == "agy" and self.config.agy_available and not self.agy.is_ready:
                asyncio.create_task(self.agy.warmup())
            elif self.config.provider == "gemini_api":
                asyncio.create_task(self.gemini.warmup())
        if "model" in data and str(data["model"]).strip():
            self.config.model = str(data["model"]).strip()
            model_changed = True
        if "thinking_level" in data:
            lvl = str(data["thinking_level"]).strip().upper()
            if lvl in THINKING_LEVELS:
                self.config.thinking_level = lvl  # type: ignore[assignment]
                model_changed = True
        if model_changed and self.config.provider == "agy" and self.agy.is_ready:
            asyncio.create_task(self.agy.sync_model())
        if "speed" in data and data["speed"] in ("fastest", "balanced"):
            self.config.speed = data["speed"]
        if "mode" in data and data["mode"] in ("guide", "act"):
            self.config.mode = data["mode"]
        if "confirm_sensitive" in data:
            self.config.confirm_sensitive = bool(data["confirm_sensitive"])
        if "own_input" in data:
            self.config.own_input = bool(data["own_input"])
        if "always_on_top" in data:
            self.config.always_on_top = bool(data["always_on_top"])
        if "tts_enabled" in data:
            self.config.tts_enabled = bool(data["tts_enabled"])
        if "auto_escalate_deep" in data:
            self.config.auto_escalate_deep = bool(data["auto_escalate_deep"])
        if "live_voice" in data:
            want_live = bool(data["live_voice"])
            if want_live:
                ok, info = await self.voice.start()
                self.config.live_voice = ok
                if not ok:
                    await self.broadcast({"type": "error", "text": info})
                else:
                    await self.broadcast({"type": "system_note", "text": info})
            else:
                await self.voice.stop()
                self.config.live_voice = False
        if "groq_api_key" in data and isinstance(data["groq_api_key"], str):
            gkey = data["groq_api_key"].strip()
            if gkey:
                self.config.groq_api_key = gkey
                try:
                    save_env_key("GROQ_API_KEY", gkey)
                except OSError:
                    pass
                asyncio.create_task(self.whisper.warmup())
        if "demo_mode" in data:
            self.config.demo_mode = bool(data["demo_mode"])
        if "native_overlay" in data:
            want = bool(data["native_overlay"])
            self.config.native_overlay = want
            sw, sh = self.controller.get_screen_size()
            if want:
                self.overlay.enable(sw, sh)
                if self.agent.annotations:
                    self.overlay.set_annotations(self.agent.annotations, sw, sh)
            else:
                self.overlay.disable()
        if "api_key" in data and isinstance(data["api_key"], str):
            key = data["api_key"].strip()
            if key:
                self.config.api_key = key
                if data.get("persist_api_key", True):
                    try:
                        save_api_key_to_dotenv(key)
                    except OSError:
                        pass
                if "demo_mode" not in data:
                    self.config.demo_mode = False
                asyncio.create_task(self.gemini.warmup())

        await self.broadcast({"type": "config", "config": self.config.to_public_dict()})

    # ---- WebSocket handler ----

    async def handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20.0, max_msg_size=16 * 1024 * 1024)
        await ws.prepare(request)
        want_preview = request.query.get("preview", "1") != "0"
        self.clients.add(ws)
        if want_preview:
            self.preview_clients.add(ws)
            self.screen.set_active(True)

        # Send instant initial state snapshot (+ latest frame only if preview client)
        frame = self.screen.latest()
        try:
            await ws.send_json(
                {
                    "type": "init",
                    "config": self.config.to_public_dict(),
                    "status": self.agent.status,
                    "annotations": self.agent.annotations,
                    "metrics": self.agent.metrics,
                    "warmup_ms": self.warmup_ms,
                }
            )
            if want_preview and frame is not None:
                await ws.send_json(
                    {
                        "type": "frame",
                        "seq": frame.seq,
                        "b64": frame.b64,
                        "w": frame.width,
                        "h": frame.height,
                        "screen_w": frame.screen_w,
                        "screen_h": frame.screen_h,
                        "capture_ms": frame.capture_ms,
                        "encode_ms": frame.encode_ms,
                        "kb": round(frame.size_kb, 1),
                    }
                )
        except Exception:
            self.clients.discard(ws)
            self.preview_clients.discard(ws)
            if want_preview:
                self.screen.set_active(False)
            return ws

        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue

                mtype = data.get("type")
                if mtype == "prompt":
                    await self.agent.submit_prompt(
                        text=str(data.get("text") or ""),
                        audio_b64=data.get("audio_b64"),
                        audio_mime=str(data.get("audio_mime") or "audio/webm"),
                    )
                elif mtype == "stop":
                    await self.agent.stop(reason="Stopped by user")
                elif mtype == "reset":
                    await self.agent.reset_session()
                elif mtype == "clear_annotations":
                    await self.agent.clear_annotations()
                elif mtype == "confirm_response":
                    self.agent.resolve_confirmation(bool(data.get("approved")))
                elif mtype == "voice_speech_start":
                    self.screen.trigger_speculative_capture()
                elif mtype == "config_patch":
                    await self._apply_config_patch(data.get("patch") or {})
        finally:
            self.clients.discard(ws)
            self.preview_clients.discard(ws)
            if want_preview:
                self.screen.set_active(False)

        return ws

    def create_app(self) -> web.Application:
        app = web.Application()
        app.on_startup.append(self.on_startup)
        app.on_cleanup.append(self.on_cleanup)
        app.router.add_get("/", self.handle_index)
        app.router.add_get("/pill", self.handle_pill)
        app.router.add_get("/ws", self.handle_ws)
        app.router.add_get("/api/health", self.handle_health)
        app.router.add_get("/api/mics", self.handle_mics)
        app.router.add_post("/api/transcribe", self.handle_transcribe)
        app.router.add_get("/api/config", self.handle_get_config)
        app.router.add_post("/api/config", self.handle_update_config)
        app.router.add_get("/api/benchmark", self.handle_benchmark)
        app.router.add_static("/static", STATIC_DIR, show_index=False)
        return app


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Skydive-Flash: Ultra-fast ChatGPT Skydive clone on Gemini 4 Hydrogen")
    p.add_argument("--host", default=None)
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--provider", choices=["agy", "gemini_api"], default=None, help="Default: agy (when installed)")
    p.add_argument("--model", default=None, help="Default: gemini-helium")
    p.add_argument("--thinking", choices=THINKING_LEVELS, default=None, help="Default: LOW")
    p.add_argument("--speed", choices=["fastest", "balanced"], default=None)
    p.add_argument("--mode", choices=["guide", "act"], default=None)
    p.add_argument("--web", action="store_true", help="Run browser/server-only mode instead of native desktop GUI")
    p.add_argument("--cockpit", action="store_true", help="Start native desktop GUI directly in full Cockpit view")
    p.add_argument("--native-overlay", action="store_true", help="Enable click-through Windows screen overlay")
    p.add_argument("--demo", action="store_true", help="Run in local demo simulation mode")
    p.add_argument("--dry-run", action="store_true", help="Never dispatch real OS mouse/keyboard input")
    p.add_argument("--open", dest="open_browser", action="store_true", help="Open HUD in default browser (--web mode)")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    cfg = RuntimeConfig.from_env()
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port
    if args.provider:
        cfg.provider = args.provider
    if args.model:
        cfg.model = args.model
    if args.thinking:
        cfg.thinking_level = args.thinking
    if args.speed:
        cfg.speed = args.speed
    if args.mode:
        cfg.mode = args.mode
    if args.native_overlay:
        cfg.native_overlay = True
    if args.demo:
        cfg.demo_mode = True

    # Launch native always-on-top Desktop GUI by default unless --web is passed
    if not args.web:
        try:
            from .gui import launch_desktop_gui

            launch_desktop_gui(
                cfg,
                start_view="cockpit" if args.cockpit else "pill",
                dry_run_input=args.dry_run,
            )
            return
        except ImportError:
            print("pywebview not available — falling back to browser server mode.", flush=True)

    server = SkydiveServer(cfg, dry_run_input=args.dry_run)
    app = server.create_app()
    url = f"http://{cfg.host}:{cfg.port}"

    backend_desc = (
        f"agy ({resolve_agy_model_id(cfg.model, cfg.thinking_level)})"
        if cfg.provider == "agy"
        else f"gemini_api ({cfg.model} · {cfg.thinking_level})"
    )
    print(
        f"\n  ZCursor running at {url}\n"
        f"  Backend: {backend_desc} | Speed: {cfg.speed} | Mode: {cfg.mode}\n"
        f"  Status: {'Demo Mode' if cfg.effective_demo else 'LIVE via ' + cfg.provider}\n"
        f"  Kill Switch: Double-tap ESC anywhere on Windows\n",
        flush=True,
    )

    if args.open_browser:
        webbrowser.open(url)

    web.run_app(app, host=cfg.host, port=cfg.port, print=None)


if __name__ == "__main__":
    main()
