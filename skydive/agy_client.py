"""Persistent Antigravity CLI (`agy acp --stdio`) ultra-low-latency streaming backend.

Zero API key required — uses your active Antigravity sign-in directly.

Turbo Speed Optimizations:
1. Spawns ONE persistent warm `agy acp --stdio` process with
   `--include-default-customizations=false` (eliminates global skill/MCP prompt bloat).
2. Sends live compact JPEG frames (~25 KB) and optional raw voice audio inline in a
   single `session/prompt` JSON-RPC call — zero disk I/O, zero extra tool round-trips.
3. **Action-First Incremental NDJSON Streaming**: Prompts `gemini-4-hydrogen-low` to emit
   one-line JSON actions FIRST (zero wasted pre-action prose tokens!) and parses/yields
   each `StreamEvent(kind="tool_call")` THE INSTANT its line finishes streaming —
   overlapping model decoding with OS mouse/keyboard execution!
4. Live `session/set_model` switching, instant `session/cancel` barge-in/kill-switch,
   and automatic context-size rotation so TTFT stays flat over long sessions.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import time
from typing import Any, AsyncIterator

from .config import ROOT_DIR, RuntimeConfig
from .gemini_client import StreamEvent

_FENCE_RE = re.compile(r"```(?:skydive|json|ndjson)?\s*([\s\S]*?)```", re.IGNORECASE)


def resolve_agy_binary() -> str | None:
    return shutil.which("agy") or shutil.which("agy.exe")


def resolve_agy_model_id(model: str, thinking_level: str) -> str:
    """Map (model, thinking_level) to exact `agy models` identifier."""
    m = (model or "gemini-4-hydrogen").strip()
    lvl = (thinking_level or "LOW").strip().lower()
    if m.endswith(("-low", "-medium", "-high", "-xhigh")) or "orchestrator" in m:
        for base in (
            "gemini-4-hydrogen",
            "gemini-4-carbon",
            "gemini-4-neon",
            "gemini-helium",
            "claude-opus-5-5",
            "claude-sonnet-5-5",
        ):
            if m.startswith(base + "-"):
                if base in ("gemini-4-carbon", "claude-opus-5-5", "claude-sonnet-5-5") and lvl == "xhigh":
                    lvl = "high"
                return f"{base}-{lvl}"
        return m

    if m in ("gemini-4-carbon", "claude-opus-5-5", "claude-sonnet-5-5") and lvl == "xhigh":
        lvl = "high"
    if m in (
        "gemini-4-hydrogen",
        "gemini-4-carbon",
        "gemini-4-neon",
        "gemini-helium",
        "claude-opus-5-5",
        "claude-sonnet-5-5",
    ):
        return f"{m}-{lvl}"
    return m


def build_acp_system_prompt() -> str:
    """Ultra-lean, action-first prompt tuned specifically for gemini-helium-low speed."""
    return (
        "You are ZCursor, an instant desktop voice & screen co-pilot.\n"
        "RULES:\n"
        "- NEVER call workspace/file/browser/terminal tools.\n"
        "- Match the user's spoken language (English, Hindi, Hinglish, etc.) in ultra-short natural replies (<=8 words).\n"
        "- If the prompt is purely conversational (greeting/chat/question needing no click or overlay), reply directly in 1 tiny sentence with NO code block.\n"
        "- If the prompt needs screen guidance or desktop action, emit ```skydive NDJSON FIRST (one JSON per line), then <=6 words summary.\n"
        "- Coordinates x,y are 0..1000 (0,0 top-left; 1000,1000 bottom-right).\n"
        "- MODE=GUIDE: ONLY `annotate`, `clear_annotations`, `finish`.\n"
        "- MODE=ACT: `click`, `type_text`, `press_keys`, `scroll`, `drag`, `wait`, `ask_confirm`, `finish`. Batch deterministic steps in one turn. Use `ask_confirm` before irreversible sends/deletes/payments.\n"
        "- TYPING: Before `type_text`, ALWAYS `click` the target text box/editor first to focus it (unless the cursor caret is clearly already active inside that exact input).\n"
        "SCHEMAS:\n"
        '{"name":"annotate","args":{"x":500,"y":300,"width":140,"height":60,"shape":"ring|box|arrow","text":"Label","color":"#2d95ff"}}\n'
        '{"name":"click","args":{"x":500,"y":300,"button":"left","clicks":1,"label":"Target"}}\n'
        '{"name":"type_text","args":{"text":"query","enter":true,"label":"Type"}}\n'
        '{"name":"press_keys","args":{"keys":["ctrl","l"],"label":"Address bar"}}\n'
        '{"name":"scroll","args":{"x":500,"y":500,"delta_y":4,"label":"Scroll"}}\n'
        '{"name":"drag","args":{"x1":300,"y1":300,"x2":600,"y2":300,"label":"Drag"}}\n'
        '{"name":"ask_confirm","args":{"action_summary":"Send","risk_reason":"Irreversible"}}\n'
        '{"name":"finish","args":{"summary":"Done"}}\n'
    )


def _parse_action_obj(obj: Any) -> list[dict[str, Any]]:
    if isinstance(obj, dict):
        if "name" in obj:
            return [obj]
        if isinstance(obj.get("actions"), list):
            return [a for a in obj["actions"] if isinstance(a, dict) and "name" in a]
    elif isinstance(obj, list):
        return [a for a in obj if isinstance(a, dict) and "name" in a]
    return []


def extract_actions_from_response(full_text: str) -> list[dict[str, Any]]:
    """Parse actions from NDJSON lines or JSON arrays inside ```skydive fences."""
    out: list[dict[str, Any]] = []
    for block in _FENCE_RE.findall(full_text):
        raw = block.strip()
        if not raw:
            continue
        # Try whole-block JSON first (handles JSON arrays)
        try:
            parsed = json.loads(raw)
            acts = _parse_action_obj(parsed)
            if acts:
                out.extend(acts)
                continue
        except json.JSONDecodeError:
            pass
        # NDJSON line-by-line parse
        for line in raw.splitlines():
            s = line.strip().rstrip(",")
            if not s or not s.startswith("{"):
                continue
            try:
                out.extend(_parse_action_obj(json.loads(s)))
            except json.JSONDecodeError:
                continue
    return out


class IncrementalActionStreamParser:
    """Incrementally extracts NDJSON/JSON action objects *while* chunks stream in,
    and separates visible prose from fenced ```skydive JSON blocks."""

    def __init__(self) -> None:
        self._in_fence = False
        self._fence_buf = ""
        self._prose_buf = ""
        self._emitted_count = 0

    def feed(self, chunk: str) -> tuple[str, list[dict[str, Any]]]:
        """Feed a text delta; returns (visible_text_delta, newly_completed_actions)."""
        visible_out: list[str] = []
        actions_out: list[dict[str, Any]] = []

        i = 0
        text = chunk
        while i < len(text):
            if not self._in_fence:
                self._prose_buf += text[i:]
                i = len(text)
                idx = self._prose_buf.find("```")
                if idx != -1:
                    before = self._prose_buf[:idx]
                    if before:
                        visible_out.append(before)
                    rest = self._prose_buf[idx + 3 :]
                    self._prose_buf = ""
                    self._in_fence = True
                    # Strip optional language tag up to first newline
                    nl = rest.find("\n")
                    if nl != -1:
                        self._fence_buf = rest[nl + 1 :]
                    else:
                        self._fence_buf = "__TAG__" + rest
                    actions_out.extend(self._drain_fence_lines())
                elif len(self._prose_buf) > 4:
                    visible_out.append(self._prose_buf[:-3])
                    self._prose_buf = self._prose_buf[-3:]
            else:
                self._fence_buf += text[i:]
                i = len(text)
                if self._fence_buf.startswith("__TAG__"):
                    nl = self._fence_buf.find("\n")
                    if nl == -1:
                        break
                    self._fence_buf = self._fence_buf[nl + 1 :]

                end_idx = self._fence_buf.find("```")
                if end_idx != -1:
                    final_part = self._fence_buf[:end_idx]
                    after = self._fence_buf[end_idx + 3 :]
                    self._fence_buf = final_part + "\n"
                    actions_out.extend(self._drain_fence_lines(final=True))
                    self._fence_buf = ""
                    self._in_fence = False
                    if after:
                        # Continue scanning trailing prose after closing fence
                        text = after
                        i = 0
                else:
                    actions_out.extend(self._drain_fence_lines())

        return "".join(visible_out), actions_out

    def flush(self) -> tuple[str, list[dict[str, Any]]]:
        """Flush remaining buffered text or unclosed fence at end_turn."""
        vis = ""
        acts: list[dict[str, Any]] = []
        if self._in_fence:
            if self._fence_buf.startswith("__TAG__"):
                nl = self._fence_buf.find("\n")
                self._fence_buf = self._fence_buf[nl + 1 :] if nl != -1 else ""
            acts.extend(self._drain_fence_lines(final=True))
            self._fence_buf = ""
            self._in_fence = False
        elif self._prose_buf:
            vis = self._prose_buf
            self._prose_buf = ""
        return vis, acts

    def _drain_fence_lines(self, final: bool = False) -> list[dict[str, Any]]:
        acts: list[dict[str, Any]] = []
        if not self._fence_buf:
            return acts
        # Try parsing complete NDJSON lines immediately as soon as '\n' arrives
        while "\n" in self._fence_buf:
            line, rest = self._fence_buf.split("\n", 1)
            s = line.strip().rstrip(",")
            if s.startswith("{") and s.endswith("}"):
                try:
                    parsed = _parse_action_obj(json.loads(s))
                    if parsed:
                        acts.extend(parsed)
                        self._emitted_count += len(parsed)
                        self._fence_buf = rest
                        continue
                except json.JSONDecodeError:
                    pass
            # If the model emitted a multi-line JSON array instead of NDJSON, keep buffering until close
            if s in ("[", "]", "") or (s.startswith("[") and not s.endswith("]")):
                if not final:
                    break
            self._fence_buf = rest

        if final and self._fence_buf.strip():
            raw = self._fence_buf.strip()
            try:
                parsed = _parse_action_obj(json.loads(raw))
                acts.extend(parsed)
                self._emitted_count += len(parsed)
                self._fence_buf = ""
            except json.JSONDecodeError:
                pass
        return acts


class AgyACPClient:
    """Persistent async JSON-RPC client speaking to `agy acp --stdio`."""

    def __init__(self, config: RuntimeConfig) -> None:
        self._config = config
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._turn_lock = asyncio.Lock()
        self._rpc_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._active_queue: asyncio.Queue[dict[str, Any]] | None = None
        self._inflight_prompt_fut: asyncio.Future[dict[str, Any]] | None = None
        self._session_id: str | None = None
        self._active_model_id: str | None = None
        self._available_models: list[dict[str, str]] = []
        self._ready = False
        self._turn_images = 0

    @property
    def is_ready(self) -> bool:
        return self._ready and self._proc is not None and self._proc.returncode is None

    @property
    def available_models(self) -> list[dict[str, str]]:
        return list(self._available_models)

    async def warmup(self) -> float:
        """Spawn and warm `agy acp --stdio`, create initial session, and select default model."""
        t0 = time.perf_counter()
        try:
            await self._ensure_session()
        except Exception:
            pass
        return round((time.perf_counter() - t0) * 1000.0, 1)

    async def close(self) -> None:
        self._ready = False
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        self._proc = None
        self._session_id = None
        self._active_model_id = None

    async def reset_session(self) -> None:
        """Start a fresh ACP conversation while keeping the warm `agy` process alive."""
        if not self.is_ready:
            return
        async with self._lock:
            self._session_id = None
            self._active_model_id = None
            self._turn_images = 0
            await self._create_session_locked()
            target = resolve_agy_model_id(self._config.model, self._config.thinking_level)
            await self._set_model_locked(target)

    async def cancel_turn(self, wait_s: float = 3.5) -> None:
        """Immediately cancel the active ACP turn AND wait for agy to finish cancelling.

        Waiting for the inflight prompt future to resolve prevents `-32603`
        ('the running prompt is being cancelled; wait for it to finish') on the next turn.
        """
        if self._proc is None or self._proc.stdin is None or not self._session_id:
            return
        fut = self._inflight_prompt_fut
        try:
            note = {
                "jsonrpc": "2.0",
                "method": "session/cancel",
                "params": {"sessionId": self._session_id},
            }
            self._proc.stdin.write((json.dumps(note, separators=(",", ":")) + "\n").encode("utf-8"))
            await self._proc.stdin.drain()
        except Exception:
            pass
        if fut is not None and not fut.done() and wait_s > 0:
            try:
                await asyncio.wait_for(asyncio.shield(fut), timeout=wait_s)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                pass

    async def sync_model(self) -> None:
        """Switch the active ACP model live if idle (if mid-turn, next turn applies it)."""
        if not self.is_ready or not self._session_id or self._turn_lock.locked():
            return
        target = resolve_agy_model_id(self._config.model, self._config.thinking_level)
        if target == self._active_model_id:
            return
        async with self._lock:
            await self._set_model_locked(target)

    async def _ensure_session(self, override_model_id: str | None = None) -> None:
        async with self._lock:
            if self._proc is None or self._proc.returncode is not None:
                await self._spawn_locked()
            # Auto-rotate session after 10 image turns so context never slows down TTFT
            if not self._session_id or self._turn_images >= 10:
                self._session_id = None
                self._active_model_id = None
                self._turn_images = 0
                await self._create_session_locked()
            target = override_model_id or resolve_agy_model_id(self._config.model, self._config.thinking_level)
            if target != self._active_model_id:
                await self._set_model_locked(target)
            self._ready = True

    async def _spawn_locked(self) -> None:
        agy_bin = resolve_agy_binary()
        if not agy_bin:
            raise RuntimeError("`agy` CLI was not found on PATH. Install Antigravity CLI or switch to Gemini API.")

        self._proc = await asyncio.create_subprocess_exec(
            agy_bin,
            "acp",
            "--stdio",
            "--dangerously-skip-permissions",
            "--include-default-customizations=false",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=32 * 1024 * 1024,
        )
        self._pending.clear()
        self._reader_task = asyncio.create_task(self._stdout_reader(), name="skydive-agy-reader")

        init_resp = await self._rpc_call(
            "initialize",
            {"protocolVersion": 1, "clientCapabilities": {}},
            timeout_s=15.0,
        )
        if "error" in init_resp:
            raise RuntimeError(f"agy ACP initialize failed: {init_resp['error']}")

    async def _create_session_locked(self) -> None:
        resp = await self._rpc_call(
            "session/new",
            {
                "cwd": str(ROOT_DIR),
                "mcpServers": [],
                "_meta": {
                    "antigravity": {
                        "systemPrompt": {"append": build_acp_system_prompt()},
                    }
                },
            },
            timeout_s=25.0,
        )
        if "error" in resp:
            raise RuntimeError(f"agy ACP session/new failed: {resp['error']}")
        result = resp.get("result") or {}
        self._session_id = result["sessionId"]
        avail = (result.get("models") or {}).get("availableModels") or []
        if avail:
            self._available_models = [
                {"id": m["modelId"], "label": m.get("name") or m["modelId"]}
                for m in avail
                if isinstance(m, dict) and "modelId" in m
            ]

    async def _set_model_locked(self, model_id: str) -> None:
        if not self._session_id:
            return
        resp = await self._rpc_call(
            "session/set_model",
            {"sessionId": self._session_id, "modelId": model_id},
            timeout_s=10.0,
        )
        if "error" not in resp:
            self._active_model_id = model_id

    async def _rpc_call(
        self, method: str, params: dict[str, Any], timeout_s: float = 60.0
    ) -> dict[str, Any]:
        if self._proc is None or self._proc.stdin is None:
            raise RuntimeError("agy ACP process is not running")
        self._rpc_id += 1
        req_id = self._rpc_id
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut

        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        self._proc.stdin.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
        await self._proc.stdin.drain()
        try:
            return await asyncio.wait_for(fut, timeout=timeout_s)
        finally:
            self._pending.pop(req_id, None)

    async def _stdout_reader(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                raw_line = await self._proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue

                if "id" in msg and ("result" in msg or "error" in msg):
                    fut = self._pending.get(msg["id"])
                    if fut and not fut.done():
                        fut.set_result(msg)
                elif msg.get("method") == "session/update" and self._active_queue is not None:
                    await self._active_queue.put(msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError("agy ACP stream closed"))
            if self._active_queue is not None:
                await self._active_queue.put({"_eof": True})

    @staticmethod
    def _is_busy_cancel_error(err: Any) -> bool:
        if not isinstance(err, dict):
            return False
        msg = str(err.get("message") or "").lower()
        return (
            err.get("code") == -32603
            and (
                "being cancelled" in msg
                or "wait for it to finish" in msg
                or "already running" in msg
                or "in progress" in msg
            )
        )

    async def stream_turn(
        self,
        *,
        user_text: str,
        mode: str,
        screen_w: int,
        screen_h: int,
        image_b64: str | None = None,
        audio_b64: str | None = None,
        audio_mime: str = "audio/webm",
        override_model_id: str | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Send one multimodal turn to warm `agy acp` with turn serialization & -32603 recovery."""
        # If a previous prompt is still draining its cancel, wait for it before taking the turn lock
        if self._inflight_prompt_fut is not None and not self._inflight_prompt_fut.done():
            await self.cancel_turn(wait_s=3.5)

        async with self._turn_lock:
            for attempt in range(3):
                try:
                    await self._ensure_session(override_model_id=override_model_id)
                except Exception as exc:
                    yield StreamEvent(kind="error", text=str(exc))
                    return

                assert self._session_id is not None

                prompt_blocks: list[dict[str, Any]] = [
                    {
                        "type": "text",
                        "text": f"[MODE={mode.upper()} {screen_w}x{screen_h}] {user_text}",
                    }
                ]
                if audio_b64:
                    prompt_blocks.append({"type": "audio", "data": audio_b64, "mimeType": audio_mime})
                if image_b64:
                    if attempt == 0:
                        self._turn_images += 1
                    prompt_blocks.append({"type": "image", "data": image_b64, "mimeType": "image/jpeg"})

                queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
                self._active_queue = queue

                self._rpc_id += 1
                req_id = self._rpc_id
                resp_fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
                self._pending[req_id] = resp_fut
                self._inflight_prompt_fut = resp_fut

                assert self._proc is not None and self._proc.stdin is not None
                t_start = time.perf_counter()
                payload = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "session/prompt",
                    "params": {"sessionId": self._session_id, "prompt": prompt_blocks},
                }
                try:
                    self._proc.stdin.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
                    await self._proc.stdin.drain()
                except Exception as exc:
                    self._pending.pop(req_id, None)
                    self._inflight_prompt_fut = None
                    self._active_queue = None
                    if attempt < 2:
                        await self.close()
                        await asyncio.sleep(0.15)
                        continue
                    yield StreamEvent(kind="error", text=f"agy write failed: {exc}")
                    return

                got_first = False
                parser = IncrementalActionStreamParser()
                full_chunks: list[str] = []
                streamed_any_action = False
                should_retry = False

                try:
                    while True:
                        if resp_fut.done() and queue.empty():
                            break
                        get_task = asyncio.create_task(queue.get())
                        done, _ = await asyncio.wait(
                            {resp_fut, get_task}, return_when=asyncio.FIRST_COMPLETED
                        )
                        if get_task in done:
                            msg = get_task.result()
                            if msg.get("_eof"):
                                if attempt < 2 and not got_first:
                                    should_retry = True
                                    await self.close()
                                    break
                                yield StreamEvent(kind="error", text="agy ACP process exited unexpectedly.")
                                return
                            upd = (msg.get("params") or {}).get("update") or {}
                            kind = upd.get("sessionUpdate")

                            if kind == "agent_thought_chunk":
                                txt = (upd.get("content") or {}).get("text") or ""
                                if txt:
                                    if not got_first:
                                        got_first = True
                                        yield StreamEvent(
                                            kind="ttft",
                                            ms=round((time.perf_counter() - t_start) * 1000.0, 1),
                                        )
                                    yield StreamEvent(kind="thought", text=txt)
                            elif kind == "agent_message_chunk":
                                txt = (upd.get("content") or {}).get("text") or ""
                                if txt:
                                    if not got_first:
                                        got_first = True
                                        yield StreamEvent(
                                            kind="ttft",
                                            ms=round((time.perf_counter() - t_start) * 1000.0, 1),
                                        )
                                    full_chunks.append(txt)
                                    vis, new_actions = parser.feed(txt)
                                    if vis:
                                        yield StreamEvent(kind="text", text=vis)
                                    for act in new_actions:
                                        streamed_any_action = True
                                        yield StreamEvent(
                                            kind="tool_call",
                                            name=str(act.get("name") or ""),
                                            args=act.get("args") if isinstance(act.get("args"), dict) else {},
                                        )
                        else:
                            get_task.cancel()
                            try:
                                await get_task
                            except asyncio.CancelledError:
                                pass
                            while not queue.empty():
                                msg = queue.get_nowait()
                                upd = (msg.get("params") or {}).get("update") or {}
                                if upd.get("sessionUpdate") == "agent_message_chunk":
                                    txt = (upd.get("content") or {}).get("text") or ""
                                    if txt:
                                        full_chunks.append(txt)
                                        vis, new_actions = parser.feed(txt)
                                        if vis:
                                            yield StreamEvent(kind="text", text=vis)
                                        for act in new_actions:
                                            streamed_any_action = True
                                            yield StreamEvent(
                                                kind="tool_call",
                                                name=str(act.get("name") or ""),
                                                args=act.get("args") if isinstance(act.get("args"), dict) else {},
                                            )
                            break

                    if should_retry:
                        await asyncio.sleep(0.2)
                        continue

                    try:
                        resp = resp_fut.result()
                    except Exception as exc:
                        if attempt < 2 and not got_first:
                            await self.close()
                            await asyncio.sleep(0.2)
                            continue
                        yield StreamEvent(kind="error", text=f"agy stream interrupted: {exc}")
                        return

                    if "error" in resp:
                        err = resp["error"]
                        if self._is_busy_cancel_error(err) and attempt < 2:
                            # Wait briefly for cancel to finish; on second retry rotate to a fresh session!
                            if attempt == 0:
                                await asyncio.sleep(0.35)
                            else:
                                await self.reset_session()
                            continue
                        yield StreamEvent(kind="error", text=f"agy ACP error: {err}")
                        return

                    vis_tail, tail_actions = parser.flush()
                    if vis_tail:
                        yield StreamEvent(kind="text", text=vis_tail)
                    for act in tail_actions:
                        streamed_any_action = True
                        yield StreamEvent(
                            kind="tool_call",
                            name=str(act.get("name") or ""),
                            args=act.get("args") if isinstance(act.get("args"), dict) else {},
                        )

                    result = resp.get("result") or {}
                    if "usage" in result:
                        yield StreamEvent(kind="usage", usage=result["usage"])

                    if not streamed_any_action:
                        for act in extract_actions_from_response("".join(full_chunks)):
                            yield StreamEvent(
                                kind="tool_call",
                                name=str(act.get("name") or ""),
                                args=act.get("args") if isinstance(act.get("args"), dict) else {},
                            )
                    return
                except asyncio.CancelledError:
                    await self.cancel_turn(wait_s=2.5)
                    raise
                finally:
                    self._pending.pop(req_id, None)
                    if self._inflight_prompt_fut is resp_fut:
                        self._inflight_prompt_fut = None
                    self._active_queue = None
