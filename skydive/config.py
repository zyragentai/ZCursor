"""Clean, fast runtime & model configuration for Skydive-Flash.

Defaults to **Antigravity (`agy`)** running **Gemini 4 Hydrogen (Low)**
(`gemini-4-hydrogen-low`) with zero API key needed, while supporting instant
switching to heavier models (`gemini-4-carbon`, `gemini-4-neon`, `gemini-helium`,
`claude-sonnet-5-5`, etc.) or direct Gemini REST API (`gemini_api`).
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

IS_FROZEN = bool(getattr(sys, "frozen", False))
ROOT_DIR = Path(__file__).resolve().parent.parent
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", ROOT_DIR))
APP_DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "ZCursor"
ENV_PATH = (APP_DATA_DIR / ".env") if IS_FROZEN else (ROOT_DIR / ".env")

ProviderType = Literal["agy", "gemini_api"]
ThinkingLevel = Literal["LOW", "MEDIUM", "HIGH", "XHIGH"]
SpeedPreset = Literal["fastest", "balanced"]
AgentMode = Literal["guide", "act"]


@dataclass(frozen=True, slots=True)
class ModelPreset:
    id: str
    label: str
    default_thinking: ThinkingLevel
    supports_thinking_level: bool = True
    notes: str = ""


# Declarative model registry — Gemini Helium (Low) is default for best speed + accuracy.
MODEL_PRESETS: tuple[ModelPreset, ...] = (
    ModelPreset(
        id="gemini-helium",
        label="Gemini Helium",
        default_thinking="LOW",
        supports_thinking_level=True,
        notes="Default. Fastest & sharper than Hydrogen (`gemini-helium-low`; auto-escalates deep tasks to Medium).",
    ),
    ModelPreset(
        id="gemini-4-hydrogen",
        label="Gemini 4 Hydrogen",
        default_thinking="LOW",
        supports_thinking_level=True,
        notes="Lightweight fast fallback model (`gemini-4-hydrogen-low`).",
    ),
    ModelPreset(
        id="gemini-4-carbon",
        label="Gemini 4 Carbon",
        default_thinking="LOW",
        supports_thinking_level=True,
        notes="Heavier reasoning model for harder multi-app tasks.",
    ),
    ModelPreset(
        id="gemini-4-neon",
        label="Gemini 4 Neon",
        default_thinking="LOW",
        supports_thinking_level=True,
        notes="Flagship intelligence when accuracy beats speed.",
    ),
    ModelPreset(
        id="gemini-3.5-flash",
        label="Gemini 3.5 Flash",
        default_thinking="LOW",
        supports_thinking_level=True,
        notes="Direct Gemini REST API fallback tier.",
    ),
)

THINKING_LEVELS: tuple[ThinkingLevel, ...] = ("LOW", "MEDIUM", "HIGH", "XHIGH")


@dataclass(frozen=True, slots=True)
class SpeedProfile:
    name: SpeedPreset
    max_width: int
    max_height: int
    jpeg_quality: int
    media_resolution: str
    capture_fps: float
    preview_fps: float
    cursor_glide_ms: int
    post_action_settle_ms: int
    max_history_images: int


SPEED_PROFILES: dict[SpeedPreset, SpeedProfile] = {
    "fastest": SpeedProfile(
        name="fastest",
        max_width=720,
        max_height=450,
        jpeg_quality=46,
        media_resolution="MEDIA_RESOLUTION_LOW",
        capture_fps=4.0,
        preview_fps=3.0,
        cursor_glide_ms=0,
        post_action_settle_ms=35,
        max_history_images=2,
    ),
    "balanced": SpeedProfile(
        name="balanced",
        max_width=1080,
        max_height=675,
        jpeg_quality=66,
        media_resolution="MEDIA_RESOLUTION_MEDIUM",
        capture_fps=2.5,
        preview_fps=2.5,
        cursor_glide_ms=65,
        post_action_settle_ms=120,
        max_history_images=3,
    ),
}


def has_agy_cli() -> bool:
    return bool(shutil.which("agy") or shutil.which("agy.exe"))


def _read_dotenv_single(path: Path) -> None:
    if not path.is_file():
        return
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


def load_dotenv_file(path: Path = ENV_PATH) -> None:
    """Zero-dependency .env loader (does not overwrite existing env vars)."""
    _read_dotenv_single(path)
    if IS_FROZEN:
        # Also support a portable .env placed right next to ZCursor.exe
        exe_env = Path(sys.executable).resolve().parent / ".env"
        if exe_env != path:
            _read_dotenv_single(exe_env)


def save_env_key(name: str, value: str, path: Path = ENV_PATH) -> None:
    """Persist a KEY=VALUE pair to local .env without clobbering other entries."""
    lines: list[str] = []
    replaced = False
    prefix = f"{name}="
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        for raw in path.read_text(encoding="utf-8").splitlines():
            if raw.strip().startswith(prefix):
                lines.append(f"{name}={value}")
                replaced = True
            else:
                lines.append(raw)
    if not replaced:
        lines.append(f"{name}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def save_api_key_to_dotenv(api_key: str, path: Path = ENV_PATH) -> None:
    """Persist GEMINI_API_KEY to local .env without clobbering other entries."""
    save_env_key("GEMINI_API_KEY", api_key, path)


@dataclass(slots=True)
class RuntimeConfig:
    provider: ProviderType = "agy"
    api_key: str = ""
    groq_api_key: str = ""
    groq_whisper_model: str = "whisper-large-v3"
    api_base: str = "https://generativelanguage.googleapis.com/v1beta"
    model: str = "gemini-helium"
    thinking_level: ThinkingLevel = "LOW"
    auto_escalate_deep: bool = True
    speed: SpeedPreset = "fastest"
    mode: AgentMode = "guide"
    host: str = "127.0.0.1"
    port: int = 8765
    max_steps: int = 20
    temperature: float = 0.2
    confirm_sensitive: bool = True
    native_overlay: bool = False
    own_input: bool = True
    always_on_top: bool = True
    tts_enabled: bool = True
    live_voice: bool = False
    demo_mode: bool = False
    monitor_index: int = 1
    agy_available: bool = field(default_factory=has_agy_cli)
    custom_models: list[str] = field(default_factory=list)

    @property
    def speed_profile(self) -> SpeedProfile:
        return SPEED_PROFILES[self.speed]

    @property
    def has_api_key(self) -> bool:
        return bool(self.api_key and self.api_key.strip())

    @property
    def has_groq_key(self) -> bool:
        return bool(self.groq_api_key and self.groq_api_key.strip())

    @property
    def effective_demo(self) -> bool:
        if self.demo_mode:
            return True
        if self.provider == "agy":
            return not self.agy_available
        return not self.has_api_key

    def to_public_dict(self) -> dict:
        return {
            "provider": self.provider,
            "agy_available": self.agy_available,
            "model": self.model,
            "thinking_level": self.thinking_level,
            "auto_escalate_deep": self.auto_escalate_deep,
            "speed": self.speed,
            "mode": self.mode,
            "max_steps": self.max_steps,
            "confirm_sensitive": self.confirm_sensitive,
            "native_overlay": self.native_overlay,
            "own_input": self.own_input,
            "always_on_top": self.always_on_top,
            "tts_enabled": self.tts_enabled,
            "live_voice": self.live_voice,
            "has_groq_key": self.has_groq_key,
            "groq_whisper_model": self.groq_whisper_model,
            "demo_mode": self.effective_demo,
            "has_api_key": self.has_api_key,
            "monitor_index": self.monitor_index,
            "models": [
                {
                    "id": m.id,
                    "label": m.label,
                    "default_thinking": m.default_thinking,
                    "notes": m.notes,
                }
                for m in MODEL_PRESETS
            ],
            "thinking_levels": list(THINKING_LEVELS),
        }

    @classmethod
    def from_env(cls) -> "RuntimeConfig":
        load_dotenv_file()
        agy_ok = has_agy_cli()
        api_key = (
            os.environ.get("GEMINI_API_KEY")
            or os.environ.get("GOOGLE_API_KEY")
            or os.environ.get("GOOGLE_GENAI_API_KEY")
            or ""
        ).strip()
        groq_api_key = os.environ.get("GROQ_API_KEY", "").strip()

        raw_prov = os.environ.get("SKYDIVE_PROVIDER", "").strip().lower()
        if raw_prov in ("agy", "gemini_api"):
            provider: ProviderType = raw_prov  # type: ignore[assignment]
        else:
            provider = "agy" if agy_ok else "gemini_api"

        model = os.environ.get("SKYDIVE_MODEL", "gemini-helium").strip() or "gemini-helium"
        raw_think = os.environ.get("SKYDIVE_THINKING_LEVEL", "LOW").strip().upper()
        thinking: ThinkingLevel = raw_think if raw_think in THINKING_LEVELS else "LOW"  # type: ignore[assignment]
        raw_speed = os.environ.get("SKYDIVE_SPEED", "fastest").strip().lower()
        speed: SpeedPreset = "balanced" if raw_speed == "balanced" else "fastest"
        raw_mode = os.environ.get("SKYDIVE_MODE", "act").strip().lower()
        mode: AgentMode = "guide" if raw_mode == "guide" else "act"
        port = int(os.environ.get("SKYDIVE_PORT", "8765"))
        demo = os.environ.get("SKYDIVE_DEMO", "").strip().lower() in ("1", "true", "yes")
        return cls(
            provider=provider,
            api_key=api_key,
            groq_api_key=groq_api_key,
            live_voice=bool(groq_api_key) and not demo,
            model=model,
            thinking_level=thinking,
            speed=speed,
            mode=mode,
            port=port,
            demo_mode=demo,
            agy_available=agy_ok,
        )
