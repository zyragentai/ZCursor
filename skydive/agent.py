"""Ultra-fast Skydive agent orchestrator with streaming, action batching, and barge-in.

Core performance mechanics:
- Pulls hot frames directly from ScreenBuffer (0 ms capture wait on prompt dispatch).
- Streams model tokens & function calls over persistent HTTP/2 SSE.
- Executes multi-action batches in a single round-trip before capturing a settle frame.
- Compresses history by keeping only the latest N screenshots inline so TTFT stays flat.
- Instant cancellation on new prompt (barge-in) or global Double-Esc kill switch.
"""

from __future__ import annotations

import asyncio
import collections
import re
import time
import uuid
from typing import Any, Awaitable, Callable

from .agy_client import AgyACPClient, resolve_agy_model_id
from .capture import CapturedFrame, ScreenBuffer
from .config import RuntimeConfig
from .fast_reflex import execute_reflex_chain, match_instant_reflex
from .gemini_client import GeminiStreamClient, StreamEvent
from .native_win import NativeInputController
from .overlay import NativeDesktopOverlay

EmitFn = Callable[[dict[str, Any]], Awaitable[None]]

_DEEP_TASK_RE = re.compile(
    r"\b(?:deep|complex|hard|difficult|carefully|thorough(?:ly)?|step[\s-]by[\s-]step|in detail|"
    r"analy[sz]e|debug|refactor|architect|optimi[sz]e|compare|research|explain why|"
    r"write\s+(?:a\s+)?(?:full|long|detailed|complete)\s+(?:email|essay|report|script|code|plan)|"
    r"fix\s+(?:this|the|my)\s+(?:bug|error|code|script)|spreadsheet|formula|equation|solve|"
    r"multi[\s-]step|build\s+a\s+|create\s+a\s+(?:full|complete))\b",
    re.IGNORECASE,
)

_VISUAL_OR_ACTION_RE = re.compile(
    r"\b(?:screen|click|tap|press|type|write|open|close|scroll|drag|highlight|point|show me|where|"
    r"button|icon|window|tab|page|site|browser|app|file|folder|menu|setting|code|error|read this|"
    r"look at|what(?:'s| is) on|see|annotate|guide|drive|move|delete|send|email|reply|fill|submit|"
    r"dekho|kholo|likho|dikh[ao]|click karo)\b",
    re.IGNORECASE,
)


def classify_task_complexity(prompt: str) -> tuple[bool, str]:
    """Return (is_deep_or_hard, reason) to decide Helium Low vs Helium Medium."""
    p = (prompt or "").strip()
    if not p:
        return False, ""
    m = _DEEP_TASK_RE.search(p)
    if m:
        return True, f"deep/complex keyword ({m.group(0).strip()})"
    words = p.split()
    if len(words) >= 24 or len(p) >= 150:
        return True, "long multi-part instruction"
    if len(re.findall(r"\b(?:and then|after that|then also|finally)\b", p, re.IGNORECASE)) >= 2:
        return True, "multi-stage workflow"
    return False, ""


def needs_screenshot(prompt: str, mode: str) -> bool:
    """Skip image upload on tiny pure-chat voice checks (e.g. 'can you hear me?' / 'sun rahe ho?')."""
    p = (prompt or "").strip()
    if not p:
        return True
    if _VISUAL_OR_ACTION_RE.search(p):
        return True
    # Short pure conversational / chat question -> skip screenshot for instant Helium Low TTFT!
    if len(p) <= 75 and len(p.split()) <= 12:
        return False
    return True


