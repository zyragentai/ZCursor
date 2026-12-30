"""Direct HTTP/2 SSE streaming client for Gemini 4 Hydrogen (zero heavy SDK overhead).

Optimizations:
- Persistent HTTP/2 keep-alive connection pool (`httpx.AsyncClient(http2=True)`).
- Startup TCP + TLS + ALPN pre-warming to eliminate cold-start handshake latency.
- Direct `streamGenerateContent?alt=sse` streaming so text and tool calls arrive
  as soon as the first chunks flush.
- Clean support for `thinkingConfig.thinkingLevel` ("LOW" default on gemini-4-hydrogen)
  and `mediaResolution` ("MEDIA_RESOLUTION_LOW" / "MEDIA_RESOLUTION_MEDIUM").
"""

from __future__ import annotations

import asyncio
import json
import ssl
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import httpx

from .config import RuntimeConfig


@dataclass(slots=True)
class StreamEvent:
    kind: str  # "ttft" | "thought" | "text" | "tool_call" | "usage" | "error"
    text: str = ""
    name: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    ms: float = 0.0
    usage: dict[str, Any] = field(default_factory=dict)


# Lean, high-signal tool declarations on Gemini's normalized 0-1000 coordinate grid.
SKYDIVE_TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "name": "click",
        "description": "Click at normalized screen coordinates (0-1000 on both x and y). Use in ACT mode.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "x": {"type": "INTEGER", "description": "Horizontal position 0..1000 (left=0, right=1000)."},
                "y": {"type": "INTEGER", "description": "Vertical position 0..1000 (top=0, bottom=1000)."},
                "button": {"type": "STRING", "enum": ["left", "right", "middle"]},
                "clicks": {"type": "INTEGER", "description": "1 for single click, 2 for double click."},
                "label": {"type": "STRING", "description": "Short 2-5 word description of target UI element."},
            },
            "required": ["x", "y"],
        },
    },
    {
        "name": "type_text",
        "description": "Type text at the currently focused input. Always click the target input field first to focus it before calling type_text unless it is already focused. Optionally press Enter right after.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "text": {"type": "STRING"},
                "enter": {"type": "BOOLEAN", "description": "Press Enter after typing."},
                "label": {"type": "STRING"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "press_keys",
        "description": "Press a key or hotkey chord, e.g. ['ctrl','l'], ['alt','tab'], ['win'], ['enter'], ['esc'].",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "keys": {"type": "ARRAY", "items": {"type": "STRING"}},
                "label": {"type": "STRING"},
            },
            "required": ["keys"],
        },
    },
    {
        "name": "scroll",
        "description": "Scroll at normalized (x, y). Positive delta_y scrolls down, negative scrolls up.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "x": {"type": "INTEGER"},
                "y": {"type": "INTEGER"},
                "delta_y": {"type": "INTEGER", "description": "Scroll ticks (e.g. 4 down, -4 up)."},
                "label": {"type": "STRING"},
            },
            "required": ["x", "y", "delta_y"],
        },
    },
    {
        "name": "drag",
        "description": "Drag mouse from (x1, y1) to (x2, y2) in normalized 0..1000 coordinates.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "x1": {"type": "INTEGER"},
                "y1": {"type": "INTEGER"},
                "x2": {"type": "INTEGER"},
                "y2": {"type": "INTEGER"},
                "label": {"type": "STRING"},
            },
            "required": ["x1", "y1", "x2", "y2"],
        },
    },
    {
        "name": "annotate",
        "description": "Draw a visual overlay marker on the user's screen (ring, box, or arrow) to guide them without clicking.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "x": {"type": "INTEGER", "description": "Target center or top-left X (0..1000)."},
                "y": {"type": "INTEGER", "description": "Target center or top-left Y (0..1000)."},
                "width": {"type": "INTEGER", "description": "Optional box width in 0..1000 units."},
                "height": {"type": "INTEGER", "description": "Optional box height in 0..1000 units."},
                "shape": {"type": "STRING", "enum": ["ring", "box", "arrow"]},
                "text": {"type": "STRING", "description": "Short callout caption shown near the marker."},
                "color": {"type": "STRING", "description": "Hex color like #38bdf8 or #22c55e."},
            },
            "required": ["x", "y", "shape", "text"],
        },
    },
    {
        "name": "clear_annotations",
        "description": "Clear all on-screen visual annotations.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "wait",
        "description": "Wait briefly for a page or app to finish loading (100-3000 ms).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "ms": {"type": "INTEGER"},
                "reason": {"type": "STRING"},
            },
            "required": ["ms"],
        },
    },
    {
        "name": "ask_confirm",
        "description": "Pause and ask the user for explicit approval before irreversible/sensitive actions (sending messages, deleting, payments, form submissions).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action_summary": {"type": "STRING"},
                "risk_reason": {"type": "STRING"},
            },
            "required": ["action_summary", "risk_reason"],
        },
    },
    {
        "name": "finish",
        "description": "Call when the user's request is complete or answered.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "summary": {"type": "STRING", "description": "Ultra-concise summary of what was done or shown."},
            },
            "required": ["summary"],
        },
    },
]


