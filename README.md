# ZCursor

Ultra-fast, always-on-top floating Windows desktop AI co-pilot powered by **Antigravity (`agy acp --stdio`)**, **Gemini Helium (Low)** (with automatic escalation to **Medium** for deep/hard tasks), **Groq Whisper Large v3** live voice, and a dynamic click-through `Form.Region` Edge WebView2 companion UI.

## Features
- **Instant Local Reflexes (`< 30 ms`)**: Everyday commands (`open notepad`, `type hi`, `open another tab and search for a good gaming laptop under 80k`, `scroll down`, `copy`/`paste`, media keys) execute locally with zero LLM round-trip.
- **Focus-First Typing**: Always focuses the target app/window before sending keystrokes, waits for freshly launched apps (`focus_app`), and routes visual targets (`"type hello in the search bar"`) to the Vision LLM so it clicks the input first.
- **Gemini Helium Low + Smart Escalation**: Default `gemini-helium-low` for lowest latency; automatically warns and escalates deep/complex tasks to `gemini-helium-medium`, then reverts back to Low.
- **Live Voice + Talk While Working**: Always-on Web Mic capturing **16 kHz mono PCM WAV with 400 ms pre-roll** and adaptive pause (`480 ms` short / `820 ms` multi-clause) sent to **Groq `whisper-large-v3`** (with automatic `whisper-large-v3-turbo` fallback). Chat or queue follow-up commands while ZCursor is executing a task without interrupting it.
- **Native Click-Through Companion**: Dynamic Win32 `Form.Region` clips the floating companion to the exact logo and pill shapes — transparent & click-through everywhere outside, 100% clickable/draggable inside.
- **Own Cursor & Safety Gates**: Single-syscall Win32 `SendInput` save → click/scroll → restore (`own_input=True`), global **`Esc × 2`** kill switch, and confirmation cards for sensitive actions.

## Install (Windows)
Download **`ZCursor-Setup.msi`** (per-user installer with Start Menu + Desktop shortcuts) or standalone **`ZCursor.exe`** from GitHub Releases.

> **Optional API Keys:** Zero API key is needed when [Antigravity CLI](https://antigravity.google) (`agy`) is installed and signed in. For live Groq Whisper voice or direct Gemini REST mode, copy `.env.example` to `%LOCALAPPDATA%\ZCursor\.env` (or next to `ZCursor.exe`) and set `GROQ_API_KEY` / `GEMINI_API_KEY`.

## Run from Source
```powershell
git clone https://github.com/zyragentai/ZCursor.git
cd ZCursor
pip install -r requirements.txt
copy .env.example .env
python run.py
```
Or double-click **`ZCursor.pyw`** / **`ZCursor.bat`** for a zero-console floating launch.

### Launch Options
- `python run.py` — Always-on-top floating ZCursor companion (top-center)
- `python run.py --cockpit` — Full Studio Cockpit window (live mirrored screen + telemetry + settings)
- `python run.py --web --open` — Server-only browser mode (`http://127.0.0.1:8765`)

### Hotkeys
- **`Alt + Space`** *(global)* — Show / hide ZCursor from any Windows app
- **`Esc × 2`** *(global)* — Stop current task & clear queue
- **`Ctrl + D`** — Toggle live voice
- **`Ctrl + K`** — Toggle quick command & settings drawer

## Build `.exe` & `.msi`
Requires Python 3.10+, PyInstaller, and WiX Toolset (`dotnet tool install --global wix --version 5.0.2`):
```powershell
powershell -ExecutionPolicy Bypass -File scripts/build_release.ps1
```
Outputs `dist/ZCursor.exe` and `dist/ZCursor-Setup.msi`.

## Configuration (Environment Variables)
- `GROQ_API_KEY` — Enables Groq `whisper-large-v3` live voice
- `GEMINI_API_KEY` — Enables direct Gemini REST API mode
- `SKYDIVE_PROVIDER` (`agy` | `gemini_api`)
- `SKYDIVE_MODEL` (default: `gemini-helium`)
- `SKYDIVE_THINKING_LEVEL` (`LOW` | `MEDIUM` | `HIGH` | `XHIGH`, default: `LOW`)
- `SKYDIVE_SPEED` (`fastest` | `balanced`, default: `fastest`)
- `SKYDIVE_MODE` (`act` | `guide`, default: `act`)
- `SKYDIVE_PORT` (default: `8765`)

## License
MIT — see [LICENSE](LICENSE).
