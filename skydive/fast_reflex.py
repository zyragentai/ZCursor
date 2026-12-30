"""Sub-15ms Local Instant Reflex Engine for Skydive Flash.

Handles deterministic everyday desktop commands locally with ZERO LLM round-trip:
- Launching apps ("open notepad", "open chrome", "open calculator", "open settings", etc.)
- Direct typing ("type hi", "write hello world and press enter")
- Web navigation & search ("go to youtube.com", "search for weather", "youtube lo-fi beats")
- Keyboard shortcuts ("copy", "paste", "undo", "new tab", "close tab", "press enter", "save")
- Scrolling & window management ("scroll down", "minimize", "switch window", "volume up")
- Compound chains ("open notepad and type hi", "open chrome and go to github.com")

Anything that needs visual understanding or multi-step reasoning cleanly returns None
and falls through immediately to `agy` (`gemini-4-hydrogen-low`).
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass, field
from typing import Any

from .native_win import IS_WINDOWS, NativeInputController
from .overlay import NativeDesktopOverlay


@dataclass(slots=True)
class ReflexAction:
    kind: str  # "open_app" | "open_url" | "focus_app" | "type_text" | "press_keys" | "scroll" | "sleep"
    payload: dict[str, Any] = field(default_factory=dict)
    label: str = ""
    spoken: str = ""
    sensitive: bool = False


# Fast Windows app launch registry: spoken alias -> (executable / URI / shell target, display name)
APP_ALIASES: dict[str, tuple[str, str]] = {
    "notepad": ("notepad.exe", "Notepad"),
    "note pad": ("notepad.exe", "Notepad"),
    "calculator": ("calc.exe", "Calculator"),
    "calc": ("calc.exe", "Calculator"),
    "paint": ("mspaint.exe", "Paint"),
    "ms paint": ("mspaint.exe", "Paint"),
    "explorer": ("explorer.exe", "File Explorer"),
    "file explorer": ("explorer.exe", "File Explorer"),
    "files": ("explorer.exe", "File Explorer"),
    "my computer": ("explorer.exe", "File Explorer"),
    "cmd": ("cmd.exe", "Command Prompt"),
    "command prompt": ("cmd.exe", "Command Prompt"),
    "powershell": ("powershell.exe", "PowerShell"),
    "terminal": ("wt.exe", "Windows Terminal"),
    "windows terminal": ("wt.exe", "Windows Terminal"),
    "task manager": ("taskmgr.exe", "Task Manager"),
    "settings": ("ms-settings:", "Windows Settings"),
    "windows settings": ("ms-settings:", "Windows Settings"),
    "control panel": ("control.exe", "Control Panel"),
    "snipping tool": ("ms-screenclip:", "Snipping Tool"),
    "chrome": ("chrome", "Chrome"),
    "google chrome": ("chrome", "Chrome"),
    "edge": ("msedge", "Microsoft Edge"),
    "microsoft edge": ("msedge", "Microsoft Edge"),
    "firefox": ("firefox", "Firefox"),
    "opera": ("opera", "Opera"),
    "opera gx": ("opera", "Opera GX"),
    "vs code": ("code", "VS Code"),
    "vscode": ("code", "VS Code"),
    "visual studio code": ("code", "VS Code"),
    "spotify": ("spotify:", "Spotify"),
    "discord": ("discord:", "Discord"),
    "roblox": ("roblox-player:", "Roblox"),
    "roblox studio": ("roblox-studio:", "Roblox Studio"),
    "word": ("winword", "Word"),
    "excel": ("excel", "Excel"),
    "powerpoint": ("powerpnt", "PowerPoint"),
    "clock": ("ms-clock:", "Clock"),
    "calendar": ("outlookcal:", "Calendar"),
    "mail": ("mailto:", "Mail"),
    "store": ("ms-windows-store:", "Microsoft Store"),
    "microsoft store": ("ms-windows-store:", "Microsoft Store"),
}

SITE_SHORTCUTS: dict[str, tuple[str, str]] = {
    "youtube": ("https://www.youtube.com", "YouTube"),
    "google": ("https://www.google.com", "Google"),
    "gmail": ("https://mail.google.com", "Gmail"),
    "github": ("https://github.com", "GitHub"),
    "chatgpt": ("https://chatgpt.com", "ChatGPT"),
    "reddit": ("https://www.reddit.com", "Reddit"),
    "twitter": ("https://x.com", "X"),
    "x": ("https://x.com", "X"),
    "twitch": ("https://www.twitch.tv", "Twitch"),
    "netflix": ("https://www.netflix.com", "Netflix"),
    "whatsapp": ("https://web.whatsapp.com", "WhatsApp"),
    "wikipedia": ("https://www.wikipedia.org", "Wikipedia"),
    "amazon": ("https://www.amazon.com", "Amazon"),
}

HOTKEY_PHRASES: dict[str, tuple[list[str], str, str]] = {
    "press enter": (["enter"], "Enter", "Pressed Enter."),
    "hit enter": (["enter"], "Enter", "Pressed Enter."),
    "enter": (["enter"], "Enter", "Pressed Enter."),
    "press escape": (["esc"], "Esc", "Pressed Escape."),
    "escape": (["esc"], "Esc", "Pressed Escape."),
    "press tab": (["tab"], "Tab", "Pressed Tab."),
    "backspace": (["backspace"], "Backspace", "Deleted."),
    "press space": (["space"], "Space", "Pressed Space."),
    "copy": (["ctrl", "c"], "Copy", "Copied."),
    "copy that": (["ctrl", "c"], "Copy", "Copied."),
    "paste": (["ctrl", "v"], "Paste", "Pasted."),
    "paste it": (["ctrl", "v"], "Paste", "Pasted."),
    "cut": (["ctrl", "x"], "Cut", "Cut."),
    "undo": (["ctrl", "z"], "Undo", "Undone."),
    "undo that": (["ctrl", "z"], "Undo", "Undone."),
    "redo": (["ctrl", "y"], "Redo", "Redone."),
    "select all": (["ctrl", "a"], "Select All", "Selected all."),
    "save": (["ctrl", "s"], "Save", "Saved."),
    "save file": (["ctrl", "s"], "Save", "Saved."),
    "find": (["ctrl", "f"], "Find", "Opened find."),
    "new tab": (["ctrl", "t"], "New Tab", "Opened new tab."),
    "open new tab": (["ctrl", "t"], "New Tab", "Opened new tab."),
    "open a new tab": (["ctrl", "t"], "New Tab", "Opened new tab."),
    "new browser tab": (["ctrl", "t"], "New Tab", "Opened new tab."),
    "open another tab": (["ctrl", "t"], "New Tab", "Opened another tab."),
    "another tab": (["ctrl", "t"], "New Tab", "Opened another tab."),
    "close tab": (["ctrl", "w"], "Close Tab", "Closed tab."),
    "reopen tab": (["ctrl", "shift", "t"], "Reopen Tab", "Reopened tab."),
    "next tab": (["ctrl", "tab"], "Next Tab", "Next tab."),
    "previous tab": (["ctrl", "shift", "tab"], "Previous Tab", "Previous tab."),
    "refresh": (["f5"], "Refresh", "Refreshed."),
    "reload": (["ctrl", "r"], "Reload", "Reloaded."),
    "reload page": (["ctrl", "r"], "Reload", "Reloaded."),
    "go back": (["alt", "left"], "Back", "Went back."),
    "go forward": (["alt", "right"], "Forward", "Went forward."),
    "switch window": (["alt", "tab"], "Switch Window", "Switched window."),
    "alt tab": (["alt", "tab"], "Switch Window", "Switched window."),
    "next window": (["alt", "tab"], "Switch Window", "Switched window."),
    "close window": (["alt", "f4"], "Close Window", "Closed window."),
    "minimize": (["win", "down"], "Minimize", "Minimized."),
    "minimize window": (["win", "down"], "Minimize", "Minimized."),
    "maximize": (["win", "up"], "Maximize", "Maximized."),
    "maximize window": (["win", "up"], "Maximize", "Maximized."),
    "show desktop": (["win", "d"], "Show Desktop", "Showing desktop."),
    "address bar": (["ctrl", "l"], "Address Bar", "Focused address bar."),
    "focus address bar": (["ctrl", "l"], "Address Bar", "Focused address bar."),
    "zoom in": (["ctrl", "+"], "Zoom In", "Zoomed in."),
    "zoom out": (["ctrl", "-"], "Zoom Out", "Zoomed out."),
    "volume up": (["volumeup"], "Volume Up", "Volume up."),
    "turn volume up": (["volumeup"], "Volume Up", "Volume up."),
    "louder": (["volumeup"], "Volume Up", "Volume up."),
    "volume down": (["volumedown"], "Volume Down", "Volume down."),
    "turn volume down": (["volumedown"], "Volume Down", "Volume down."),
    "quieter": (["volumedown"], "Volume Down", "Volume down."),
    "mute": (["mute"], "Mute", "Toggled mute."),
    "unmute": (["mute"], "Unmute", "Toggled mute."),
    "pause": (["playpause"], "Play/Pause", "Toggled playback."),
    "play": (["playpause"], "Play/Pause", "Toggled playback."),
    "pause music": (["playpause"], "Play/Pause", "Toggled playback."),
    "resume": (["playpause"], "Play/Pause", "Toggled playback."),
    "next track": (["nexttrack"], "Next Track", "Next track."),
    "next song": (["nexttrack"], "Next Track", "Next song."),
    "skip song": (["nexttrack"], "Next Track", "Skipped song."),
    "previous track": (["prevtrack"], "Previous Track", "Previous track."),
    "previous song": (["prevtrack"], "Previous Track", "Previous song."),
}

_PREFIX_FILLER_RE = re.compile(
    r"^(?:hey\s+zcursor[\s,]+|zcursor[\s,]+|hey\s+skydive[\s,]+|skydive[\s,]+|and\s+also\s+|then\s+also\s+|also\s+|please\s+|can\s+you\s+|could\s+you\s+|go\s+ahead\s+and\s+|just\s+)+",
    re.IGNORECASE,
)
_TYPE_RE = re.compile(r"^(?:type|write|enter\s+text|input)\s+(.+)$", re.IGNORECASE)
_TYPE_INTO_RE = re.compile(
    r"^(?:type|write|enter\s+text|input)\s+(.+?)\s+(?:in|into|on|inside|at)\s+(?:the\s+|my\s+|a\s+)?(.+)$",
    re.IGNORECASE,
)
_UI_TARGET_NOUNS_RE = re.compile(
    r"\b(?:bar|box|field|input|chat|search|editor|terminal|window|tab|url|address|notepad|message|comment|form|email|subject|title|document|doc|cell|prompt)\b",
    re.IGNORECASE,
)
_OPEN_RE = re.compile(r"^(?:open|launch|start|run)\s+(.+)$", re.IGNORECASE)
_GOTO_RE = re.compile(r"^(?:go\s+to|visit|navigate\s+to|browse\s+to)\s+(.+)$", re.IGNORECASE)
_SEARCH_RE = re.compile(r"^(?:search(?:\s+for|\s+google\s+for)?|google|look\s+up)\s+(.+)$", re.IGNORECASE)
_YT_SEARCH_RE = re.compile(r"^(?:search\s+youtube\s+for|youtube\s+search|play\s+on\s+youtube)\s+(.+)$", re.IGNORECASE)
_SCROLL_RE = re.compile(
    r"^scroll\s+(up|down)(?:\s+(a\s+lot|more|far|all\s+the\s+way|slightly|a\s+little))?$",
    re.IGNORECASE,
)
_DOMAIN_RE = re.compile(r"^(?:https?://)?([a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/\S*)?)$", re.IGNORECASE)


def _clean_clause(raw: str) -> str:
    s = raw.strip().rstrip(".!?").strip()
    s = _PREFIX_FILLER_RE.sub("", s).strip()
    return s


def _match_single_clause(clause: str) -> ReflexAction | None:
    s = _clean_clause(clause)
    if not s:
        return None
    low = s.lower()

    # 1. Direct hotkey / media / window command
    if low in HOTKEY_PHRASES:
        keys, label, spoken = HOTKEY_PHRASES[low]
        return ReflexAction(kind="press_keys", payload={"keys": keys}, label=label, spoken=spoken)

    # 2. Direct scroll
    m = _SCROLL_RE.match(s)
    if m:
        direction = m.group(1).lower()
        mod = (m.group(2) or "").lower()
        mag = 9 if any(k in mod for k in ("lot", "far", "way")) else (2 if any(k in mod for k in ("slight", "little")) else 5)
        delta = mag if direction == "down" else -mag
        return ReflexAction(
            kind="scroll",
            payload={"delta_y": delta},
            label=f"Scroll {direction}",
            spoken=f"Scrolled {direction}.",
        )

    # 3. Direct type text ("type hi", "type hello world and press enter")
    # Note: "type X in <app>" and "type X in <ui box>" are handled in match_instant_reflex
    # so apps are launched+focused first and visual targets fall through to the Vision LLM.
    m = _TYPE_RE.match(s)
    if m:
        body = m.group(1).strip()
        press_enter = False
        for suffix in (" and press enter", " and hit enter", " then enter", " and enter"):
            if body.lower().endswith(suffix):
                body = body[: -len(suffix)].strip()
                press_enter = True
                break
        if (body.startswith('"') and body.endswith('"')) or (body.startswith("'") and body.endswith("'")):
            body = body[1:-1]
        if body:
            return ReflexAction(
                kind="type_text",
                payload={"text": body, "enter": press_enter},
                label=f'Type "{body[:28]}"',
                spoken="Typed it.",
            )

    # 4. YouTube search
    m = _YT_SEARCH_RE.match(s)
    if m:
        q = m.group(1).strip()
        if q:
            url = "https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(q)
            return ReflexAction(kind="open_url", payload={"url": url}, label=f"YouTube: {q[:26]}", spoken=f"Searching YouTube for {q}.")

    # 5. Web search
    m = _SEARCH_RE.match(s)
    if m:
        q = m.group(1).strip()
        if q:
            url = "https://www.google.com/search?q=" + urllib.parse.quote_plus(q)
            return ReflexAction(kind="open_url", payload={"url": url}, label=f"Search: {q[:28]}", spoken=f"Searching for {q}.")

    # 6. Go to URL / site
    m = _GOTO_RE.match(s)
    if m:
        target = m.group(1).strip().lower()
        if target in SITE_SHORTCUTS:
            url, label = SITE_SHORTCUTS[target]
            return ReflexAction(kind="open_url", payload={"url": url}, label=f"Open {label}", spoken=f"Opening {label}.")
        dm = _DOMAIN_RE.match(target)
        if dm:
            dom = dm.group(1)
            url = target if target.startswith(("http://", "https://")) else f"https://{dom}"
            return ReflexAction(kind="open_url", payload={"url": url}, label=f"Open {dom}", spoken=f"Opening {dom}.")

    # 7. Open / launch known desktop app or website
    m = _OPEN_RE.match(s)
    if m:
        target = m.group(1).strip().lower()
        # Strip leading articles ("open the notepad" -> "notepad")
        target = re.sub(r"^(?:the|my|a)\s+", "", target).strip()
        if target in APP_ALIASES:
            cmd, label = APP_ALIASES[target]
            return ReflexAction(kind="open_app", payload={"target": cmd, "name": label}, label=f"Open {label}", spoken=f"Opening {label}.")
        if target in SITE_SHORTCUTS:
            url, label = SITE_SHORTCUTS[target]
            return ReflexAction(kind="open_url", payload={"url": url}, label=f"Open {label}", spoken=f"Opening {label}.")
        dm = _DOMAIN_RE.match(target)
        if dm:
            dom = dm.group(1)
            url = target if target.startswith(("http://", "https://")) else f"https://{dom}"
            return ReflexAction(kind="open_url", payload={"url": url}, label=f"Open {dom}", spoken=f"Opening {dom}.")

    return None


def _match_type_into(cleaned: str) -> tuple[bool, list[ReflexAction] | None]:
    """Handle 'type X in <target>'.

    Returns (handled, actions):
    - If <target> matches a known app alias: (True, [open_app, focus_app, type_text]).
    - If <target> matches a UI input target noun (e.g. search bar, chat, box, email):
      (True, None) so the Vision LLM clicks the target to focus it first before typing.
    - Otherwise (e.g. 'type meet me in 5 minutes'): (False, None) so it types literally.
    """
    m = _TYPE_INTO_RE.match(cleaned)
    if not m:
        return False, None
    body = m.group(1).strip()
    target_raw = m.group(2).strip()
    press_enter = False
    for suffix in (" and press enter", " and hit enter", " then enter", " and enter"):
        if target_raw.lower().endswith(suffix):
            target_raw = target_raw[: -len(suffix)].strip()
            press_enter = True
            break
        if body.lower().endswith(suffix):
            body = body[: -len(suffix)].strip()
            press_enter = True
            break
    if (body.startswith('"') and body.endswith('"')) or (body.startswith("'") and body.endswith("'")):
        body = body[1:-1]
    target_low = re.sub(r"^(?:the|my|a)\s+", "", target_raw.lower()).strip()
    if not body or not target_low:
        return False, None
    if target_low in APP_ALIASES:
        cmd, label = APP_ALIASES[target_low]
        return True, [
            ReflexAction(kind="open_app", payload={"target": cmd, "name": label}, label=f"Open {label}", spoken=f"Opening {label}."),
            ReflexAction(kind="focus_app", payload={"name": label, "timeout_ms": 1400}, label="Focus app", spoken=""),
            ReflexAction(kind="type_text", payload={"text": body, "enter": press_enter}, label=f'Type "{body[:28]}"', spoken="Typed it."),
        ]
    if target_low in SITE_SHORTCUTS or _UI_TARGET_NOUNS_RE.search(target_low):
        # Defer to Vision LLM so it sees the screen, clicks the target to focus it, then types!
        return True, None
    return False, None


def match_instant_reflex(prompt: str) -> list[ReflexAction] | None:
    """Parse single or compound instant-reflex commands (e.g. 'open notepad and type hi').

    Returns a list of ReflexActions if the ENTIRE prompt is deterministically executable
    locally in <15ms; otherwise returns None so the Vision LLM (`agy`) handles it.
    """
    cleaned = _clean_clause(prompt)
    if not cleaned or len(cleaned) > 160:
        return None

    # Handle "type X in <app/target>" before generic single-clause type matching
    handled, into_actions = _match_type_into(cleaned)
    if handled:
        return into_actions

    # First try matching the whole prompt as a single command (protects "type cats and dogs")
    single = _match_single_clause(cleaned)
    if single is not None:
        return [single]

    # Try splitting compound commands on " and then " / " then " / " and "
    parts = re.split(r"\s+(?:and\s+then|then|and)\s+", cleaned, maxsplit=3, flags=re.IGNORECASE)
    if len(parts) < 2:
        return None

    actions: list[ReflexAction] = []
    for idx, part in enumerate(parts):
        part_clean = _clean_clause(part)
        handled_p, into_p = _match_type_into(part_clean)
        if handled_p:
            if into_p is None:
                return None
            actions.extend(into_p)
            continue
        act = _match_single_clause(part_clean)
        if act is None:
            return None
        if idx > 0 and actions[-1].kind in ("open_app", "open_url") and act.kind in ("type_text", "press_keys"):
            app_name = str(actions[-1].payload.get("name") or "")
            actions.append(
                ReflexAction(
                    kind="focus_app",
                    payload={"name": app_name, "timeout_ms": 1400},
                    label="Focus app",
                    spoken="",
                )
            )
        # Collapse redundant "open another tab / new tab / open chrome / open edge" + open_url
        # into opening the target URL directly in a fresh browser tab (no stray blank tab!).
        if actions and act.kind == "open_url":
            prev = actions[-1]
            prev_keys = prev.payload.get("keys") if prev.kind == "press_keys" else None
            prev_app = str(prev.payload.get("target") or "").lower() if prev.kind == "open_app" else ""
            if prev_keys == ["ctrl", "t"] or prev_app in ("chrome", "msedge", "firefox", "opera"):
                actions.pop()
        actions.append(act)
    return actions


def _launch_windows_app(target: str) -> None:
    """Launch a Windows executable, URI scheme, or PATH command with minimal latency."""
    if not IS_WINDOWS:
        return
    if ":" in target and not target.lower().endswith(".exe"):
        os.startfile(target)  # URI schemes like ms-settings:, spotify:, discord:
        return
    resolved = shutil.which(target) or target
    try:
        os.startfile(resolved)
    except OSError:
        subprocess.Popen(
            ["cmd", "/c", "start", "", resolved],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


async def execute_reflex_chain(
    actions: list[ReflexAction],
    *,
    ctrl: NativeInputController,
    overlay: NativeDesktopOverlay,
    screen_w: int,
    screen_h: int,
    own_input: bool,
) -> tuple[list[dict[str, Any]], str]:
    """Execute matched ReflexActions immediately and return (action_logs, spoken_summary)."""
    logs: list[dict[str, Any]] = []
    spoken_parts: list[str] = []
    prev_fg = ctrl.get_foreground_hwnd()

    for act in actions:
        t0 = time.perf_counter()
        if act.kind == "sleep":
            await asyncio.sleep(act.payload.get("ms", 250) / 1000.0)
            continue
        elif act.kind == "focus_app":
            hint = str(act.payload.get("name") or "")
            timeout_s = float(act.payload.get("timeout_ms", 1400)) / 1000.0
            await asyncio.to_thread(ctrl.wait_and_focus_new_window, prev_fg, hint, timeout_s)
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            logs.append({"name": act.kind, "label": act.label, "ms": ms})
            continue
        elif act.kind == "open_app":
            prev_fg = ctrl.get_foreground_hwnd()
            target = str(act.payload["target"])
            if not ctrl.dry_run:
                await asyncio.to_thread(_launch_windows_app, target)
            overlay.show_ai_keyboard(text=act.label)
        elif act.kind == "open_url":
            prev_fg = ctrl.get_foreground_hwnd()
            url = str(act.payload["url"])
            if not ctrl.dry_run:
                await asyncio.to_thread(webbrowser.open, url)
            overlay.show_ai_keyboard(text=act.label)
        elif act.kind == "type_text":
            txt = str(act.payload.get("text") or "")
            enter = bool(act.payload.get("enter", False))
            overlay.show_ai_keyboard(text=txt + (" ↵" if enter else ""))
            await asyncio.to_thread(ctrl.type_text, txt, enter)
        elif act.kind == "press_keys":
            keys = [str(k) for k in (act.payload.get("keys") or [])]
            overlay.show_ai_keyboard(keys=keys)
            await asyncio.to_thread(ctrl.press_keys, keys)
        elif act.kind == "scroll":
            dy = int(act.payload.get("delta_y", 5))
            cx, cy = ctrl.ai_x, ctrl.ai_y
            overlay.show_ai_cursor(cx, cy, screen_w, screen_h, click=False, label=act.label)
            await asyncio.to_thread(ctrl.scroll, cx, cy, dy, screen_w, screen_h, own_input)

        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        logs.append({"name": act.kind, "label": act.label, "ms": ms})
        if act.spoken:
            spoken_parts.append(act.spoken)

    summary = " ".join(spoken_parts).strip() or "Done."
    return logs, summary