def build_system_instruction(mode: str, screen_w: int, screen_h: int) -> str:
    mode_rules = (
        "MODE = GUIDE (Visual Co-Pilot): NEVER call click, type_text, press_keys, scroll, or drag. "
        "Instead, call `annotate` to draw glowing rings/boxes/arrows directly over the exact UI targets "
        "on screen and give a crisp 1-2 sentence instruction, then call `finish`."
        if mode == "guide"
        else "MODE = ACT (Fast Computer Control): Directly operate the desktop using click, type_text, "
        "press_keys, scroll, drag. BATCH consecutive safe actions in ONE turn whenever deterministic "
        "(e.g. click address bar + type_text(enter=true)) to minimize round-trips! "
        "Before any irreversible/sensitive action (sending email/chat, deleting files, checkout/payment, submitting credentials), "
        "ALWAYS call `ask_confirm` first. Call `finish` as soon as the goal is achieved."
    )
    return (
        f"You are Skydive, an ultra-fast real-time desktop co-pilot watching a {screen_w}x{screen_h} Windows screen.\n"
        f"{mode_rules}\n"
        "COORDINATES: Every x,y is normalized to 0..1000 (0,0 = top-left; 1000,1000 = bottom-right).\n"
        "STYLE: Be ultra-brief (1 short sentence max per turn). Stream intent clearly, act fast, zero filler."
    )


class GeminiStreamClient:
    """Persistent HTTP/2 streaming client for Gemini models."""

    def __init__(self, config: RuntimeConfig) -> None:
        self._config = config
        self._client: httpx.AsyncClient | None = None
        self._ssl_ctx: ssl.SSLContext | None = None
        self._warmed = False

    async def _ensure_client_async(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            def _build_client() -> httpx.AsyncClient:
                if self._ssl_ctx is None:
                    self._ssl_ctx = ssl.create_default_context()
                limits = httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=120.0)
                timeout = httpx.Timeout(connect=5.0, read=60.0, write=15.0, pool=5.0)
                return httpx.AsyncClient(
                    http2=True,
                    verify=self._ssl_ctx,
                    limits=limits,
                    timeout=timeout,
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream",
                        "User-Agent": "Skydive-Flash/0.1",
                    },
                )

            # Offload Windows root-cert store & h2 import completely off the event loop
            self._client = await asyncio.to_thread(_build_client)
        return self._client

    async def warmup(self) -> float:
        """Pre-establish TCP + TLS + HTTP/2 connection so first prompt has minimal TTFT."""
        client = await self._ensure_client_async()
        t0 = time.perf_counter()
        try:
            await client.get(f"{self._config.api_base}/models", timeout=3.0)
            self._warmed = True
        except Exception:
            pass
        return round((time.perf_counter() - t0) * 1000.0, 1)

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    def build_payload(
        self,
        contents: list[dict[str, Any]],
        mode: str,
        screen_w: int,
        screen_h: int,
    ) -> dict[str, Any]:
        profile = self._config.speed_profile
        allowed_tools = SKYDIVE_TOOL_DECLARATIONS
        if mode == "guide":
            # Restrict tool schema in guide mode for even fewer prompt tokens + hard safety
            allowed_tools = [
                t
                for t in SKYDIVE_TOOL_DECLARATIONS
                if t["name"] in ("annotate", "clear_annotations", "finish")
            ]

        gen_cfg: dict[str, Any] = {
            "temperature": self._config.temperature,
            "mediaResolution": profile.media_resolution,
            "thinkingConfig": {
                "thinkingLevel": self._config.thinking_level,
            },
        }

        return {
            "systemInstruction": {
                "parts": [{"text": build_system_instruction(mode, screen_w, screen_h)}]
            },
            "contents": contents,
            "tools": [{"functionDeclarations": allowed_tools}],
            "toolConfig": {"functionCallingConfig": {"mode": "AUTO"}},
            "generationConfig": gen_cfg,
        }

    async def stream_turn(
        self,
        contents: list[dict[str, Any]],
        mode: str,
        screen_w: int,
        screen_h: int,
    ) -> AsyncIterator[StreamEvent]:
        """Stream a single model turn over HTTP/2 SSE and yield incremental events."""
        if not self._config.has_api_key:
            yield StreamEvent(kind="error", text="Missing GEMINI_API_KEY.")
            return

        client = await self._ensure_client_async()
        url = f"{self._config.api_base}/models/{self._config.model}:streamGenerateContent?alt=sse"
        payload = self.build_payload(contents, mode, screen_w, screen_h)
        headers = {"x-goog-api-key": self._config.api_key}

        t_start = time.perf_counter()
        got_first = False

        try:
            async with client.stream("POST", url, json=payload, headers=headers) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode("utf-8", errors="replace")
                    # Friendly concise error extraction
                    msg = body[:400]
                    try:
                        parsed_err = json.loads(body)
                        msg = parsed_err.get("error", {}).get("message", msg)
                    except Exception:
                        pass
                    yield StreamEvent(
                        kind="error",
                        text=f"Gemini API HTTP {resp.status_code}: {msg}",
                    )
                    return

                async for line in resp.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue

                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue

                    if not got_first:
                        got_first = True
                        yield StreamEvent(
                            kind="ttft",
                            ms=round((time.perf_counter() - t_start) * 1000.0, 1),
                        )

                    for cand in chunk.get("candidates", []):
                        parts = cand.get("content", {}).get("parts", [])
                        for part in parts:
                            if "text" in part and part["text"]:
                                if part.get("thought"):
                                    yield StreamEvent(kind="thought", text=part["text"])
                                else:
                                    yield StreamEvent(kind="text", text=part["text"])
                            elif "functionCall" in part:
                                fc = part["functionCall"]
                                yield StreamEvent(
                                    kind="tool_call",
                                    name=fc.get("name", ""),
                                    args=fc.get("args") or {},
                                )

                    if "usageMetadata" in chunk:
                        yield StreamEvent(kind="usage", usage=chunk["usageMetadata"])
        except httpx.HTTPError as exc:
            yield StreamEvent(kind="error", text=f"Network error: {exc}")
