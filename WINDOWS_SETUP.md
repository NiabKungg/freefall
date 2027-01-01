# Freefall — Windows Drive + Thai/English Voice Edition

Custom Windows 11 fork of [walidboulanouar/freefall](https://github.com/walidboulanouar/freefall) (`v0.6.0`, MIT License) adding full Windows Drive mode, click-through 60 FPS audio-reactive HUD overlay, local GPU Thai/English voice control (Hex `Qwen3-ASR-1.7B`), Gemini Free Tier 10-model Auto-Fallback, and a dark-themed Settings & Control Center UI.

## Key Features Added on Windows
- **Full Windows Drive Mode (`--mode drive --allow-drive`)**: Real mouse/keyboard control across any app, Unicode Thai typing, UWP/Microsoft Store app launching (`Get-StartApps`), `ms-settings:*` URI support, and UI Automation (`ax.elements`) with automatic center-click fallback.
- **Gemini Free Tier 10-Model Auto-Fallback (`provider = "gemini:auto"`)**: Automatically cascades through 10 separate-quota Free Tier models (`gemini-3.8-flash` → `3.7` → `3.6` → `3.5` → `3-flash-preview` → `3.5-flash-lite` → `3.1-flash-lite` → `2.5-flash-lite` → `gemma-4-31b-it` → `gemma-4-26b-a4b-it`) on `HTTP 429`, `HTTP 503`, or `Timeout > 15s`, with per-model cooldown tracking and live status display on both the HUD and Settings UI.
- **Local GPU Thai/English STT (`stt = "hex:qwen3_asr_1_7b"`)**: Uses locally installed [Hex](https://github.com/kitlangton/Hex) CLI (`Qwen3-ASR-1.7B`) with automatic Groq Whisper cloud fallback and optional Stage-2 AI transcript refinement.
- **3 Voice Modes & Smart Queue / Barge-In**: Push-to-Talk (`Alt`), Hands-Free (adaptive RMS VAD), and Live Mode; follow-up voice commands queue automatically while explicit stop/cancel words interrupt immediately.
- **Click-Through 60 FPS HUD & Settings Control Center**: Audio-reactive Dynamic Pill + bottom-left Thought Log card (100% click-through, OBS-capturable toggle, `Esc ×2` emergency stop), plus a local loopback Control Center UI (`freefall-settings.cmd`).

## Quick Setup (Windows 11)

### 1. Prerequisites
- Python 3.12 or 3.13
- Rust toolchain (`rustup` + MSVC build tools)
- *(Optional, recommended for unlimited local Thai/English STT)* [Hex](https://github.com/kitlangton/Hex) with `qwen3_asr_1_7b` downloaded

### 2. Install Python Brain & Build Windows Client
```powershell
python -m venv .venv
.\.venv\Scripts\pip install -e .

# Build the Windows client (using a short target path avoids Windows MAX_PATH issues)
$env:CARGO_TARGET_DIR = "C:\ft"
cargo build --release --manifest-path clients/Cargo.toml -p freefall-windows
```
*(Alternatively build to the default `clients\target\release\freefall-windows.exe` — `scripts\start-freefall-drive.ps1` auto-detects both locations or `$env:FREEFALL_CLIENT_EXE`.)*

### 3. Configure & Set API Keys
1. Copy `config.example.toml` to `%USERPROFILE%\.config\freefall\config.toml`.
2. **Never place API keys inside `config.toml`!** Set them in Windows User Environment (or via the **API Keys** tab in `freefall-settings.cmd`):
   ```powershell
   setx GEMINI_API_KEY "your-gemini-api-key"
   # Optional: for Stage-2 fast transcript refinement & cloud STT fallback
   setx GROQ_API_KEY "your-groq-api-key"
   ```

### 4. Launch
- **Settings & Control Center UI:** double-click `freefall-settings.cmd`
- **Voice Drive Mode directly:** run `start-freefall.cmd`
- **Emergency Stop:** press `Esc` twice at any time.

## License
MIT (inherited from upstream [walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)).
