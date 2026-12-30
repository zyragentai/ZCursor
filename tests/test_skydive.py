"""End-to-end verification suite for Skydive-Flash."""

from __future__ import annotations

import asyncio
import json
import sys
import time
import unittest
from pathlib import Path

import aiohttp
import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from skydive.agent import classify_task_complexity, needs_screenshot
from skydive.agy_client import (
    AgyACPClient,
    IncrementalActionStreamParser,
    extract_actions_from_response,
    resolve_agy_binary,
    resolve_agy_model_id,
)
from skydive.capture import ScreenBuffer
from skydive.config import RuntimeConfig
from skydive.fast_reflex import match_instant_reflex
from skydive.gemini_client import GeminiStreamClient
from skydive.native_win import denormalize
from skydive.server import SkydiveServer


class SkydiveEndToEndTests(unittest.IsolatedAsyncioTestCase):
    def test_default_model_config_and_payload(self) -> None:
        cfg = RuntimeConfig()
        self.assertEqual(cfg.model, "gemini-helium")
        self.assertEqual(cfg.thinking_level, "LOW")
        self.assertEqual(cfg.speed, "fastest")
        self.assertTrue(cfg.auto_escalate_deep)
        self.assertEqual(resolve_agy_model_id(cfg.model, cfg.thinking_level), "gemini-helium-low")

        client = GeminiStreamClient(cfg)
        payload_guide = client.build_payload(
            contents=[{"role": "user", "parts": [{"text": "help"}]}],
            mode="guide",
            screen_w=1440,
            screen_h=900,
        )
        gen = payload_guide["generationConfig"]
        self.assertEqual(gen["thinkingConfig"]["thinkingLevel"], "LOW")
        self.assertEqual(gen["mediaResolution"], "MEDIA_RESOLUTION_LOW")
        guide_tools = {t["name"] for t in payload_guide["tools"][0]["functionDeclarations"]}
        self.assertEqual(guide_tools, {"annotate", "clear_annotations", "finish"})

        # Easy model & thinking level switching
        cfg.model = "gemini-4-carbon"
        cfg.thinking_level = "HIGH"
        cfg.speed = "balanced"
        payload_act = client.build_payload(
            contents=[{"role": "user", "parts": [{"text": "click search"}]}],
            mode="act",
            screen_w=1440,
            screen_h=900,
        )
        self.assertEqual(payload_act["generationConfig"]["thinkingConfig"]["thinkingLevel"], "HIGH")
        self.assertEqual(payload_act["generationConfig"]["mediaResolution"], "MEDIA_RESOLUTION_MEDIUM")
        act_tools = {t["name"] for t in payload_act["tools"][0]["functionDeclarations"]}
        self.assertIn("click", act_tools)
        self.assertIn("ask_confirm", act_tools)

    def test_agy_model_mapping_and_action_parser(self) -> None:
        self.assertEqual(resolve_agy_model_id("gemini-4-hydrogen", "LOW"), "gemini-4-hydrogen-low")
        self.assertEqual(resolve_agy_model_id("gemini-4-hydrogen", "XHIGH"), "gemini-4-hydrogen-xhigh")
        self.assertEqual(resolve_agy_model_id("gemini-4-carbon", "XHIGH"), "gemini-4-carbon-high")
        self.assertEqual(resolve_agy_model_id("gemini-4-neon", "MEDIUM"), "gemini-4-neon-medium")
        self.assertEqual(resolve_agy_model_id("gemini-pro-orchestrator", "LOW"), "gemini-pro-orchestrator")

        sample = (
            "Highlighting the search box.\n"
            "```skydive\n"
            '[{"name":"annotate","args":{"x":500,"y":120,"shape":"ring","text":"Search"}},'
            '{"name":"finish","args":{"summary":"Highlighted search"}}]\n'
            "```"
        )
        actions = extract_actions_from_response(sample)
        self.assertEqual([a["name"] for a in actions], ["annotate", "finish"])
        self.assertEqual(actions[0]["args"]["x"], 500)

        # Verify action-first incremental NDJSON streaming yields action #1 BEFORE action #2 arrives!
        parser = IncrementalActionStreamParser()
        vis1, acts1 = parser.feed('```skydive\n{"name":"click","args":{"x":420,"y":180,"label":"Search"}}\n')
        self.assertEqual(vis1, "")
        self.assertEqual(len(acts1), 1)
        self.assertEqual(acts1[0]["name"], "click")

        vis2, acts2 = parser.feed('{"name":"type_text","args":{"text":"hello","enter":true}}\n```\nDone!')
        self.assertEqual([a["name"] for a in acts2], ["type_text"])
        vis3, acts3 = parser.flush()
        self.assertEqual((vis2 + vis3).strip(), "Done!")
        self.assertEqual(acts3, [])

        # Verify exact -32603 cancel-overlap error is recognized for auto-retry
        self.assertTrue(
            AgyACPClient._is_busy_cancel_error(
                {
                    "code": -32603,
                    "message": "Can't add this prompt to session abc: the running prompt is being cancelled; wait for it to finish, then send this prompt again",
                }
            )
        )
        self.assertFalse(AgyACPClient._is_busy_cancel_error({"code": -32601, "message": "Method not found"}))

    async def test_agy_busy_cancel_auto_recovery(self) -> None:
        """Simulate exact -32603 'being cancelled' response on attempt 0 and verify clean recovery on attempt 1."""
        cfg = RuntimeConfig(provider="agy")
        client = AgyACPClient(cfg)

        class _FakeStdin:
            def __init__(self, on_write):
                self._on_write = on_write

            def write(self, data: bytes) -> None:
                self._on_write(json.loads(data.decode("utf-8")))

            async def drain(self) -> None:
                return None

        class _FakeProc:
            def __init__(self, on_write):
                self.returncode = None
                self.stdin = _FakeStdin(on_write)

        calls = {"n": 0}

        def on_rpc(msg: dict) -> None:
            if msg.get("method") != "session/prompt":
                return
            req_id = msg["id"]
            calls["n"] += 1
            fut = client._pending.get(req_id)
            if calls["n"] == 1:
                fut.set_result(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32603,
                            "message": "Can't add this prompt to session s1: the running prompt is being cancelled; wait for it to finish, then send this prompt again",
                        },
                    }
                )
            else:
                client._active_queue.put_nowait(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "s1",
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {
                                    "type": "text",
                                    "text": '```skydive\n{"name":"finish","args":{"summary":"Recovered cleanly"}}\n```\nRecovered.',
                                },
                            },
                        },
                    }
                )
                fut.set_result({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})

        client._proc = _FakeProc(on_rpc)
        client._session_id = "s1"
        client._active_model_id = "gemini-helium-low"
        client._ready = True

        events = []
        async for ev in client.stream_turn(user_text="hi", mode="guide", screen_w=1440, screen_h=900):
            events.append(ev)

        self.assertEqual(calls["n"], 2, "Expected automatic retry after -32603")
        self.assertFalse(any(e.kind == "error" for e in events), f"Unexpected error event: {events}")
        tool_names = [e.name for e in events if e.kind == "tool_call"]
        self.assertEqual(tool_names, ["finish"])

    async def test_live_agy_end_to_end_guide_turn(self) -> None:
        if not resolve_agy_binary():
            self.skipTest("agy CLI not installed")

        cfg = RuntimeConfig(provider="agy", model="gemini-4-hydrogen", thinking_level="LOW", mode="guide", port=0, demo_mode=False)
        server = SkydiveServer(cfg, dry_run_input=True)
        app = server.create_app()

        runner = aiohttp.web.AppRunner(app)
        await runner.setup()
        site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"

        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(f"{base}/ws") as ws:
                    init_msg = await ws.receive_json(timeout=5.0)
                    self.assertEqual(init_msg["config"]["provider"], "agy")
                    self.assertFalse(init_msg["config"]["demo_mode"])

                    t0 = time.perf_counter()
                    await ws.send_json(
                        {
                            "type": "prompt",
                            "text": "Put one ring annotation near the center of this screen describing what you see, then finish.",
                        }
                    )
                    streamed = []
                    annotations = []
                    ttft_ms = None
                    got_done = False
                    deadline = time.monotonic() + 35.0
                    while time.monotonic() < deadline and not got_done:
                        msg = await ws.receive_json(timeout=30.0)
                        t = msg.get("type")
                        if t == "text_delta":
                            streamed.append(msg.get("delta", ""))
                        elif t == "annotations":
                            annotations = msg.get("items") or []
                        elif t == "metrics" and msg.get("metrics", {}).get("ttft_ms") is not None:
                            ttft_ms = msg["metrics"]["ttft_ms"]
                        elif t == "error":
                            self.fail(f"Live agy turn failed: {msg.get('text')}")
                        elif t == "run_done":
                            got_done = True

                    wall_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    full_text = "".join(streamed).strip()
                    print(
                        f"  [LIVE AGY] wall={wall_ms}ms ttft={ttft_ms}ms annots={len(annotations)} text={full_text[:120]!r}",
                        flush=True,
                    )
                    self.assertTrue(got_done, "Expected run_done from live agy turn")
                    self.assertTrue(full_text or annotations, "Expected live text or annotations from agy")
        finally:
            await runner.cleanup()

    def test_instant_reflex_matcher_and_compound_chains(self) -> None:
        r1 = match_instant_reflex("open notepad")
        self.assertIsNotNone(r1)
        self.assertEqual(r1[0].kind, "open_app")
        self.assertEqual(r1[0].payload["target"], "notepad.exe")

        r2 = match_instant_reflex("type hi")
        self.assertIsNotNone(r2)
        self.assertEqual(r2[0].kind, "type_text")
        self.assertEqual(r2[0].payload, {"text": "hi", "enter": False})

        r3 = match_instant_reflex("type hello world and press enter")
        self.assertIsNotNone(r3)
        self.assertEqual(r3[0].payload, {"text": "hello world", "enter": True})

        r4 = match_instant_reflex("open notepad and type hi")
        self.assertIsNotNone(r4)
        self.assertEqual([a.kind for a in r4], ["open_app", "focus_app", "type_text"])
        self.assertEqual(r4[2].payload["text"], "hi")

        r5 = match_instant_reflex("scroll down")
        self.assertIsNotNone(r5)
        self.assertEqual(r5[0].kind, "scroll")

        r6 = match_instant_reflex("volume up")
        self.assertIsNotNone(r6)
        self.assertEqual(r6[0].payload["keys"], ["volumeup"])

        # Visual tasks must cleanly fall through to agy Vision LLM
        self.assertIsNone(match_instant_reflex("click the blue login button in the top right"))

    def test_focus_first_typing_routing_and_guard(self) -> None:
        from skydive.native_win import NativeInputController

        # Plain literal typing still works immediately (with ensure_external_focus guard)
        r_plain = match_instant_reflex("type hi")
        self.assertIsNotNone(r_plain)
        self.assertEqual([a.kind for a in r_plain], ["type_text"])
        self.assertEqual(r_plain[0].payload["text"], "hi")

        # Literal text containing "in" without a UI target noun still types literally
        r_lit = match_instant_reflex("type meet me in 5 minutes")
        self.assertIsNotNone(r_lit)
        self.assertEqual([a.kind for a in r_lit], ["type_text"])
        self.assertEqual(r_lit[0].payload["text"], "meet me in 5 minutes")

        # "type X in <known app>" launches + waits/focuses app + types
        r_app = match_instant_reflex("type hi in notepad")
        self.assertIsNotNone(r_app)
        self.assertEqual([a.kind for a in r_app], ["open_app", "focus_app", "type_text"])
        self.assertEqual(r_app[0].payload["name"], "Notepad")
        self.assertEqual(r_app[1].payload["name"], "Notepad")
        self.assertEqual(r_app[2].payload, {"text": "hi", "enter": False})

        # "type X in <UI input>" MUST defer to Vision LLM so it clicks to focus first!
        self.assertIsNone(match_instant_reflex("type hello world in the search bar"))
        self.assertIsNone(match_instant_reflex("type hi in chat"))

        # Compound open + type uses real focus_app wait instead of blind sleep
        r_cmp = match_instant_reflex("open notepad and type hi")
        self.assertIsNotNone(r_cmp)
        self.assertEqual([a.kind for a in r_cmp], ["open_app", "focus_app", "type_text"])

        # External focus guard returns True cleanly in dry-run mode
        ctrl = NativeInputController(dry_run=True)
        self.assertTrue(ctrl.ensure_external_focus())
        self.assertTrue(ctrl.wait_and_focus_new_window(0, "Notepad", 0.2))

    async def test_whisper_large_v3_default_and_hallucination_filter(self) -> None:
        from skydive.voice_live import GroqWhisperClient

        cfg = RuntimeConfig(groq_api_key="test-key")
        self.assertEqual(cfg.groq_whisper_model, "whisper-large-v3")
        self.assertEqual(cfg.to_public_dict()["groq_whisper_model"], "whisper-large-v3")

        class _FakeResp:
            def __init__(self, status_code: int, payload: dict) -> None:
                self.status_code = status_code
                self._payload = payload
                self.text = json.dumps(payload)

            def json(self) -> dict:
                return self._payload

        seen_models = []

        class _FakeClient:
            is_closed = False

            async def post(self, url, headers=None, files=None, data=None):
                seen_models.append(data.get("model"))
                self.last_data = data
                return _FakeResp(
                    200,
                    {
                        "text": "Thank you for watching",
                        "segments": [{"no_speech_prob": 0.94, "avg_logprob": -1.45}],
                    },
                )

        whisper = GroqWhisperClient(cfg)
        whisper._client = _FakeClient()
        text, _ms, err = await whisper.transcribe_audio(b"RIFFtest", filename="clip.wav", mime="audio/wav")
        self.assertIsNone(err)
        self.assertEqual(seen_models, ["whisper-large-v3"])
        self.assertEqual(whisper._client.last_data["response_format"], "verbose_json")
        self.assertEqual(text, "", "Expected high-no_speech noise segment to be suppressed")

    def test_open_another_tab_and_search_reflex(self) -> None:
        for phrase in (
            "open another tab and search for a good gaming laptop under 80k",
            "also open another tab and search for a good gaming laptop under 80k",
        ):
            acts = match_instant_reflex(phrase)
            self.assertIsNotNone(acts, f"Expected reflex match for: {phrase}")
            self.assertEqual([a.kind for a in acts], ["open_url"])
            url = acts[0].payload["url"]
            self.assertIn("google.com/search?q=", url)
            self.assertIn("gaming+laptop+under+80k", url)

    async def test_multitask_queue_and_sidecar_chat_while_working(self) -> None:
        from skydive.agent import SkydiveAgent
        from skydive.native_win import NativeInputController
        from skydive.overlay import NativeDesktopOverlay

        cfg = RuntimeConfig(provider="agy", mode="act", demo_mode=False, tts_enabled=True)
        events: list[dict] = []
        task1_started = asyncio.Event()
        release_task1 = asyncio.Event()
        run_order: list[str] = []

        async def _emit(ev: dict) -> None:
            events.append(ev)

        screen = ScreenBuffer(get_profile=lambda: cfg.speed_profile, monitor_index=cfg.monitor_index)
        agent = SkydiveAgent(
            config=cfg,
            screen=screen,
            gemini=GeminiStreamClient(cfg),
            controller=NativeInputController(dry_run=True),
            overlay=NativeDesktopOverlay(),
            emit=_emit,
            agy=None,
        )

        async def _fake_run_loop(run_id: str, prompt_text: str, audio_b64, audio_mime) -> None:
            run_order.append(f"start:{prompt_text}")
            if "chrome" in prompt_text.lower():
                task1_started.set()
                await release_task1.wait()
            run_order.append(f"done:{prompt_text}")
            await _emit({"type": "run_done", "run_id": run_id, "summary": f"Finished {prompt_text}"})

        async def _fake_reflex(prompt_text: str, reflex_actions: list) -> None:
            run_order.append(f"reflex:{prompt_text}")
            await _emit({"type": "run_done", "run_id": "rx", "summary": f"Reflex {prompt_text}"})

        agent._run_loop = _fake_run_loop
        agent._run_instant_reflex = _fake_reflex

        # Start slow task #1 (non-reflex so it goes through _run_loop)
        await agent.submit_prompt("look at chrome and check the top result")
        await asyncio.wait_for(task1_started.wait(), timeout=2.0)

        # Send conversational sidecar chat while task #1 is running -> replies immediately WITHOUT cancelling!
        await agent.submit_prompt("what are you doing?")
        sidecar_deltas = [e["delta"] for e in events if e.get("type") == "text_delta"]
        self.assertTrue(sidecar_deltas, "Expected immediate sidecar reply while task #1 runs")
        self.assertIn("Still working on", sidecar_deltas[0])
        self.assertFalse(agent._active_task.done(), "Sidecar chat must NOT cancel active task #1")

        # Queue follow-up command while task #1 is still running!
        await agent.submit_prompt("open another tab and search for a good gaming laptop under 80k")
        queued_events = [e for e in events if e.get("type") == "task_queued"]
        self.assertEqual(len(queued_events), 1)
        self.assertEqual(queued_events[0]["queue_len"], 1)
        self.assertFalse(agent._active_task.done(), "Follow-up task must queue without cancelling task #1")

        # Release task #1 -> verify task #1 completes uninterrupted and queued task #2 auto-runs next!
        release_task1.set()
        await asyncio.wait_for(agent._active_task, timeout=3.0)
        self.assertEqual(
            run_order,
            [
                "start:look at chrome and check the top result",
                "done:look at chrome and check the top result",
                "reflex:open another tab and search for a good gaming laptop under 80k",
            ],
        )

    async def test_instant_reflex_websocket_under_25ms_with_tts(self) -> None:
        cfg = RuntimeConfig(provider="agy", mode="act", port=0, demo_mode=False)
        server = SkydiveServer(cfg, dry_run_input=True)
        app = server.create_app()
        runner = aiohttp.web.AppRunner(app)
        await runner.setup()
        site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(f"http://127.0.0.1:{port}/ws?preview=0") as ws:
                    await ws.receive_json(timeout=3.0)  # init
                    t0 = time.perf_counter()
                    await ws.send_json({"type": "prompt", "text": "type hi"})
                    got_tts = None
                    got_done = False
                    while not got_done or got_tts is None:
                        msg = await ws.receive_json(timeout=2.0)
                        if msg.get("type") == "tts":
                            got_tts = msg.get("text")
                        elif msg.get("type") == "run_done":
                            got_done = True
                    ms = (time.perf_counter() - t0) * 1000.0
                    print(f"  [INSTANT REFLEX] 'type hi' end-to-end ws={ms:.1f}ms tts={got_tts!r}", flush=True)
                    self.assertLess(ms, 150.0)
                    self.assertEqual(got_tts, "Typed it.")
        finally:
            await runner.cleanup()

    def test_helium_complexity_router_and_screenshot_skip(self) -> None:
        # Fast everyday / voice checks stay on Helium Low
        self.assertFalse(classify_task_complexity("open notepad")[0])
        self.assertFalse(classify_task_complexity("click settings")[0])
        self.assertFalse(classify_task_complexity("can you hear me?")[0])
        # Deep / hard tasks escalate to Helium Medium
        deep1, r1 = classify_task_complexity("debug this python async deadlock step by step")
        self.assertTrue(deep1)
        self.assertTrue(len(r1) > 0)
        deep2, _ = classify_task_complexity("analyze and compare these two spreadsheets carefully")
        self.assertTrue(deep2)
        long_prompt = " ".join(["word"] * 25)
        self.assertTrue(classify_task_complexity(long_prompt)[0])

        # Pure conversational checks skip screenshot tokens for fastest TTFT
        self.assertFalse(needs_screenshot("can you hear me?", "act"))
        self.assertFalse(needs_screenshot("sun rahe ho?", "act"))
        # Visual / action prompts include screenshot
        self.assertTrue(needs_screenshot("click the blue button", "act"))
        self.assertTrue(needs_screenshot("what is on my screen?", "guide"))

    async def test_helium_medium_escalation_warning_and_revert(self) -> None:
        cfg = RuntimeConfig(provider="agy", model="gemini-helium", thinking_level="LOW", mode="guide", port=0, demo_mode=False)
        server = SkydiveServer(cfg, dry_run_input=True)
        models_seen: list[str] = []

        class _FakeAgy:
            is_ready = True

            async def warmup(self) -> float:
                return 1.0

            async def close(self) -> None:
                return None

            async def sync_model(self) -> None:
                models_seen.append(f"sync:{resolve_agy_model_id(cfg.model, cfg.thinking_level)}")

            async def cancel_turn(self, wait_s: float = 3.5) -> None:
                return None

            async def stream_turn(self, **kwargs):
                models_seen.append(kwargs.get("override_model_id") or resolve_agy_model_id(cfg.model, cfg.thinking_level))
                from skydive.gemini_client import StreamEvent
                yield StreamEvent(kind="text", text="Done analyzing.")

        server.agy = _FakeAgy()  # type: ignore[assignment]
        server.agent._agy = server.agy
        app = server.create_app()
        runner = aiohttp.web.AppRunner(app)
        await runner.setup()
        site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(f"http://127.0.0.1:{port}/ws?preview=0") as ws:
                    await ws.receive_json(timeout=3.0)  # init
                    await ws.send_json({"type": "prompt", "text": "debug this python async deadlock step by step"})
                    got_warn = None
                    got_done = False
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not got_done:
                        msg = await ws.receive_json(timeout=3.0)
                        if msg.get("type") == "model_warning":
                            got_warn = msg
                        elif msg.get("type") == "run_done":
                            got_done = True
                    await asyncio.sleep(0.05)
                    self.assertTrue(got_done)
                    self.assertIsNotNone(got_warn, "Expected model_warning for deep task")
                    self.assertIn("Helium Medium", got_warn["text"])
                    self.assertEqual(got_warn["model"], "gemini-helium-medium")
                    self.assertEqual(models_seen[0], "gemini-helium-medium")
                    self.assertIn("sync:gemini-helium-low", models_seen)
        finally:
            await runner.cleanup()

    def test_coordinate_denormalize(self) -> None:
        self.assertEqual(denormalize(0, 0, 1440, 900), (0, 0))
        self.assertEqual(denormalize(1000, 1000, 1440, 900), (1439, 899))
        self.assertEqual(denormalize(500, 500, 1440, 900), (720, 450))
        self.assertEqual(denormalize(-20, 1200, 1440, 900), (0, 899))

    async def test_gemini_sse_streaming_parser(self) -> None:
        sse_chunks = [
            b'data: {"candidates":[{"content":{"parts":[{"text":"Clicking search","thought":true}]}}]}\n\n',
            b'data: {"candidates":[{"content":{"parts":[{"text":"Opening search bar."}]}}]}\n\n',
            b'data: {"candidates":[{"content":{"parts":[{"functionCall":{"name":"click","args":{"x":450,"y":120,"label":"Search box"}}},{"functionCall":{"name":"type_text","args":{"text":"weather","enter":true}}}]}}],"usageMetadata":{"promptTokenCount":320,"candidatesTokenCount":24}}\n\n',
        ]

        async def handler(request: httpx.Request) -> httpx.Response:
            assert "models/gemini-helium:streamGenerateContent" in str(request.url)
            assert request.headers.get("x-goog-api-key") == "test-key"
            body = json.loads(request.content.decode("utf-8"))
            assert body["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "LOW"
            return httpx.Response(200, content=b"".join(sse_chunks), headers={"content-type": "text/event-stream"})

        cfg = RuntimeConfig(api_key="test-key")
        client = GeminiStreamClient(cfg)
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

        events = []
        async for ev in client.stream_turn(
            contents=[{"role": "user", "parts": [{"text": "search weather"}]}],
            mode="act",
            screen_w=1440,
            screen_h=900,
        ):
            events.append(ev)
        await client.close()

        kinds = [e.kind for e in events]
        self.assertIn("ttft", kinds)
        self.assertIn("thought", kinds)
        self.assertIn("text", kinds)
        tool_calls = [e for e in events if e.kind == "tool_call"]
        self.assertEqual([t.name for t in tool_calls], ["click", "type_text"])
        self.assertEqual(tool_calls[0].args["x"], 450)
        self.assertIn("usage", kinds)

    def test_screen_buffer_zero_wait_cache(self) -> None:
        cfg = RuntimeConfig()
        buf = ScreenBuffer(get_profile=lambda: cfg.speed_profile)
        buf.start()
        try:
            # Wait briefly for initial warm frame
            frame = buf.capture_fresh(timeout_s=3.0)
            self.assertGreater(len(frame.jpeg_bytes), 1000)
            self.assertGreater(frame.screen_w, 0)
            self.assertGreater(frame.screen_h, 0)

            # Hot read must be near-zero latency (<5 ms)
            t0 = time.perf_counter()
            hot = buf.get_or_capture_now()
            hot_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(hot_ms, 5.0)
            self.assertEqual(hot.seq, frame.seq)
            print(
                f"  [bench] hot_read={hot_ms:.3f}ms grab={frame.capture_ms}ms enc={frame.encode_ms}ms kb={frame.size_kb:.1f}",
                flush=True,
            )
        finally:
            buf.stop()

    async def test_live_server_http_and_websocket_e2e(self) -> None:
        cfg = RuntimeConfig(port=0, demo_mode=True)
        server = SkydiveServer(cfg, dry_run_input=True)
        app = server.create_app()

        runner = aiohttp.web.AppRunner(app)
        await runner.setup()
        site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"

        try:
            async with aiohttp.ClientSession() as session:
                # 1. Static HUD and Floating Pill both load fast
                t0 = time.perf_counter()
                async with session.get(f"{base}/") as r:
                    self.assertEqual(r.status, 200)
                    html = await r.text()
                    self.assertIn("ZCursor", html)
                hud_ms = (time.perf_counter() - t0) * 1000.0

                async with session.get(f"{base}/pill") as r:
                    self.assertEqual(r.status, 200)
                    pill_html = await r.text()
                    self.assertIn("pill.js", pill_html)

                # 2. Health endpoint reflects gemini-helium LOW default
                async with session.get(f"{base}/api/health") as r:
                    self.assertEqual(r.status, 200)
                    health = await r.json()
                    self.assertTrue(health["ok"])
                    self.assertEqual(health["model"], "gemini-helium")
                    self.assertEqual(health["thinking_level"], "LOW")

                # 3. Live capture benchmark endpoint
                async with session.get(f"{base}/api/benchmark") as r:
                    self.assertEqual(r.status, 200)
                    bench = await r.json()
                    self.assertEqual(len(bench["samples"]), 3)
                    print(f"  [bench] hud_load={hud_ms:.1f}ms samples={bench['samples']}", flush=True)

                # 4. Full WebSocket flow: init -> Guide prompt -> Act safety confirm -> model switch
                async with session.ws_connect(f"{base}/ws") as ws:
                    init_msg = await ws.receive_json(timeout=3.0)
                    self.assertEqual(init_msg["type"], "init")
                    self.assertEqual(init_msg["config"]["model"], "gemini-helium")
                    self.assertEqual(init_msg["config"]["thinking_level"], "LOW")

                    # Send a Guide Mode prompt
                    await ws.send_json({"type": "prompt", "text": "Point out controls"})
                    got_text = False
                    got_ann = False
                    got_done = False
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not got_done:
                        msg = await ws.receive_json(timeout=3.0)
                        if msg["type"] == "text_delta":
                            got_text = True
                        elif msg["type"] == "annotations" and len(msg["items"]) >= 1:
                            got_ann = True
                        elif msg["type"] == "run_done":
                            got_done = True
                    self.assertTrue(got_text, "Expected streaming text deltas")
                    self.assertTrue(got_ann, "Expected Guidance annotations")
                    self.assertTrue(got_done, "Expected run_done")

                    # Switch to Act mode + test safety confirmation gate
                    await ws.send_json({"type": "config_patch", "patch": {"mode": "act"}})
                    await ws.send_json({"type": "prompt", "text": "Delete the draft and send it"})
                    got_confirm = False
                    got_done2 = False
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not got_done2:
                        msg = await ws.receive_json(timeout=3.0)
                        if msg["type"] == "confirm_request":
                            got_confirm = True
                            await ws.send_json({"type": "confirm_response", "approved": True})
                        elif msg["type"] == "run_done":
                            got_done2 = True
                    self.assertTrue(got_confirm, "Expected safety confirm_request")
                    self.assertTrue(got_done2, "Expected run_done after approval")

                    # Live model switch test
                    await ws.send_json(
                        {"type": "config_patch", "patch": {"model": "gemini-4-carbon", "thinking_level": "MEDIUM"}}
                    )
                    deadline = time.monotonic() + 3.0
                    switched = False
                    while time.monotonic() < deadline and not switched:
                        msg = await ws.receive_json(timeout=2.0)
                        if msg["type"] == "config" and msg["config"]["model"] == "gemini-4-carbon":
                            self.assertEqual(msg["config"]["thinking_level"], "MEDIUM")
                            switched = True
                    self.assertTrue(switched, "Expected live model switch broadcast")
        finally:
            await runner.cleanup()

    def test_custom_mouse_logo_and_contour_extraction(self) -> None:
        from PIL import Image
        from skydive.gui import extract_logo_contour

        static_dir = ROOT / "static"
        for fname in ("skydive-logo.png", "skydive-logo-amber.png"):
            path = static_dir / fname
            self.assertTrue(path.is_file(), f"Missing logo asset: {path}")
            img = Image.open(path).convert("RGBA")
            self.assertEqual(img.size, (512, 512))
            # Transparent borders & solid opaque mouse center
            self.assertEqual(img.getpixel((0, 0))[3], 0)
            self.assertEqual(img.getpixel((511, 0))[3], 0)
            self.assertEqual(img.getpixel((0, 511))[3], 0)
            self.assertEqual(img.getpixel((511, 511))[3], 0)
            self.assertGreater(img.getpixel((256, 256))[3], 240)

        contour = extract_logo_contour(static_dir / "skydive-logo.png")
        self.assertGreaterEqual(len(contour), 16)
        for nx, ny in contour:
            self.assertGreaterEqual(nx, 0.0)
            self.assertLessEqual(nx, 1.0)
            self.assertGreaterEqual(ny, 0.0)
            self.assertLessEqual(ny, 1.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