class SkydiveAgent:
    """Real-time multimodal desktop co-pilot loop."""

    def __init__(
        self,
        config: RuntimeConfig,
        screen: ScreenBuffer,
        gemini: GeminiStreamClient,
        controller: NativeInputController,
        overlay: NativeDesktopOverlay,
        emit: EmitFn,
        agy: AgyACPClient | None = None,
    ) -> None:
        self._config = config
        self._screen = screen
        self._gemini = gemini
        self._agy = agy
        self._ctrl = controller
        self._overlay = overlay
        self._emit = emit

        self._history: list[dict[str, Any]] = []
        self._annotations: list[dict[str, Any]] = []
        self._active_task: asyncio.Task[None] | None = None
        self._task_queue: collections.deque[tuple[str, str | None, str]] = collections.deque()
        self._current_task_desc: str = ""
        self._submit_lock = asyncio.Lock()
        self._confirm_future: asyncio.Future[bool] | None = None
        self._status: str = "idle"
        self._run_id: str = ""
        self._last_metrics: dict[str, Any] = {
            "ttft_ms": None,
            "capture_ms": None,
            "encode_ms": None,
            "action_ms": None,
            "turn_ms": None,
            "frame_kb": None,
            "reused_frame": False,
        }

    @property
    def status(self) -> str:
        return self._status

    @property
    def annotations(self) -> list[dict[str, Any]]:
        return list(self._annotations)

    @property
    def metrics(self) -> dict[str, Any]:
        return dict(self._last_metrics)

    async def _set_status(self, status: str, detail: str = "") -> None:
        self._status = status
        await self._emit(
            {
                "type": "status",
                "status": status,
                "detail": detail,
                "queue_len": len(self._task_queue),
            }
        )

    def _is_sidecar_chat(self, prompt: str) -> bool:
        """True for short conversational/status utterances that should NOT cancel or queue behind an active task."""
        p = (prompt or "").strip()
        if not p or len(p) > 90 or len(p.split()) > 15:
            return False
        if _VISUAL_OR_ACTION_RE.search(p):
            return False
        if match_instant_reflex(p) is not None:
            return False
        return True

    async def _reply_while_working(self, prompt_text: str) -> None:
        """Instant non-interrupting voice/bubble reply while the active task keeps running."""
        low = prompt_text.lower()
        task_desc = (self._current_task_desc or "your task").strip()
        if any(k in low for k in ("what are you doing", "status", "still working", "progress", "done yet", "kya kar rahe")):
            reply = f"Still working on: {task_desc[:48]}."
        elif any(k in low for k in ("thank", "thanks", "nice", "good job", "awesome", "great", "cool")):
            reply = f"Anytime! Still finishing {task_desc[:40]}."
        elif any(k in low for k in ("hear me", "sun rahe", "listening", "hello", "hi", "hey")):
            reply = f"Yep, I hear you! Still on {task_desc[:40]}."
        else:
            reply = f"Heard you — still finishing {task_desc[:40]}."
        await self._emit({"type": "text_delta", "run_id": self._run_id, "delta": reply})
        if self._config.tts_enabled:
            await self._emit({"type": "tts", "text": reply})

    async def reset_session(self) -> None:
        await self.stop(reason="Session reset")
        self._history.clear()
        if self._agy and self._agy.is_ready:
            await self._agy.reset_session()
        await self.clear_annotations()
        await self._emit({"type": "session_reset"})

    async def clear_annotations(self) -> None:
        self._annotations.clear()
        self._overlay.clear()
        await self._emit({"type": "annotations", "items": []})

    async def submit_prompt(
        self,
        text: str = "",
        *,
        audio_b64: str | None = None,
        audio_mime: str = "audio/webm",
    ) -> None:
        """Start or cleanly redirect (barge-in) an active Skydive run with zero cancel-overlap."""
        prompt_text = (text or "").strip()
        if not prompt_text and not audio_b64:
            return

        # Instant local stop command clears queued follow-ups too
        if prompt_text.lower().rstrip(".!?") in ("stop", "halt", "cancel", "stop everything", "never mind", "nevermind"):
            self._task_queue.clear()
            await self.stop(reason="Stopped by voice/command")
            return

        async with self._submit_lock:
            # While a task is actively running, keep talking live without cancelling it!
            if self._active_task and not self._active_task.done():
                if prompt_text and not audio_b64 and self._is_sidecar_chat(prompt_text):
                    await self._reply_while_working(prompt_text)
                    return
                self._task_queue.append((prompt_text, audio_b64, audio_mime))
                q_len = len(self._task_queue)
                await self._emit(
                    {
                        "type": "task_queued",
                        "text": prompt_text or "[Voice command]",
                        "queue_len": q_len,
                    }
                )
                if self._config.tts_enabled:
                    await self._emit({"type": "tts", "text": "Got it, queued next."})
                await self._set_status(self._status or "acting", f"Queued (+{q_len})")
                return

            self._run_id = uuid.uuid4().hex[:8]
            self._active_task = asyncio.create_task(
                self._run_worker(prompt_text, audio_b64, audio_mime),
                name=f"zcursor-worker-{self._run_id}",
            )

    async def _run_worker(
        self,
        first_text: str,
        first_audio: str | None,
        first_mime: str,
    ) -> None:
        """Run the current command and seamlessly drain any queued follow-up tasks FIFO."""
        pending: tuple[str, str | None, str] | None = (first_text, first_audio, first_mime)
        while pending is not None:
            p_text, p_audio, p_mime = pending
            self._run_id = uuid.uuid4().hex[:8]
            self._current_task_desc = p_text or "Voice command"

            # Tier-1 Instant Reflex (<15ms, ZERO screenshot, ZERO LLM round-trip!)
            if self._config.mode == "act" and not self._config.demo_mode and p_text and not p_audio:
                reflex_actions = match_instant_reflex(p_text)
                if reflex_actions is not None:
                    await self._run_instant_reflex(p_text, reflex_actions)
                    pending = self._task_queue.popleft() if self._task_queue else None
                    continue

            await self._run_loop(self._run_id, p_text, p_audio, p_mime)
            pending = self._task_queue.popleft() if self._task_queue else None
        self._current_task_desc = ""

    async def _run_instant_reflex(self, prompt_text: str, reflex_actions: list[Any]) -> None:
        """Execute deterministic desktop commands locally in <15ms with zero LLM wait."""
        t0 = time.perf_counter()
        run_id = uuid.uuid4().hex[:8]
        sw, sh = self._screen.screen_size

        await self._emit(
            {
                "type": "run_start",
                "run_id": run_id,
                "prompt": prompt_text,
                "mode": "act",
                "provider": "reflex",
                "model": "instant-reflex",
                "thinking_level": "0ms",
                "demo": False,
            }
        )
        await self._set_status("acting", reflex_actions[0].label or "Instant action")

        logs, spoken = await execute_reflex_chain(
            reflex_actions,
            ctrl=self._ctrl,
            overlay=self._overlay,
            screen_w=sw,
            screen_h=sh,
            own_input=self._config.own_input,
        )
        total_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        self._last_metrics["ttft_ms"] = total_ms
        self._last_metrics["action_ms"] = total_ms
        self._last_metrics["turn_ms"] = total_ms

        for idx, log in enumerate(logs, start=1):
            await self._emit(
                {
                    "type": "action",
                    "run_id": run_id,
                    "step": idx,
                    "name": log["name"],
                    "label": log["label"],
                    "ms": log["ms"],
                }
            )
        await self._emit({"type": "text_delta", "run_id": run_id, "delta": spoken})
        await self._emit({"type": "metrics", "metrics": self.metrics})
        await self._emit(
            {
                "type": "run_done",
                "run_id": run_id,
                "summary": spoken,
                "spoken": spoken,
                "queue_len": len(self._task_queue),
            }
        )
        if self._config.tts_enabled and spoken:
            await self._emit({"type": "tts", "text": spoken})
        await self._set_status("idle", f"{spoken} ({total_ms}ms)")

    async def stop(self, reason: str = "Stopped by user", silent: bool = False) -> None:
        """Immediately halt active execution and drain agy cancel cleanly."""
        if not silent:
            self._task_queue.clear()
        if self._confirm_future and not self._confirm_future.done():
            self._confirm_future.set_result(False)
            self._confirm_future = None

        task = self._active_task
        if task and not task.done():
            task.cancel()
            if self._config.provider == "agy" and self._agy:
                await self._agy.cancel_turn(wait_s=3.5)
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        self._active_task = None
        if not silent:
            await self._set_status("idle", reason)
            await self._emit({"type": "system_note", "text": reason})

    def resolve_confirmation(self, approved: bool) -> None:
        if self._confirm_future and not self._confirm_future.done():
            self._confirm_future.set_result(bool(approved))

    def _prune_old_images(self) -> None:
        """Keep only the latest N inline screenshots in conversation history for flat TTFT."""
        max_imgs = self._config.speed_profile.max_history_images
        img_locs: list[tuple[int, int]] = []
        for ci, msg in enumerate(self._history):
            parts = msg.get("parts", [])
            for pi, part in enumerate(parts):
                if "inlineData" in part and str(part["inlineData"].get("mimeType", "")).startswith("image/"):
                    img_locs.append((ci, pi))

        drop_count = len(img_locs) - max_imgs
        if drop_count <= 0:
            return
        for ci, pi in img_locs[:drop_count]:
            self._history[ci]["parts"][pi] = {"text": "[previous screen frame pruned for speed]"}

    async def _run_loop(
        self,
        run_id: str,
        prompt_text: str,
        audio_b64: str | None,
        audio_mime: str,
    ) -> None:
        self._screen.set_active(True)
        try:
            mode = self._config.mode
            use_agy = self._config.provider == "agy" and self._agy is not None
            is_deep, deep_reason = classify_task_complexity(prompt_text)
            escalated_to_medium = (
                use_agy
                and self._config.auto_escalate_deep
                and is_deep
                and self._config.model == "gemini-helium"
                and self._config.thinking_level == "LOW"
            )
            effective_model_id = (
                "gemini-helium-medium"
                if escalated_to_medium
                else (
                    resolve_agy_model_id(self._config.model, self._config.thinking_level)
                    if use_agy
                    else self._config.model
                )
            )
            await self._emit(
                {
                    "type": "run_start",
                    "run_id": run_id,
                    "prompt": prompt_text or "[Voice command]",
                    "mode": mode,
                    "provider": self._config.provider,
                    "model": effective_model_id,
                    "thinking_level": "MEDIUM" if escalated_to_medium else self._config.thinking_level,
                    "escalated": escalated_to_medium,
                    "demo": self._config.effective_demo,
                }
            )

            if escalated_to_medium:
                warn_msg = "Using Helium Medium for this deep task — might be slower."
                await self._emit(
                    {
                        "type": "model_warning",
                        "run_id": run_id,
                        "model": "gemini-helium-medium",
                        "reason": deep_reason,
                        "text": warn_msg,
                    }
                )
                if self._config.tts_enabled:
                    await self._emit({"type": "tts", "text": "Using Helium Medium — might be a bit slower."})

            want_img = needs_screenshot(prompt_text, mode)
            if want_img or self._config.effective_demo:
                frame = await asyncio.to_thread(self._screen.get_or_capture_now)
                self._update_frame_metrics(frame)
            else:
                frame = self._screen.latest() or await asyncio.to_thread(self._screen.get_or_capture_now)

            if self._config.effective_demo:
                await self._run_demo_simulation(run_id, prompt_text or "Voice command", frame)
                return

            if use_agy:
                try:
                    await self._run_agy_loop(
                        run_id=run_id,
                        mode=mode,
                        prompt_text=prompt_text,
                        audio_b64=audio_b64,
                        audio_mime=audio_mime,
                        initial_frame=frame,
                        attach_initial_image=want_img,
                        override_model_id=effective_model_id if escalated_to_medium else None,
                    )
                finally:
                    if escalated_to_medium and self._agy:
                        # Immediately return to blazing-fast gemini-helium-low after deep task finishes!
                        asyncio.create_task(self._agy.sync_model())
                return

            user_parts: list[dict[str, Any]] = []
            if prompt_text:
                user_parts.append({"text": prompt_text})
            else:
                user_parts.append({"text": "Listen to the attached voice command and help on this screen."})

            if audio_b64:
                user_parts.append({"inlineData": {"mimeType": audio_mime, "data": audio_b64}})

            user_parts.append(
                {
                    "inlineData": {
                        "mimeType": "image/jpeg",
                        "data": frame.b64,
                    }
                }
            )
            self._history.append({"role": "user", "parts": user_parts})
            self._prune_old_images()

            for step_idx in range(1, self._config.max_steps + 1):
                await self._set_status("thinking", f"Step {step_idx} · {self._config.model} ({self._config.thinking_level})")
                turn_t0 = time.perf_counter()

                text_chunks: list[str] = []
                tool_calls: list[dict[str, Any]] = []
                model_parts: list[dict[str, Any]] = []
                ttft_ms: float | None = None
                err_msg: str | None = None

                async for ev in self._gemini.stream_turn(
                    self._history,
                    mode=mode,
                    screen_w=frame.screen_w,
                    screen_h=frame.screen_h,
                ):
                    if ev.kind == "ttft":
                        ttft_ms = ev.ms
                        self._last_metrics["ttft_ms"] = ttft_ms
                        await self._emit({"type": "metrics", "metrics": self.metrics})
                    elif ev.kind == "thought":
                        await self._emit({"type": "thought_delta", "run_id": run_id, "delta": ev.text})
                    elif ev.kind == "text":
                        text_chunks.append(ev.text)
                        await self._emit({"type": "text_delta", "run_id": run_id, "delta": ev.text})
                    elif ev.kind == "tool_call":
                        tool_calls.append({"name": ev.name, "args": ev.args})
                        model_parts.append({"functionCall": {"name": ev.name, "args": ev.args}})
                    elif ev.kind == "usage":
                        self._last_metrics["usage"] = ev.usage
                    elif ev.kind == "error":
                        err_msg = ev.text

                turn_ms = round((time.perf_counter() - turn_t0) * 1000.0, 1)
                self._last_metrics["turn_ms"] = turn_ms
                await self._emit({"type": "metrics", "metrics": self.metrics})

                if err_msg:
                    await self._emit({"type": "error", "text": err_msg})
                    await self._set_status("idle", "Error")
                    return

                full_text = "".join(text_chunks).strip()
                if full_text:
                    model_parts.insert(0, {"text": full_text})
                if model_parts:
                    self._history.append({"role": "model", "parts": model_parts})

                if not tool_calls:
                    await self._emit({"type": "run_done", "run_id": run_id, "summary": full_text or "Done."})
                    await self._set_status("idle", "Ready")
                    return

                # Execute batch of tool calls returned in this turn
                finished, should_capture, fn_responses = await self._execute_tool_batch(
                    run_id=run_id,
                    step_idx=step_idx,
                    tool_calls=tool_calls,
                    screen_w=frame.screen_w,
                    screen_h=frame.screen_h,
                )

                if finished:
                    await self._set_status("idle", "Done")
                    return

                # Append function responses + fresh post-action screenshot in ONE user turn
                resp_parts: list[dict[str, Any]] = list(fn_responses)
                if should_capture:
                    settle_s = self._config.speed_profile.post_action_settle_ms / 1000.0
                    if settle_s > 0:
                        await asyncio.sleep(settle_s)
                    frame = await asyncio.to_thread(self._screen.capture_fresh)
                    self._update_frame_metrics(frame)
                    resp_parts.append(
                        {
                            "inlineData": {
                                "mimeType": "image/jpeg",
                                "data": frame.b64,
                            }
                        }
                    )
                self._history.append({"role": "user", "parts": resp_parts})
                self._prune_old_images()

            await self._emit({"type": "run_done", "run_id": run_id, "summary": "Reached max step limit."})
            await self._set_status("idle", "Max steps reached")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._emit({"type": "error", "text": f"Agent error: {exc}"})
            await self._set_status("idle", "Error")
        finally:
            self._screen.set_active(False)

    async def _run_agy_loop(
        self,
        *,
        run_id: str,
        mode: str,
        prompt_text: str,
        audio_b64: str | None,
        audio_mime: str,
        initial_frame: CapturedFrame,
        attach_initial_image: bool = True,
        override_model_id: str | None = None,
    ) -> None:
        """Ultra-fast multi-step loop backed by persistent `agy acp --stdio` (Helium Low default)."""
        assert self._agy is not None
        frame = initial_frame
        next_text = prompt_text or "Listen to the attached voice command and help on this screen."
        next_audio = audio_b64
        send_img = attach_initial_image

        for step_idx in range(1, self._config.max_steps + 1):
            agy_model = override_model_id or resolve_agy_model_id(self._config.model, self._config.thinking_level)
            await self._set_status("thinking", f"Helium {'Medium' if 'medium' in agy_model else 'Low'}…" if "helium" in agy_model else agy_model)
            turn_t0 = time.perf_counter()

            text_chunks: list[str] = []
            fn_responses: list[dict[str, Any]] = []
            executed_count = 0
            finished = False
            should_capture = False
            err_msg: str | None = None

            # PIPELINED EXECUTION: execute each action THE MILLISECOND its JSON line streams in!
            async for ev in self._agy.stream_turn(
                user_text=next_text,
                mode=mode,
                screen_w=frame.screen_w,
                screen_h=frame.screen_h,
                image_b64=frame.b64 if send_img else None,
                audio_b64=next_audio,
                audio_mime=audio_mime,
                override_model_id=override_model_id,
            ):
                if ev.kind == "ttft":
                    self._last_metrics["ttft_ms"] = ev.ms
                    await self._emit({"type": "metrics", "metrics": self.metrics})
                elif ev.kind == "thought":
                    await self._emit({"type": "thought_delta", "run_id": run_id, "delta": ev.text})
                elif ev.kind == "text":
                    text_chunks.append(ev.text)
                    await self._emit({"type": "text_delta", "run_id": run_id, "delta": ev.text})
                elif ev.kind == "tool_call":
                    if not finished:
                        executed_count += 1
                        fin_one, cap_one, resps_one = await self._execute_tool_batch(
                            run_id=run_id,
                            step_idx=step_idx,
                            tool_calls=[{"name": ev.name, "args": ev.args}],
                            screen_w=frame.screen_w,
                            screen_h=frame.screen_h,
                        )
                        fn_responses.extend(resps_one)
                        if cap_one:
                            should_capture = True
                        if fin_one:
                            finished = True
                elif ev.kind == "usage":
                    self._last_metrics["usage"] = ev.usage
                elif ev.kind == "error":
                    err_msg = ev.text

            next_audio = None
            self._last_metrics["turn_ms"] = round((time.perf_counter() - turn_t0) * 1000.0, 1)
            await self._emit({"type": "metrics", "metrics": self.metrics})

            if err_msg:
                await self._emit({"type": "error", "text": err_msg})
                await self._set_status("idle", "Error")
                return

            if finished:
                await self._set_status("idle", "Done")
                return

            full_text = "".join(text_chunks).strip()
            if executed_count == 0:
                await self._emit({"type": "run_done", "run_id": run_id, "summary": full_text or "Done."})
                if self._config.tts_enabled and full_text:
                    await self._emit({"type": "tts", "text": full_text})
                await self._set_status("idle", "Ready")
                return

            # In Guide mode, annotations complete the turn unless more steps are requested
            if mode == "guide" and not should_capture:
                await self._emit({"type": "run_done", "run_id": run_id, "summary": full_text or "Guidance updated."})
                if self._config.tts_enabled and full_text:
                    await self._emit({"type": "tts", "text": full_text})
                await self._set_status("idle", "Ready")
                return

            if should_capture:
                settle_s = self._config.speed_profile.post_action_settle_ms / 1000.0
                if settle_s > 0:
                    await asyncio.sleep(settle_s)
                frame = await asyncio.to_thread(self._screen.capture_fresh)
                self._update_frame_metrics(frame)
                send_img = True

            summary_lines = [
                f"{r['functionResponse']['name']}={r['functionResponse']['response']}"
                for r in fn_responses
                if "functionResponse" in r
            ]
            next_text = "Done: " + "; ".join(summary_lines) + ". Next?"

        await self._emit({"type": "run_done", "run_id": run_id, "summary": "Reached max step limit."})
        await self._set_status("idle", "Max steps reached")

    def _update_frame_metrics(self, frame: CapturedFrame) -> None:
        self._last_metrics["capture_ms"] = frame.capture_ms
        self._last_metrics["encode_ms"] = frame.encode_ms
        self._last_metrics["frame_kb"] = round(frame.size_kb, 1)
        self._last_metrics["reused_frame"] = frame.reused

    async def _execute_tool_batch(
        self,
        *,
        run_id: str,
        step_idx: int,
        tool_calls: list[dict[str, Any]],
        screen_w: int,
        screen_h: int,
    ) -> tuple[bool, bool, list[dict[str, Any]]]:
        """Execute all tool calls emitted in a single turn.

        Returns (is_finished, needs_fresh_screenshot, function_response_parts).
        """
        fn_responses: list[dict[str, Any]] = []
        needs_capture = False
        glide_ms = self._config.speed_profile.cursor_glide_ms

        for idx, tc in enumerate(tool_calls):
            name = tc["name"]
            args = tc.get("args") or {}
            t0 = time.perf_counter()

            # Hard safety gate: never run input actions in Guide mode
            if self._config.mode == "guide" and name in ("click", "type_text", "press_keys", "scroll", "drag"):
                fn_responses.append(
                    {
                        "functionResponse": {
                            "name": name,
                            "response": {"ok": False, "error": "Blocked in Guide mode. Use annotate instead."},
                        }
                    }
                )
                continue

            if name == "finish":
                summary = str(args.get("summary") or "Completed.")
                await self._emit(
                    {
                        "type": "action",
                        "run_id": run_id,
                        "step": step_idx,
                        "name": "finish",
                        "label": summary,
                        "ms": 0.1,
                    }
                )
                await self._emit({"type": "run_done", "run_id": run_id, "summary": summary})
                if self._config.tts_enabled and summary:
                    await self._emit({"type": "tts", "text": summary})
                return True, False, fn_responses

            if name == "ask_confirm":
                summary = str(args.get("action_summary") or "Sensitive action")
                risk = str(args.get("risk_reason") or "Requires your confirmation.")
                approved = True
                if self._config.confirm_sensitive:
                    await self._set_status("confirm", summary)
                    loop = asyncio.get_running_loop()
                    self._confirm_future = loop.create_future()
                    await self._emit(
                        {
                            "type": "confirm_request",
                            "run_id": run_id,
                            "action_summary": summary,
                            "risk_reason": risk,
                        }
                    )
                    approved = await self._confirm_future
                    self._confirm_future = None
                fn_responses.append(
                    {
                        "functionResponse": {
                            "name": name,
                            "response": {"approved": approved},
                        }
                    }
                )
                await self._emit(
                    {
                        "type": "action",
                        "run_id": run_id,
                        "step": step_idx,
                        "name": "ask_confirm",
                        "label": f"{'Approved' if approved else 'Denied'}: {summary}",
                        "ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    }
                )
                if not approved:
                    await self._emit({"type": "run_done", "run_id": run_id, "summary": f"Paused: user declined '{summary}'."})
                    return True, False, fn_responses
                continue

            if name == "annotate":
                item = {
                    "id": uuid.uuid4().hex[:6],
                    "x": int(args.get("x", 500)),
                    "y": int(args.get("y", 500)),
                    "width": int(args.get("width") or 120),
                    "height": int(args.get("height") or 60),
                    "shape": str(args.get("shape") or "ring"),
                    "text": str(args.get("text") or ""),
                    "color": str(args.get("color") or "#38bdf8"),
                }
                self._annotations.append(item)
                self._overlay.set_annotations(self._annotations, screen_w, screen_h)
                ms = round((time.perf_counter() - t0) * 1000.0, 1)
                await self._emit({"type": "annotations", "items": self.annotations})
                await self._emit(
                    {
                        "type": "action",
                        "run_id": run_id,
                        "step": step_idx,
                        "name": "annotate",
                        "label": item["text"] or f"{item['shape']} at ({item['x']}, {item['y']})",
                        "x": item["x"],
                        "y": item["y"],
                        "ms": ms,
                    }
                )
                fn_responses.append({"functionResponse": {"name": name, "response": {"ok": True}}})
                continue

            if name == "clear_annotations":
                await self.clear_annotations()
                fn_responses.append({"functionResponse": {"name": name, "response": {"ok": True}}})
                continue

            if name == "wait":
                ms_wait = max(50, min(3000, int(args.get("ms") or 300)))
                await self._set_status("acting", str(args.get("reason") or f"Waiting {ms_wait}ms"))
                await asyncio.sleep(ms_wait / 1000.0)
                needs_capture = True
                fn_responses.append({"functionResponse": {"name": name, "response": {"ok": True, "waited_ms": ms_wait}}})
                continue

            # Real OS input actions using Skydive's own independent cursor & virtual keyboard HUD
            label = str(args.get("label") or name)
            own_input = self._config.own_input
            await self._set_status("acting", label)

            if name == "click":
                x, y = int(args.get("x", 500)), int(args.get("y", 500))
                btn = str(args.get("button") or "left")
                clicks = int(args.get("clicks") or 1)
                self._overlay.show_ai_cursor(x, y, screen_w, screen_h, click=True, label=label)
                px, py = await asyncio.to_thread(
                    self._ctrl.click, x, y, screen_w, screen_h, btn, clicks, glide_ms, own_input
                )
                await self._emit({"type": "cursor", "x": x, "y": y, "click": True, "button": btn})
                result: dict[str, Any] = {"ok": True, "pixel": [px, py]}
                needs_capture = True
            elif name == "type_text":
                txt = str(args.get("text") or "")
                enter = bool(args.get("enter", False))
                self._overlay.show_ai_keyboard(text=txt + (" ↵" if enter else ""))
                await asyncio.to_thread(self._ctrl.type_text, txt, enter)
                result = {"ok": True, "typed_chars": len(txt), "enter": enter}
                needs_capture = True
            elif name == "press_keys":
                keys = [str(k) for k in (args.get("keys") or [])]
                self._overlay.show_ai_keyboard(keys=keys)
                await asyncio.to_thread(self._ctrl.press_keys, keys)
                result = {"ok": True, "keys": keys}
                needs_capture = True
            elif name == "scroll":
                x, y = int(args.get("x", 500)), int(args.get("y", 500))
                dy = int(args.get("delta_y", 3))
                self._overlay.show_ai_cursor(x, y, screen_w, screen_h, click=False, label=f"scroll {dy}")
                await asyncio.to_thread(self._ctrl.scroll, x, y, dy, screen_w, screen_h, own_input)
                await self._emit({"type": "cursor", "x": x, "y": y, "click": False})
                result = {"ok": True, "delta_y": dy}
                needs_capture = True
            elif name == "drag":
                x1, y1 = int(args.get("x1", 400)), int(args.get("y1", 400))
                x2, y2 = int(args.get("x2", 600)), int(args.get("y2", 600))
                self._overlay.show_ai_cursor(x1, y1, screen_w, screen_h, click=True, label=label)
                await asyncio.to_thread(
                    self._ctrl.drag, x1, y1, x2, y2, screen_w, screen_h, max(65, glide_ms), own_input
                )
                self._overlay.show_ai_cursor(x2, y2, screen_w, screen_h, click=True, label=label)
                await self._emit({"type": "cursor", "x": x2, "y": y2, "click": True})
                result = {"ok": True}
                needs_capture = True
            else:
                result = {"ok": False, "error": f"Unknown tool: {name}"}

            action_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            self._last_metrics["action_ms"] = action_ms
            await self._emit(
                {
                    "type": "action",
                    "run_id": run_id,
                    "step": step_idx,
                    "name": name,
                    "label": label,
                    "x": args.get("x"),
                    "y": args.get("y"),
                    "ms": action_ms,
                }
            )
            await self._emit({"type": "metrics", "metrics": self.metrics})
            fn_responses.append({"functionResponse": {"name": name, "response": result}})

            # Slightly longer settle when clicking an input right before typing so focus lands cleanly
            if idx + 1 < len(tool_calls):
                next_name = str(tool_calls[idx + 1].get("name") or "")
                await asyncio.sleep(0.075 if (name == "click" and next_name == "type_text") else 0.03)

        return False, needs_capture, fn_responses

    async def _run_demo_simulation(self, run_id: str, prompt: str, frame: CapturedFrame) -> None:
        """Fast local end-to-end simulation when GEMINI_API_KEY is not yet configured."""
        mode = self._config.mode
        t0 = time.perf_counter()
        await self._set_status("thinking", f"Demo · {self._config.model} ({self._config.thinking_level})")
        await asyncio.sleep(0.06)

        ttft_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        self._last_metrics["ttft_ms"] = ttft_ms
        await self._emit({"type": "metrics", "metrics": self.metrics})

        if mode == "guide":
            tokens = [
                f"[Demo · {self._config.model} / {self._config.thinking_level}] ",
                "Watching your live desktop ",
                f"({frame.screen_w}×{frame.screen_h}). ",
                f"Highlighting key areas for: “{prompt}”. ",
                "Add GEMINI_API_KEY in Settings to drive live Gemini 4 Hydrogen inference.",
            ]
            for tok in tokens:
                await self._emit({"type": "text_delta", "run_id": run_id, "delta": tok})
                await asyncio.sleep(0.035)

            demo_annots = [
                {
                    "id": uuid.uuid4().hex[:6],
                    "x": 220,
                    "y": 140,
                    "width": 180,
                    "height": 70,
                    "shape": "box",
                    "text": "1. Primary focus area",
                    "color": "#38bdf8",
                },
                {
                    "id": uuid.uuid4().hex[:6],
                    "x": 500,
                    "y": 480,
                    "width": 90,
                    "height": 90,
                    "shape": "ring",
                    "text": "2. Target action point",
                    "color": "#22c55e",
                },
                {
                    "id": uuid.uuid4().hex[:6],
                    "x": 790,
                    "y": 240,
                    "width": 100,
                    "height": 60,
                    "shape": "arrow",
                    "text": "3. Quick controls",
                    "color": "#f59e0b",
                },
            ]
            self._annotations = demo_annots
            self._overlay.set_annotations(self._annotations, frame.screen_w, frame.screen_h)
            await self._emit({"type": "annotations", "items": self.annotations})
            await self._emit(
                {
                    "type": "action",
                    "run_id": run_id,
                    "step": 1,
                    "name": "annotate",
                    "label": "Placed 3 live guidance markers",
                    "x": 500,
                    "y": 480,
                    "ms": 0.4,
                }
            )
            self._last_metrics["action_ms"] = 0.4
            self._last_metrics["turn_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
            await self._emit({"type": "metrics", "metrics": self.metrics})
            await self._emit({"type": "run_done", "run_id": run_id, "summary": "Demo guidance overlay rendered."})
            await self._set_status("idle", "Ready (Demo)")
            return

        # ACT mode demo (dry-run cursor ripples + confirmation showcase, zero real OS mutations)
        tokens = [
            f"[Demo Act · {self._config.model} / {self._config.thinking_level}] ",
            f"Simulating batched action plan for “{prompt}” ",
            "(dry-run until GEMINI_API_KEY is set).",
        ]
        for tok in tokens:
            await self._emit({"type": "text_delta", "run_id": run_id, "delta": tok})
            await asyncio.sleep(0.03)

        await self._set_status("acting", "Simulated click batch")
        await self._emit({"type": "cursor", "x": 480, "y": 360, "click": True, "button": "left"})
        await self._emit(
            {
                "type": "action",
                "run_id": run_id,
                "step": 1,
                "name": "click",
                "label": "Dry-run click target (480, 360)",
                "x": 480,
                "y": 360,
                "ms": 0.6,
            }
        )
        await asyncio.sleep(0.18)

        if self._config.confirm_sensitive and any(
            kw in prompt.lower() for kw in ("send", "delete", "buy", "submit", "pay")
        ):
            await self._set_status("confirm", f"Confirm sensitive action: {prompt}")
            loop = asyncio.get_running_loop()
            self._confirm_future = loop.create_future()
            await self._emit(
                {
                    "type": "confirm_request",
                    "run_id": run_id,
                    "action_summary": f"Execute sensitive step for: {prompt}",
                    "risk_reason": "Detected potentially irreversible action keyword.",
                }
            )
            approved = await self._confirm_future
            self._confirm_future = None
            if not approved:
                await self._emit({"type": "run_done", "run_id": run_id, "summary": "Cancelled by user at safety gate."})
                await self._set_status("idle", "Ready (Demo)")
                return

        self._last_metrics["action_ms"] = 0.6
        self._last_metrics["turn_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        await self._emit({"type": "metrics", "metrics": self.metrics})
        await self._emit({"type": "run_done", "run_id": run_id, "summary": "Demo action sequence completed."})
        await self._set_status("idle", "Ready (Demo)")
