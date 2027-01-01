"""Freefall Windows Settings & Control Center.

Loopback-only local web app (127.0.0.1:8785) opened in a clean borderless
Edge/Brave `--app` desktop window. Manages:
  - Start / Stop / Restart Freefall Drive
  - Voice & Input settings (PTT / Hands-Free / Live, hotkey, real Windows mic,
    STT primary/fallback, Stage-2 AI refine, barge-in, voice confirm, vocabulary)
  - Brain, Safety & Logging settings (`~/.config/freefall/config.toml` + `launcher.json`)
  - API Key status & secure save to Windows User Environment (never echoes key values)
  - Live tail of the latest client and brain logs
"""

from __future__ import annotations

import argparse
import ctypes
import glob
import json
import os
import subprocess
import sys
import threading
import time
import tomllib
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path.home() / ".config" / "freefall"
CONFIG_TOML = CONFIG_DIR / "config.toml"
LAUNCHER_JSON = CONFIG_DIR / "launcher.json"
GEMINI_STATUS_JSON = CONFIG_DIR / "gemini_status.json"
LOGS_DIR = REPO_ROOT / "logs"
DEFAULT_PORT = 8785

GEMINI_FREE_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3-flash-preview",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash-lite",
    "gemma-4-31b-it",
    "gemma-4-26b-a4b-it",
)

DEFAULT_LAUNCHER: dict[str, Any] = {
    "mode": "drive",
    "voice_mode": "ptt",  # "ptt" | "hands-free" | "live"
    "ptt_hotkey": "alt",
    "mic": "",  # "" = Auto (skip Bluetooth Hands-Free)
    "live_provider": "",
    "live_speak": False,
    "skip_local_stt": False,
    "show_overlay_in_capture": True,
}

KEY_SPECS = [
    ("GEMINI_API_KEY", "Google Gemini Free Tier (10-Model Auto-Fallback / Live / STT)"),
    ("OPENAI_COMPATIBLE_API_KEY", "OpenCode Go / OpenAI-Compatible (DeepSeek)"),
    ("GROQ_API_KEY", "Groq (Whisper Fallback + Qwen3 Refine)"),
    ("OPENAI_API_KEY", "OpenAI (OpenAI Realtime / Whisper)"),
]


def list_windows_microphones() -> list[str]:
    if sys.platform != "win32":
        return []
    try:
        winmm = ctypes.windll.winmm

        class WAVEINCAPSW(ctypes.Structure):
            _fields_ = [
                ("wMid", ctypes.c_uint16),
                ("wPid", ctypes.c_uint16),
                ("vDriverVersion", ctypes.c_uint32),
                ("szPname", ctypes.c_wchar * 32),
                ("dwFormats", ctypes.c_uint32),
                ("wChannels", ctypes.c_uint16),
                ("wReserved1", ctypes.c_uint16),
            ]

        count = winmm.waveInGetNumDevs()
        mics: list[str] = []
        for idx in range(count):
            caps = WAVEINCAPSW()
            if winmm.waveInGetDevCapsW(idx, ctypes.byref(caps), ctypes.sizeof(caps)) == 0:
                name = caps.szPname.strip()
                if name:
                    mics.append(name)
        return mics
    except Exception:
        return []


def read_windows_user_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if val:
        return val
    if sys.platform != "win32":
        return ""
    import winreg

    for root, subkey in (
        (winreg.HKEY_CURRENT_USER, "Environment"),
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
    ):
        try:
            with winreg.OpenKey(root, subkey) as k:
                v, _ = winreg.QueryValueEx(k, name)
                if isinstance(v, str) and v.strip():
                    return v.strip()
        except OSError:
            continue
    return ""


def set_windows_user_env(name: str, value: str) -> None:
    if name not in {k for k, _ in KEY_SPECS}:
        raise ValueError(f"Unsupported key variable: {name}")
    cleaned = value.strip()
    if sys.platform == "win32":
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as k:
            if cleaned:
                winreg.SetValueEx(k, name, 0, winreg.REG_SZ, cleaned)
            else:
                try:
                    winreg.DeleteValue(k, name)
                except FileNotFoundError:
                    pass
        # Broadcast environment change so newly spawned shells/apps see it immediately.
        try:
            ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 1000, None)
        except Exception:
            pass
    if cleaned:
        os.environ[name] = cleaned
    else:
        os.environ.pop(name, None)


def load_toml_raw() -> dict[str, Any]:
    if not CONFIG_TOML.is_file():
        return {}
    try:
        return tomllib.loads(CONFIG_TOML.read_text(encoding="utf-8"))
    except Exception:
        return {}


def load_launcher_cfg() -> dict[str, Any]:
    out = dict(DEFAULT_LAUNCHER)
    if LAUNCHER_JSON.is_file():
        try:
            data = json.loads(LAUNCHER_JSON.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k in DEFAULT_LAUNCHER:
                    if k in data:
                        out[k] = data[k]
        except Exception:
            pass
    return out


def _toml_str(val: str) -> str:
    return json.dumps(val, ensure_ascii=False)


def _toml_bool(val: bool) -> str:
    return "true" if val else "false"


def save_configs(brain_updates: dict[str, Any], launcher_updates: dict[str, Any]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

    # Merge launcher.json
    launcher = load_launcher_cfg()
    if "mode" in launcher_updates and launcher_updates["mode"] in ("drive", "dry-run", "guide", "background"):
        launcher["mode"] = launcher_updates["mode"]
    if "voice_mode" in launcher_updates and launcher_updates["voice_mode"] in ("ptt", "hands-free", "live"):
        launcher["voice_mode"] = launcher_updates["voice_mode"]
    if "ptt_hotkey" in launcher_updates and isinstance(launcher_updates["ptt_hotkey"], str):
        hk = launcher_updates["ptt_hotkey"].strip().lower()
        if hk:
            launcher["ptt_hotkey"] = hk
    if "mic" in launcher_updates and isinstance(launcher_updates["mic"], str):
        launcher["mic"] = launcher_updates["mic"].strip()
    if "live_provider" in launcher_updates and isinstance(launcher_updates["live_provider"], str):
        launcher["live_provider"] = launcher_updates["live_provider"].strip()
    if "live_speak" in launcher_updates:
        launcher["live_speak"] = bool(launcher_updates["live_speak"])
    if "skip_local_stt" in launcher_updates:
        launcher["skip_local_stt"] = bool(launcher_updates["skip_local_stt"])
    if "show_overlay_in_capture" in launcher_updates:
        launcher["show_overlay_in_capture"] = bool(launcher_updates["show_overlay_in_capture"])

    # Merge config.toml
    cur = load_toml_raw()
    str_keys = (
        "provider",
        "decider",
        "gate_profile",
        "reasoning_effort",
        "stt",
        "stt_fallback",
        "stt_language",
        "stt_prompt",
        "stt_refine_model",
        "stt_early",
        "live_provider",
        "runs_dir",
    )
    bool_keys = (
        "verify_done",
        "drive_allowed",
        "confirmations",
        "windows_drive_trust_return",
        "stt_refine",
        "stt_barge_in",
        "stt_confirm",
        "log_sessions",
    )
    for k in str_keys:
        if k in brain_updates and isinstance(brain_updates[k], str):
            cur[k] = brain_updates[k].strip()
    for k in bool_keys:
        if k in brain_updates:
            cur[k] = bool(brain_updates[k])
    if "max_turns" in brain_updates:
        try:
            mt = int(brain_updates["max_turns"])
            if 0 <= mt <= 200:
                cur["max_turns"] = mt
        except (TypeError, ValueError):
            pass

    base_urls = dict(cur.get("base_urls") or {})
    base_urls.setdefault("openai-compatible", "https://opencode.ai/zen/go/v1")
    base_urls.setdefault("whisper-local", "http://127.0.0.1:8178/v1")
    base_urls.setdefault("groq", "https://api.groq.com/openai/v1")

    lines = [
        "# Freefall Windows Drive + Thai Voice Configuration",
        "# Managed by Freefall Settings UI. Never place API keys in this file.",
        "",
        f"provider = {_toml_str(cur.get('provider', 'openai-compatible:deepseek-v4.1-flash'))}",
        f"decider = {_toml_str(cur.get('decider', 'local'))}",
        f"verify_done = {_toml_bool(bool(cur.get('verify_done', False)))}",
        f"drive_allowed = {_toml_bool(bool(cur.get('drive_allowed', True)))}",
        f"confirmations = {_toml_bool(bool(cur.get('confirmations', False)))}",
        f"gate_profile = {_toml_str(cur.get('gate_profile', 'floor'))}",
        f"windows_drive_trust_return = {_toml_bool(bool(cur.get('windows_drive_trust_return', True)))}",
        f"reasoning_effort = {_toml_str(cur.get('reasoning_effort', 'none'))}",
        f"max_turns = {int(cur.get('max_turns', 25))}",
        "",
        "# Speech-to-text & Stage-2 AI Refine",
        f"stt = {_toml_str(cur.get('stt', 'hex:qwen3_asr_1_7b'))}",
        f"stt_fallback = {_toml_str(cur.get('stt_fallback', 'groq:whisper-large-v3-turbo, groq:whisper-large-v3'))}",
        f"stt_language = {_toml_str(cur.get('stt_language', 'th'))}",
        f"stt_prompt = {_toml_str(cur.get('stt_prompt', ''))}",
        f"stt_refine = {_toml_bool(bool(cur.get('stt_refine', True)))}",
        f"stt_refine_model = {_toml_str(cur.get('stt_refine_model', 'groq:qwen/qwen3.8-27b'))}",
        f"stt_barge_in = {_toml_bool(bool(cur.get('stt_barge_in', True)))}",
        f"stt_confirm = {_toml_bool(bool(cur.get('stt_confirm', False)))}",
        f"stt_early = {_toml_str(cur.get('stt_early', 'off'))}",
    ]
    if cur.get("live_provider"):
        lines.append(f"live_provider = {_toml_str(cur['live_provider'])}")
    lines.extend(
        [
            "",
            "# Session Logging",
            f"log_sessions = {_toml_bool(bool(cur.get('log_sessions', True)))}",
            f"runs_dir = {_toml_str(cur.get('runs_dir', str(LOGS_DIR / 'sessions')))}",
            "",
            "[base_urls]",
        ]
    )
    for k, v in base_urls.items():
        if isinstance(v, str) and v.strip():
            lines.append(f"{k} = {_toml_str(v.strip())}")

    rendered = "\n".join(lines) + "\n"
    # Validate TOML syntax + Freefall Config schema before committing to disk.
    tomllib.loads(rendered)
    tmp_toml = CONFIG_TOML.with_suffix(".toml.tmp")
    tmp_toml.write_text(rendered, encoding="utf-8")
    try:
        sys.path.insert(0, str(REPO_ROOT / "src"))
        from freefall.config import load_config

        load_config(path=tmp_toml)
    except Exception:
        tmp_toml.unlink(missing_ok=True)
        raise
    tmp_toml.replace(CONFIG_TOML)

    tmp_json = LAUNCHER_JSON.with_suffix(".json.tmp")
    tmp_json.write_text(json.dumps(launcher, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_json.replace(LAUNCHER_JSON)


def _powershell_json(cmd: str) -> Any:
    try:
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", cmd],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = r.stdout.strip()
        return json.loads(out) if out else []
    except Exception:
        return []


def _gemini_chain_for(provider_spec: str) -> tuple[bool, str, list[str]]:
    spec = (provider_spec or "").strip()
    vendor, _, rest = spec.partition(":")
    if vendor.lower() not in ("gemini", "google"):
        return (False, spec, [])
    model = rest.strip().removeprefix("models/") or "auto"
    if model.lower() in ("auto", "free", "free-auto"):
        return (True, "auto", list(GEMINI_FREE_FALLBACK_MODELS))
    if model in GEMINI_FREE_FALLBACK_MODELS:
        idx = GEMINI_FREE_FALLBACK_MODELS.index(model)
        return (True, model, list(GEMINI_FREE_FALLBACK_MODELS[idx:]))
    return (True, model, [model])


def read_gemini_status(provider_spec: str | None = None) -> dict[str, Any]:
    raw_cfg = load_toml_raw()
    spec = provider_spec if provider_spec is not None else str(raw_cfg.get("provider") or "gemini:auto")
    is_gemini, cfg_model, chain = _gemini_chain_for(spec)
    now = time.time()
    primary = chain[0] if chain else GEMINI_FREE_FALLBACK_MODELS[0]

    saved: dict[str, Any] = {}
    if GEMINI_STATUS_JSON.is_file():
        try:
            loaded = json.loads(GEMINI_STATUS_JSON.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                saved = loaded
        except Exception:
            saved = {}

    saved_by_id: dict[str, dict[str, Any]] = {}
    for entry in saved.get("models") or []:
        if isinstance(entry, dict) and entry.get("id"):
            saved_by_id[str(entry["id"])] = entry

    active_model = str(saved.get("active_model") or "")
    if not active_model or (chain and active_model not in chain):
        active_model = primary

    models_out = []
    for idx, m in enumerate(GEMINI_FREE_FALLBACK_MODELS, start=1):
        prev = saved_by_id.get(m, {})
        cd_until = float(prev.get("cooldown_until") or 0.0)
        in_chain = (m in chain) if is_gemini else True
        if is_gemini and m == active_model:
            state = "active"
            reason = "กำลังใช้งาน"
            remaining_s = 0
        elif cd_until > now and str(prev.get("state") or "").startswith("cooldown_"):
            state = str(prev["state"])
            reason = str(prev.get("reason") or "พักชั่วคราว")
            remaining_s = max(1, int(round(cd_until - now)))
        elif not in_chain:
            state = "skipped"
            reason = "ข้าม (ตั้งเริ่มที่ตัวล่างกว่า)"
            remaining_s = 0
        else:
            state = "ready"
            reason = "พร้อมสำรอง"
            remaining_s = 0
        models_out.append(
            {
                "id": m,
                "rank": idx,
                "state": state,
                "reason": reason,
                "remaining_s": remaining_s,
                "in_chain": in_chain,
            }
        )

    active_rank = (
        GEMINI_FREE_FALLBACK_MODELS.index(active_model) + 1
        if active_model in GEMINI_FREE_FALLBACK_MODELS
        else 1
    )
    events = [e for e in (saved.get("events") or []) if isinstance(e, dict)][:10]
    return {
        "enabled": is_gemini,
        "provider_spec": spec,
        "configured_model": cfg_model,
        "primary_model": primary,
        "active_model": active_model if is_gemini else spec,
        "active_rank": active_rank,
        "total_models": len(GEMINI_FREE_FALLBACK_MODELS),
        "fallback_active": is_gemini and len(chain) > 1 and active_model != primary,
        "models": models_out,
        "events": events,
        "updated_at": float(saved.get("updated_at") or now),
    }


def reset_gemini_status() -> dict[str, Any]:
    try:
        GEMINI_STATUS_JSON.unlink(missing_ok=True)
    except OSError:
        pass
    return read_gemini_status()


def runtime_status() -> dict[str, Any]:
    ps = (
        "$items = @();"
        "Get-CimInstance Win32_Process | Where-Object { "
        "$_.Name -eq 'freefall-windows.exe' -or "
        "($_.Name -eq 'python.exe' -and ($_.CommandLine -match 'freefall.*serve' -or $_.CommandLine -match 'whisper_local_server\\.py')) "
        "} | ForEach-Object { $items += @{ pid = $_.ProcessId; name = $_.Name; cmd = $_.CommandLine } };"
        "ConvertTo-Json -InputObject $items -Compress"
    )
    procs = _powershell_json(ps)
    if isinstance(procs, dict):
        procs = [procs]
    client_pids = [p["pid"] for p in procs if p.get("name") == "freefall-windows.exe"]
    brain_pids = [p["pid"] for p in procs if "serve" in (p.get("cmd") or "")]
    whisper_pids = [p["pid"] for p in procs if "whisper_local_server.py" in (p.get("cmd") or "")]
    active_cmd = next((p.get("cmd") or "" for p in procs if p.get("name") == "freefall-windows.exe"), "")
    active_mode = "stopped"
    if client_pids:
        if "--live" in active_cmd:
            active_mode = "live"
        elif "--hands-free" in active_cmd:
            active_mode = "hands-free"
        else:
            active_mode = "ptt"
    return {
        "running": bool(client_pids),
        "active_mode": active_mode,
        "client_pids": client_pids,
        "brain_pids": brain_pids,
        "whisper_pids": whisper_pids,
        "gemini_status": read_gemini_status(),
    }


def stop_freefall() -> dict[str, Any]:
    ps = (
        "Get-CimInstance Win32_Process | Where-Object { "
        "$_.Name -eq 'freefall-windows.exe' -or "
        "($_.Name -eq 'python.exe' -and ($_.CommandLine -match 'freefall.*serve' -or $_.CommandLine -match 'whisper_local_server\\.py')) "
        "} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", ps],
        capture_output=True,
        timeout=8,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    time.sleep(0.35)
    return runtime_status()


def start_freefall() -> dict[str, Any]:
    st = runtime_status()
    if st["running"]:
        return st
    script = str(REPO_ROOT / "scripts" / "start-freefall-drive.ps1")
    subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            script,
            "-Yes",
        ],
        cwd=str(REPO_ROOT),
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
    )
    for _ in range(18):
        time.sleep(0.35)
        st = runtime_status()
        if st["running"]:
            return st
    return runtime_status()


def read_latest_logs(max_lines: int = 45) -> dict[str, Any]:
    def tail_latest(pattern: str) -> tuple[str, str]:
        files = [
            f
            for f in sorted(glob.glob(str(LOGS_DIR / pattern)), key=os.path.getmtime, reverse=True)
            if not f.endswith(".out.log")
        ]
        if not files:
            return ("", "(ยังไม่มีไฟล์ log)")
        latest = Path(files[0])
        try:
            raw = latest.read_bytes()
            if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw[:40]:
                decoded = raw.decode("utf-16", errors="replace")
            else:
                decoded = raw.decode("utf-8", errors="replace")
            lines = decoded.splitlines()
            return (latest.name, "\n".join(lines[-max_lines:]))
        except Exception as exc:
            return (latest.name, f"(อ่าน log ไม่ได้: {exc})")

    c_name, c_text = tail_latest("client-*.log")
    b_name, b_text = tail_latest("brain-*.log")
    return {
        "logs_dir": str(LOGS_DIR),
        "client_file": c_name,
        "client_log": c_text,
        "brain_file": b_name,
        "brain_log": b_text,
    }


def build_state_payload() -> dict[str, Any]:
    raw = load_toml_raw()
    launcher = load_launcher_cfg()
    keys = [
        {"env": env_name, "label": label, "is_set": bool(read_windows_user_env(env_name))}
        for env_name, label in KEY_SPECS
    ]
    return {
        "brain": {
            "provider": raw.get("provider", "gemini:auto"),
            "decider": raw.get("decider", "local"),
            "verify_done": bool(raw.get("verify_done", False)),
            "drive_allowed": bool(raw.get("drive_allowed", True)),
            "confirmations": bool(raw.get("confirmations", False)),
            "gate_profile": raw.get("gate_profile", "floor"),
            "windows_drive_trust_return": bool(raw.get("windows_drive_trust_return", True)),
            "reasoning_effort": raw.get("reasoning_effort", "none"),
            "max_turns": int(raw.get("max_turns", 25)),
            "stt": raw.get("stt", "hex:qwen3_asr_1_7b"),
            "stt_fallback": raw.get("stt_fallback", "groq:whisper-large-v3-turbo, groq:whisper-large-v3"),
            "stt_language": raw.get("stt_language", "th"),
            "stt_prompt": raw.get("stt_prompt", ""),
            "stt_refine": bool(raw.get("stt_refine", True)),
            "stt_refine_model": raw.get("stt_refine_model", "groq:qwen/qwen3.8-27b"),
            "stt_barge_in": bool(raw.get("stt_barge_in", True)),
            "stt_confirm": bool(raw.get("stt_confirm", False)),
            "stt_early": raw.get("stt_early", "off"),
            "live_provider": raw.get("live_provider", "gemini-live:gemini-live-1"),
            "log_sessions": bool(raw.get("log_sessions", True)),
            "runs_dir": raw.get("runs_dir", str(LOGS_DIR / "sessions")),
        },
        "launcher": launcher,
        "microphones": list_windows_microphones(),
        "keys": keys,
        "runtime": runtime_status(),
        "gemini_status": read_gemini_status(raw.get("provider", "gemini:auto")),
    }


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="th">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Freefall Settings & Control Center</title>
<style>
  :root {
    --bg: #0b0e14;
    --card: #131823;
    --card-2: #181f2e;
    --border: rgba(255, 255, 255, 0.08);
    --text: #f1f5f9;
    --muted: #94a3b8;
    --blue: #3b82f6;
    --blue-glow: rgba(59, 130, 246, 0.35);
    --green: #10b981;
    --red: #ef4444;
    --amber: #f59e0b;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
    background: radial-gradient(circle at top center, #142038 0%, var(--bg) 52%);
    color: var(--text);
    min-height: 100vh;
    padding-bottom: 84px;
  }
  .shell {
    max-width: 920px;
    margin: 0 auto;
    padding: 20px 22px 24px;
  }
  .hero {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    background: rgba(19, 24, 35, 0.88);
    border: 1px solid var(--border);
    border-radius: 20px;
    padding: 16px 20px;
    backdrop-filter: blur(12px);
    margin-bottom: 18px;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 14px;
  }
  .orb {
    width: 42px;
    height: 42px;
    border-radius: 50%;
    background: radial-gradient(circle at 35% 30%, #93c5fd, #2563eb 65%, #1d4ed8);
    box-shadow: 0 0 22px var(--blue-glow);
    flex-shrink: 0;
  }
  .brand h1 {
    margin: 0;
    font-size: 18px;
    font-weight: 700;
    letter-spacing: -0.01em;
  }
  .status-line {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-top: 4px;
    font-size: 13px;
    color: var(--muted);
  }
  .dot {
    width: 9px;
    height: 9px;
    border-radius: 50%;
    background: #64748b;
  }
  .dot.on {
    background: var(--green);
    box-shadow: 0 0 10px rgba(16, 185, 129, 0.7);
  }
  .hero-actions {
    display: flex;
    align-items: center;
    gap: 10px;
  }
  button {
    font-family: inherit;
    border: none;
    border-radius: 11px;
    padding: 9px 16px;
    font-size: 13.5px;
    font-weight: 600;
    cursor: pointer;
    transition: transform 0.08s ease, opacity 0.15s ease, background 0.15s ease;
  }
  button:active { transform: scale(0.98); }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  .btn-start { background: var(--green); color: #052e16; }
  .btn-stop { background: rgba(239, 68, 68, 0.18); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.35); }
  .btn-secondary { background: var(--card-2); color: var(--text); border: 1px solid var(--border); }
  .btn-primary { background: var(--blue); color: #fff; box-shadow: 0 4px 16px var(--blue-glow); }

  .tabs {
    display: flex;
    gap: 8px;
    margin-bottom: 16px;
    flex-wrap: wrap;
  }
  .tab {
    background: rgba(255, 255, 255, 0.04);
    color: var(--muted);
    border: 1px solid var(--border);
    padding: 8px 15px;
    border-radius: 999px;
    font-size: 13px;
  }
  .tab.active {
    background: rgba(59, 130, 246, 0.18);
    color: #bfdbfe;
    border-color: rgba(59, 130, 246, 0.5);
  }
  .panel { display: none; }
  .panel.active { display: block; }

  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 18px 20px;
    margin-bottom: 14px;
  }
  .card h2 {
    margin: 0 0 14px;
    font-size: 14.5px;
    font-weight: 600;
    color: #cbd5e1;
  }
  .seg {
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 8px;
    margin-bottom: 14px;
  }
  .seg-btn {
    background: var(--card-2);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 11px 12px;
    text-align: left;
    color: var(--text);
  }
  .seg-btn .t { font-size: 13.5px; font-weight: 600; display: block; }
  .seg-btn .d { font-size: 11.5px; color: var(--muted); margin-top: 3px; display: block; font-weight: 400; }
  .seg-btn.selected {
    background: rgba(59, 130, 246, 0.16);
    border-color: var(--blue);
    box-shadow: inset 0 0 0 1px rgba(59, 130, 246, 0.4);
  }
  .grid-2 {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 14px;
  }
  @media (max-width: 680px) {
    .grid-2, .seg { grid-template-columns: 1fr; }
  }
  .field { margin-bottom: 12px; }
  .field label {
    display: block;
    font-size: 12.5px;
    color: var(--muted);
    margin-bottom: 6px;
  }
  input[type="text"], input[type="password"], select, textarea {
    width: 100%;
    background: #0d111a;
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 9px 12px;
    font-size: 13.5px;
    font-family: inherit;
    outline: none;
  }
  input:focus, select:focus, textarea:focus {
    border-color: var(--blue);
  }
  textarea { min-height: 76px; resize: vertical; line-height: 1.45; }

  .toggle-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    padding: 10px 0;
    border-top: 1px solid rgba(255, 255, 255, 0.05);
  }
  .toggle-row:first-of-type { border-top: none; padding-top: 2px; }
  .toggle-title { font-size: 13.5px; font-weight: 600; }
  .toggle-sub { font-size: 12px; color: var(--muted); margin-top: 2px; }

  .switch {
    position: relative;
    width: 44px;
    height: 24px;
    flex-shrink: 0;
  }
  .switch input { opacity: 0; width: 0; height: 0; }
  .slider {
    position: absolute;
    inset: 0;
    background: #334155;
    border-radius: 999px;
    cursor: pointer;
    transition: 0.18s;
  }
  .slider:before {
    content: "";
    position: absolute;
    width: 18px;
    height: 18px;
    left: 3px;
    top: 3px;
    background: #fff;
    border-radius: 50%;
    transition: 0.18s;
  }
  .switch input:checked + .slider { background: var(--blue); }
  .switch input:checked + .slider:before { transform: translateX(20px); }

  .key-row {
    display: grid;
    grid-template-columns: 1.4fr 1.6fr auto;
    gap: 10px;
    align-items: center;
    padding: 10px 0;
    border-top: 1px solid rgba(255, 255, 255, 0.05);
  }
  .key-row:first-of-type { border-top: none; }
  .badge {
    display: inline-block;
    font-size: 11.5px;
    padding: 2px 8px;
    border-radius: 999px;
    margin-left: 6px;
  }
  .badge.ok { background: rgba(16, 185, 129, 0.16); color: #6ee7b7; }
  .badge.miss { background: rgba(245, 158, 11, 0.15); color: #fcd34d; }
  .badge.err { background: rgba(239, 68, 68, 0.16); color: #fca5a5; }
  .badge.info { background: rgba(59, 130, 246, 0.18); color: #93c5fd; }
  .badge.muted { background: rgba(148, 163, 184, 0.12); color: #94a3b8; }

  .model-pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    margin-top: 6px;
    padding: 4px 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
    background: rgba(59, 130, 246, 0.15);
    border: 1px solid rgba(59, 130, 246, 0.35);
    color: #bfdbfe;
  }
  .model-pill.fallback {
    background: rgba(245, 158, 11, 0.16);
    border-color: rgba(245, 158, 11, 0.45);
    color: #fde68a;
  }
  .fb-banner {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    background: rgba(59, 130, 246, 0.08);
    border: 1px solid rgba(59, 130, 246, 0.25);
    border-radius: 12px;
    padding: 11px 14px;
    margin-bottom: 12px;
    font-size: 12.5px;
    color: #cbd5e1;
  }
  .fb-banner.is-fallback {
    background: rgba(245, 158, 11, 0.11);
    border-color: rgba(245, 158, 11, 0.4);
    color: #fef3c7;
  }
  .fb-grid {
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 8px;
  }
  @media (max-width: 680px) {
    .fb-grid { grid-template-columns: 1fr; }
  }
  .fb-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    background: #0d111a;
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 8px 11px;
    font-size: 12.5px;
  }
  .fb-item.active {
    border-color: rgba(16, 185, 129, 0.55);
    background: rgba(16, 185, 129, 0.09);
    box-shadow: 0 0 12px rgba(16, 185, 129, 0.12);
  }
  .fb-item.cooldown_429 {
    border-color: rgba(239, 68, 68, 0.4);
    background: rgba(239, 68, 68, 0.06);
  }
  .fb-item.cooldown_503, .fb-item.cooldown_timeout {
    border-color: rgba(245, 158, 11, 0.4);
    background: rgba(245, 158, 11, 0.06);
  }
  .fb-item.skipped { opacity: 0.48; }
  .fb-rank {
    font-family: Consolas, monospace;
    color: var(--muted);
    font-size: 11.5px;
    min-width: 24px;
  }
  .fb-name {
    font-family: Consolas, "Cascadia Mono", monospace;
    font-size: 12px;
    font-weight: 600;
    color: var(--text);
  }
  .fb-events {
    margin-top: 12px;
    border-top: 1px solid rgba(255, 255, 255, 0.06);
    padding-top: 10px;
  }
  .fb-event-row {
    font-family: Consolas, "Cascadia Mono", monospace;
    font-size: 11.5px;
    color: #cbd5e1;
    padding: 4px 0;
  }

  pre.logbox {
    background: #090c12;
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 12px;
    font-family: Consolas, "Cascadia Mono", monospace;
    font-size: 12px;
    line-height: 1.45;
    color: #cbd5e1;
    max-height: 240px;
    overflow: auto;
    white-space: pre-wrap;
    word-break: break-word;
    margin: 8px 0 0;
  }
  .savebar {
    position: fixed;
    left: 0;
    right: 0;
    bottom: 0;
    background: rgba(11, 14, 20, 0.94);
    border-top: 1px solid var(--border);
    backdrop-filter: blur(12px);
    padding: 12px 22px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .savebar-inner {
    max-width: 920px;
    width: 100%;
    margin: 0 auto;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .toast { font-size: 13px; color: var(--muted); }
  .toast.ok { color: #6ee7b7; }
  .toast.err { color: #fca5a5; }
</style>
</head>
<body>
<div class="shell">
  <div class="hero">
    <div class="brand">
      <div class="orb"></div>
      <div>
        <h1>Freefall Control Center</h1>
        <div class="status-line">
          <span id="statusDot" class="dot"></span>
          <span id="statusText">กำลังตรวจสอบสถานะ...</span>
        </div>
        <div id="activeModelPill" class="model-pill">🧠 กำลังโหลดโมเดล...</div>
      </div>
    </div>
    <div class="hero-actions">
      <button id="btnToggleRun" class="btn-start" onclick="toggleRun()">เปิด Freefall</button>
      <button id="btnRestart" class="btn-secondary" onclick="control('restart')">รีสตาร์ท</button>
    </div>
  </div>

  <div class="tabs">
    <button class="tab active" onclick="switchTab('voice', this)">🎤 ไมค์ & การสั่งเสียง</button>
    <button class="tab" onclick="switchTab('brain', this)">🧠 โมเดล & ความปลอดภัย</button>
    <button class="tab" onclick="switchTab('keys', this)">🔑 API Keys</button>
    <button class="tab" onclick="switchTab('logs', this)">📋 Logs ล่าสุด</button>
  </div>

  <!-- TAB 1: VOICE & INPUT -->
  <div id="tab-voice" class="panel active">
    <div class="card">
      <h2>โหมดการรับเสียง (Voice Input Mode)</h2>
      <div class="seg">
        <button type="button" class="seg-btn" data-vmode="ptt" onclick="pickVoiceMode('ptt')">
          <span class="t">กดปุ่มค้าง (PTT)</span>
          <span class="d">กดคีย์ค้างตอนพูด ปล่อยเพื่อสั่งงาน แม่นและไม่ลั่น</span>
        </button>
        <button type="button" class="seg-btn" data-vmode="hands-free" onclick="pickVoiceMode('hands-free')">
          <span class="t">พูดได้เลย (Hands-Free)</span>
          <span class="d">จับเสียงพูดอัตโนมัติ (VAD) พูดแทรกกลางทางได้</span>
        </button>
        <button type="button" class="seg-btn" data-vmode="live" onclick="pickVoiceMode('live')">
          <span class="t">Live Mode (Realtime)</span>
          <span class="d">สตรีมเสียง+จอสดแบบ Skydive (ต้องมี Gemini/OpenAI Key)</span>
        </button>
      </div>

      <div class="grid-2">
        <div class="field">
          <label for="micSelect">ไมโครโฟนที่ใช้งาน (Microphone Input)</label>
          <select id="micSelect"></select>
        </div>
        <div class="field">
          <label for="pttHotkey">ปุ่มกดพูด (PTT Hotkey)</label>
          <select id="pttHotkey">
            <option value="alt">Alt (แนะนำ)</option>
            <option value="right-alt">Right Alt</option>
            <option value="ctrl+shift+space">Ctrl + Shift + Space</option>
            <option value="f9">F9</option>
            <option value="f8">F8</option>
            <option value="f4">F4</option>
          </select>
        </div>
      </div>

      <div class="grid-2">
        <div class="field">
          <label for="sttPrimary">โมเดลถอดเสียงหลัก (Primary STT)</label>
          <select id="sttPrimary">
            <option value="hex:qwen3_asr_1_7b">Hex Local GPU: Qwen3-ASR 1.7B (แนะนำ • ออฟไลน์ ไม่จำกัดโควตา)</option>
            <option value="groq:whisper-large-v3">Groq: whisper-large-v3 (ตัวเต็ม แม่นไทย+อังกฤษสุดบน Groq)</option>
            <option value="groq:whisper-large-v3-turbo">Groq: whisper-large-v3-turbo (เร็วกว่า)</option>
            <option value="whisper-local:large-v3-turbo">Local GPU: faster-whisper large-v3-turbo (ออฟไลน์)</option>
            <option value="gemini:gemini-3.5-flash-lite">Gemini: gemini-3.5-flash-lite (Free Tier • ใช้ GEMINI_API_KEY)</option>
          </select>
        </div>
        <div class="field">
          <label for="sttLanguage">ภาษาที่พูด</label>
          <select id="sttLanguage">
            <option value="th">ไทย + อังกฤษ (th)</option>
            <option value="en">English เท่านั้น (en)</option>
            <option value="">ตรวจจับอัตโนมัติ</option>
          </select>
        </div>
      </div>
    </div>

    <div class="card">
      <h2>การเกลาคำสั่ง & การโต้ตอบด้วยเสียง</h2>
      <div class="toggle-row">
        <div>
          <div class="toggle-title">เกลาคำสั่ง 2 ขั้นตอนด้วย AI (STT Refine)</div>
          <div class="toggle-sub">แก้คำเพี้ยนภาษาไทย-อังกฤษและชื่อแอป (เช่น "เปิดหมดแผด" → "เปิด Notepad") ก่อนส่งให้บอททำ</div>
        </div>
        <label class="switch"><input id="sttRefine" type="checkbox" /><span class="slider"></span></label>
      </div>
      <div class="field" style="margin-top:8px;">
        <label for="sttRefineModel">โมเดลที่ใช้เกลาคำสั่ง (Stage 2)</label>
        <select id="sttRefineModel">
          <option value="groq:qwen/qwen3.8-27b">Groq: qwen/qwen3.8-27b (แนะนำ ~350ms เร็วและแม่น)</option>
          <option value="gemini:auto">Gemini Free Auto-Fallback (10 โมเดลสลับอัตโนมัติ)</option>
          <option value="openai-compatible:deepseek-v4.1-flash">OpenCode Go: deepseek-v4.1-flash (~1.3s)</option>
        </select>
      </div>
      <div class="toggle-row">
        <div>
          <div class="toggle-title">ฟังต่อเนื่อง & พูดแทรกแบบฉลาด (Smart Queue / Barge-In)</div>
          <div class="toggle-sub">งานเดิมจะทำต่อและต่อคิวคำสั่งใหม่ให้อัตโนมัติ แต่ถ้าพูดคำว่า "หยุด/ยกเลิก/ไม่ใช่/อย่าเพิ่ง" จะยกเลิกงานเดิมทันที</div>
        </div>
        <label class="switch"><input id="sttBargeIn" type="checkbox" /><span class="slider"></span></label>
      </div>
      <div class="toggle-row">
        <div>
          <div class="toggle-title">ถามยืนยันก่อนรันทุกคำสั่งเสียง (Voice Confirm)</div>
          <div class="toggle-sub">เด้งหน้าต่างให้กด Y/Enter ยืนยันคำสั่งที่เกลาแล้วก่อนเริ่มทำงาน</div>
        </div>
        <label class="switch"><input id="sttConfirm" type="checkbox" /><span class="slider"></span></label>
      </div>
      <div class="field" style="margin-top:10px;">
        <label for="sttPrompt">คำศัพท์ / ชื่อแอปในเครื่อง (ช่วยให้ถอดเสียงและเกลาคำแม่นขึ้น)</label>
        <textarea id="sttPrompt"></textarea>
      </div>
    </div>
  </div>

  <!-- TAB 2: BRAIN & SAFETY -->
  <div id="tab-brain" class="panel">
    <div class="card">
      <h2>โหมดการทำงาน & โมเดลวางแผน (Planner)</h2>
      <div class="grid-2">
        <div class="field">
          <label for="execMode">โหมดการทำงาน (Execution Mode)</label>
          <select id="execMode">
            <option value="drive">Drive (ขยับเมาส์และพิมพ์จริงทุกแอป)</option>
            <option value="dry-run">Dry-Run (จำลองแผน ไม่คลิกจริง)</option>
            <option value="guide">Guide (ชี้แนะนำและวาดบนจอ ไม่คลิกจริง)</option>
          </select>
        </div>
        <div class="field">
          <label for="reasoningEffort">ระดับการคิดของโมเดล (Reasoning Effort)</label>
          <select id="reasoningEffort">
            <option value="none">none (ปิด Thinking เพื่อความเร็วสูงสุด)</option>
            <option value="low">low (แนะนำสำหรับงานซับซ้อน/เกมตรรกะ)</option>
            <option value="medium">medium</option>
          </select>
        </div>
      </div>
      <div class="grid-2">
        <div class="field">
          <label for="maxTurns">จำนวนรอบสูงสุดต่อคำสั่ง (Max Turns)</label>
          <select id="maxTurns">
            <option value="10">10 เทิร์น (งานสั้นทั่วไป)</option>
            <option value="25">25 เทิร์น (แนะนำ • งานหลายขั้นตอน)</option>
            <option value="40">40 เทิร์น (งานยาว / เล่นเกม)</option>
            <option value="60">60 เทิร์น (ยาวมาก)</option>
          </select>
        </div>
        <div class="field">
          <label for="liveProvider">โมเดล Live Mode (Realtime)</label>
          <input id="liveProvider" type="text" placeholder="gemini-live:gemini-live-1" />
        </div>
      </div>
      <div class="field">
        <label for="plannerModelSelect">โมเดลหลัก (Planner Model)</label>
        <select id="plannerModelSelect" onchange="onPlannerSelectChange()">
          <option value="gemini:auto">⚡ Gemini Free Auto-Fallback (แนะนำ • เริ่ม 3.8-flash → ครบ 10 ตัว)</option>
          <option value="gemini:gemini-3.8-flash">Gemini #1: gemini-3.8-flash (เก่งสุด • สำรองต่อ #2–#10)</option>
          <option value="gemini:gemini-3.7-flash">Gemini #2: gemini-3.7-flash (สำรองต่อ #3–#10)</option>
          <option value="gemini:gemini-3.6-flash">Gemini #3: gemini-3.6-flash (เสถียร • สำรองต่อ #4–#10)</option>
          <option value="gemini:gemini-3.5-flash">Gemini #4: gemini-3.5-flash (สำรองต่อ #5–#10)</option>
          <option value="gemini:gemini-3-flash-preview">Gemini #5: gemini-3-flash-preview (สำรองต่อ #6–#10)</option>
          <option value="gemini:gemini-3.5-flash-lite">Gemini #6: gemini-3.5-flash-lite (เร็ว • สำรองต่อ #7–#10)</option>
          <option value="gemini:gemini-3.1-flash-lite">Gemini #7: gemini-3.1-flash-lite (สำรองต่อ #8–#10)</option>
          <option value="gemini:gemini-2.5-flash-lite">Gemini #8: gemini-2.5-flash-lite (สำรองต่อ #9–#10)</option>
          <option value="gemini:gemma-4-31b-it">Gemma #9: gemma-4-31b-it (สำรองต่อ #10)</option>
          <option value="gemini:gemma-4-26b-a4b-it">Gemma #10: gemma-4-26b-a4b-it (ตัวสำรองสุดท้าย)</option>
          <option value="openai-compatible:deepseek-v4.1-flash">OpenCode Go: deepseek-v4.1-flash</option>
          <option value="__custom__">กำหนดเอง (Custom provider:model)...</option>
        </select>
        <input id="plannerModelCustom" type="text" placeholder="เช่น openrouter:google/gemini-3.6-flash" style="margin-top:8px;display:none;" />
      </div>
      <div class="toggle-row">
        <div>
          <div class="toggle-title">เปิดเสียงพูดตอบกลับใน Live Mode (Live Speak)</div>
          <div class="toggle-sub">เล่นเสียงตอบกลับจาก AI ออกลำโพง 24 kHz ระหว่างใช้งานโหมด Live</div>
        </div>
        <label class="switch"><input id="liveSpeak" type="checkbox" /><span class="slider"></span></label>
      </div>
    </div>

    <div class="card" id="geminiFallbackCard">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:12px;">
        <h2 style="margin:0;">⚡ ระบบ Gemini Free Tier Auto-Fallback (แยกโควตาจริง 10 โมเดล • เก่งมาก → เก่งน้อย)</h2>
        <button type="button" class="btn-secondary" style="padding:6px 12px;font-size:12px;" onclick="resetGeminiCooldown()">รีเซ็ตลำดับ (#1)</button>
      </div>
      <div id="geminiFallbackBanner" class="fb-banner">
        <div>กำลังโหลดสถานะโมเดล...</div>
      </div>
      <div id="geminiFallbackGrid" class="fb-grid"></div>
      <div id="geminiFallbackEvents" class="fb-events" style="display:none;"></div>
    </div>

    <div class="card">
      <h2>ความปลอดภัย & ระบบบันทึก Log</h2>
      <div class="grid-2">
        <div class="field">
          <label for="gateProfile">ระดับการถามยืนยัน (Safety Gate Profile)</label>
          <select id="gateProfile">
            <option value="floor">floor (ลื่นไหล — ถามเฉพาะส่งข้อมูล/ลบไฟล์/จ่ายเงิน/รหัสผ่าน/git push)</option>
            <option value="main">main (เข้มงวด — ถามเกือบทุกจังหวะ)</option>
          </select>
        </div>
        <div class="field">
          <label for="sttFallback">ตัวถอดเสียงสำรอง (Fallback STT)</label>
          <input id="sttFallback" type="text" placeholder="whisper-local:large-v3-turbo" />
        </div>
      </div>
      <div class="toggle-row">
        <div>
          <div class="toggle-title">แสดง Overlay ตอนอัดหน้าจอ OBS / แชร์จอ</div>
          <div class="toggle-sub">เปิดเพื่อให้ OBS Studio เห็น Dynamic Pill และการ์ดความคิดมุมซ้ายล่าง (ปิดเพื่อซ่อนจากการแคปจอทั้งหมด)</div>
        </div>
        <label class="switch"><input id="showOverlayCapture" type="checkbox" /><span class="slider"></span></label>
      </div>
      <div class="toggle-row">
        <div>
          <div class="toggle-title">บันทึก Log การทำงานทุกเซสชัน (Session Logging)</div>
          <div class="toggle-sub">เก็บ JSONL + client/brain log ลงโฟลเดอร์ logs\ ของโปรแกรมสำหรับวิเคราะห์บั๊ก</div>
        </div>
        <label class="switch"><input id="logSessions" type="checkbox" /><span class="slider"></span></label>
      </div>
      <div class="toggle-row">
        <div>
          <div class="toggle-title">ข้ามการเปิด Local Whisper ตอนเริ่มต้น (Skip Local STT)</div>
          <div class="toggle-sub">ประหยัด RAM/VRAM การ์ดจอถ้าใช้ Groq เป็นหลักอยู่แล้ว</div>
        </div>
        <label class="switch"><input id="skipLocalStt" type="checkbox" /><span class="slider"></span></label>
      </div>
      <div class="toggle-row">
        <div>
          <div class="toggle-title">ถามยืนยันเพิ่มเติมก่อนสั่งงานเสี่ยง (Confirmations)</div>
          <div class="toggle-sub">ปิดไว้เพื่อความลื่นไหล (กฎบล็อกรหัสผ่านและ git push/rm ยังทำงานเสมอ)</div>
        </div>
        <label class="switch"><input id="confirmations" type="checkbox" /><span class="slider"></span></label>
      </div>
    </div>
  </div>

  <!-- TAB 3: API KEYS -->
  <div id="tab-keys" class="panel">
    <div class="card">
      <h2>สถานะ API Keys (เก็บใน Windows User Environment — ไม่ลงในไฟล์คอนฟิก)</h2>
      <div id="keysContainer"></div>
    </div>
  </div>

  <!-- TAB 4: LOGS -->
  <div id="tab-logs" class="panel">
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;">
        <h2 style="margin:0;">Client Log (<span id="clientLogName">-</span>)</h2>
        <div style="display:flex;gap:8px;">
          <button class="btn-secondary" onclick="refreshLogs()">รีเฟรช</button>
          <button class="btn-secondary" onclick="openLogsFolder()">เปิดโฟลเดอร์ logs</button>
        </div>
      </div>
      <pre id="clientLogBox" class="logbox">กำลังโหลด...</pre>
    </div>
    <div class="card">
      <h2>Brain Log (<span id="brainLogName">-</span>)</h2>
      <pre id="brainLogBox" class="logbox">กำลังโหลด...</pre>
    </div>
  </div>
</div>

<div class="savebar">
  <div class="savebar-inner">
    <div id="toast" class="toast">พร้อมตั้งค่า</div>
    <div style="display:flex;gap:10px;">
      <button class="btn-secondary" onclick="saveAll(false)">บันทึกการตั้งค่า</button>
      <button class="btn-primary" onclick="saveAll(true)">บันทึก & รีสตาร์ท Freefall</button>
    </div>
  </div>
</div>

<script>
let selectedVoiceMode = "ptt";
let isRunning = false;

function setToast(msg, kind = "") {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.className = "toast " + kind;
}

function switchTab(id, btn) {
  document.querySelectorAll(".panel").forEach(p => p.classList.remove("active"));
  document.querySelectorAll(".tab").forEach(t => t.classList.remove("active"));
  document.getElementById("tab-" + id).classList.add("active");
  btn.classList.add("active");
  if (id === "logs") refreshLogs();
}

function pickVoiceMode(mode) {
  selectedVoiceMode = mode;
  document.querySelectorAll(".seg-btn").forEach(b => {
    b.classList.toggle("selected", b.dataset.vmode === mode);
  });
}

function setSelectOrAdd(sel, val) {
  if (!val) { sel.value = ""; return; }
  const exists = Array.from(sel.options).some(o => o.value === val);
  if (!exists) {
    const opt = document.createElement("option");
    opt.value = val;
    opt.textContent = val;
    sel.appendChild(opt);
  }
  sel.value = val;
}

function updateRuntimeUI(rt) {
  isRunning = !!rt.running;
  const dot = document.getElementById("statusDot");
  const txt = document.getElementById("statusText");
  const btn = document.getElementById("btnToggleRun");
  dot.classList.toggle("on", isRunning);
  if (isRunning) {
    const modeLabel = rt.active_mode === "live" ? "Live Mode" : (rt.active_mode === "hands-free" ? "Hands-Free" : "Push-to-Talk");
    txt.textContent = `กำลังทำงาน (${modeLabel} • PID ${rt.client_pids.join(", ")})`;
    btn.textContent = "ปิด Freefall";
    btn.className = "btn-stop";
  } else {
    txt.textContent = "ปิดอยู่ (พร้อมเปิดใช้งาน)";
    btn.textContent = "เปิด Freefall";
    btn.className = "btn-start";
  }
  if (rt.gemini_status) {
    renderGeminiStatus(rt.gemini_status);
  }
}

function onPlannerSelectChange() {
  const sel = document.getElementById("plannerModelSelect");
  const custom = document.getElementById("plannerModelCustom");
  custom.style.display = sel.value === "__custom__" ? "block" : "none";
}

function setPlannerModelUI(spec) {
  const sel = document.getElementById("plannerModelSelect");
  const custom = document.getElementById("plannerModelCustom");
  const val = (spec || "gemini:auto").trim();
  const hasOpt = Array.from(sel.options).some(o => o.value === val && o.value !== "__custom__");
  if (hasOpt) {
    sel.value = val;
    custom.value = "";
    custom.style.display = "none";
  } else {
    sel.value = "__custom__";
    custom.value = val;
    custom.style.display = "block";
  }
}

function getPlannerModelUI() {
  const sel = document.getElementById("plannerModelSelect");
  if (sel.value === "__custom__") {
    return document.getElementById("plannerModelCustom").value.trim();
  }
  return sel.value;
}

function renderGeminiStatus(gs) {
  if (!gs) return;
  const pill = document.getElementById("activeModelPill");
  const banner = document.getElementById("geminiFallbackBanner");
  const grid = document.getElementById("geminiFallbackGrid");
  const evBox = document.getElementById("geminiFallbackEvents");

  if (gs.enabled) {
    if (gs.fallback_active) {
      pill.className = "model-pill fallback";
      pill.textContent = `↪ สลับอัตโนมัติ → ${gs.active_model} (สำรองลำดับ #${gs.active_rank}/${gs.total_models})`;
      banner.className = "fb-banner is-fallback";
      banner.innerHTML = `<div><strong>กำลังใช้โมเดลสำรองลำดับ #${gs.active_rank}: <code>${gs.active_model}</code></strong> (สลับอัตโนมัติจาก <code>${gs.primary_model}</code>) • ระบบจะไหลลงตัวถัดไปทันทีเมื่อเจอ 429 / 503 / Timeout &gt; 15s</div>`;
    } else {
      pill.className = "model-pill";
      pill.textContent = `⚡ กำลังใช้: ${gs.active_model} (#${gs.active_rank}/${gs.total_models} • Auto-Fallback พร้อมทำงาน)`;
      banner.className = "fb-banner";
      banner.innerHTML = `<div><strong>กำลังใช้โมเดลหลักลำดับ #${gs.active_rank}: <code>${gs.active_model}</code></strong> • หากโควตาเต็ม (<code>HTTP 429</code>), เซิร์ฟเวอร์แน่น (<code>HTTP 503</code>) หรือ <code>Timeout &gt; 15s</code> ระบบจะสลับลงลำดับถัดไปอัตโนมัติ</div>`;
    }
  } else {
    pill.className = "model-pill";
    pill.textContent = `🧠 โมเดลปัจจุบัน: ${gs.provider_spec || "-"}`;
    banner.className = "fb-banner";
    banner.innerHTML = `<div>ตอนนี้ตั้งค่าโมเดลหลักเป็น <code>${gs.provider_spec || "-"}</code> (เลือก <strong>Gemini Free Auto-Fallback</strong> ด้านบนเพื่อเปิดใช้งานลำดับสำรอง 10 โมเดลนี้)</div>`;
  }

  grid.innerHTML = "";
  for (const m of gs.models || []) {
    const item = document.createElement("div");
    item.className = "fb-item " + (m.state || "ready");
    let badgeClass = "muted";
    let badgeText = m.reason || "พร้อมสำรอง";
    if (m.state === "active") {
      badgeClass = "ok";
      badgeText = "● กำลังใช้งาน";
    } else if (m.state === "cooldown_429") {
      badgeClass = "err";
      badgeText = `429 โควตาเต็ม (${m.remaining_s}s)`;
    } else if (m.state === "cooldown_503") {
      badgeClass = "miss";
      badgeText = `503 แน่น (${m.remaining_s}s)`;
    } else if (m.state === "cooldown_timeout") {
      badgeClass = "miss";
      badgeText = `Timeout (${m.remaining_s}s)`;
    } else if (m.state === "ready") {
      badgeClass = "info";
      badgeText = "พร้อมสำรอง";
    }
    item.innerHTML = `
      <div style="display:flex;align-items:center;gap:6px;min-width:0;">
        <span class="fb-rank">#${m.rank}</span>
        <span class="fb-name">${m.id}</span>
      </div>
      <span class="badge ${badgeClass}" style="margin-left:0;white-space:nowrap;">${badgeText}</span>
    `;
    grid.appendChild(item);
  }

  const events = gs.events || [];
  if (events.length > 0) {
    evBox.style.display = "block";
    const rows = events.slice(0, 6).map(e => {
      const t = new Date((e.ts || 0) * 1000).toLocaleTimeString("th-TH", { hour12: false });
      return `<div class="fb-event-row">[${t}] ↪ ${e.from} → <strong>${e.to}</strong> (${e.reason || "fallback"})</div>`;
    });
    evBox.innerHTML = `<div style="font-size:12px;color:var(--muted);margin-bottom:4px;">ประวัติการสลับโมเดลสำรองล่าสุด:</div>` + rows.join("");
  } else {
    evBox.style.display = "none";
    evBox.innerHTML = "";
  }
}

async function resetGeminiCooldown() {
  const res = await fetch("/api/gemini-reset", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
  const out = await res.json();
  if (res.ok && out.gemini_status) {
    renderGeminiStatus(out.gemini_status);
    setToast("รีเซ็ต Cooldown เรียบร้อย — รอบถัดไปจะเริ่มจาก #1 gemini-3.8-flash ✓", "ok");
  }
}

async function loadState() {
  const res = await fetch("/api/state");
  const data = await res.json();
  const b = data.brain;
  const l = data.launcher;

  pickVoiceMode(l.voice_mode || "ptt");

  const micSel = document.getElementById("micSelect");
  micSel.innerHTML = "";
  const autoOpt = document.createElement("option");
  autoOpt.value = "";
  autoOpt.textContent = "อัตโนมัติ (ข้าม Bluetooth Hands-Free)";
  micSel.appendChild(autoOpt);
  for (const m of data.microphones || []) {
    const opt = document.createElement("option");
    opt.value = m;
    opt.textContent = m;
    micSel.appendChild(opt);
  }
  setSelectOrAdd(micSel, l.mic || "");

  setSelectOrAdd(document.getElementById("pttHotkey"), l.ptt_hotkey || "alt");
  setSelectOrAdd(document.getElementById("sttPrimary"), b.stt || "groq:whisper-large-v3");
  setSelectOrAdd(document.getElementById("sttLanguage"), b.stt_language ?? "th");
  document.getElementById("sttRefine").checked = !!b.stt_refine;
  setSelectOrAdd(document.getElementById("sttRefineModel"), b.stt_refine_model || "groq:qwen/qwen3.8-27b");
  document.getElementById("sttBargeIn").checked = !!b.stt_barge_in;
  document.getElementById("sttConfirm").checked = !!b.stt_confirm;
  document.getElementById("sttPrompt").value = b.stt_prompt || "";

  setSelectOrAdd(document.getElementById("execMode"), l.mode || "drive");
  setSelectOrAdd(document.getElementById("reasoningEffort"), b.reasoning_effort || "none");
  setSelectOrAdd(document.getElementById("maxTurns"), String(b.max_turns || 25));
  setPlannerModelUI(b.provider || "gemini:auto");
  document.getElementById("liveProvider").value = l.live_provider || b.live_provider || "gemini-live:gemini-live-1";
  document.getElementById("liveSpeak").checked = !!l.live_speak;
  setSelectOrAdd(document.getElementById("gateProfile"), b.gate_profile || "floor");
  document.getElementById("sttFallback").value = b.stt_fallback || "";
  document.getElementById("logSessions").checked = !!b.log_sessions;
  document.getElementById("showOverlayCapture").checked = l.show_overlay_in_capture !== false;
  document.getElementById("skipLocalStt").checked = !!l.skip_local_stt;
  document.getElementById("confirmations").checked = !!b.confirmations;

  const kc = document.getElementById("keysContainer");
  kc.innerHTML = "";
  for (const k of data.keys || []) {
    const row = document.createElement("div");
    row.className = "key-row";
    row.innerHTML = `
      <div>
        <div class="toggle-title">${k.env}<span class="badge ${k.is_set ? "ok" : "miss"}">${k.is_set ? "ตั้งค่าแล้ว" : "ยังไม่ตั้งค่า"}</span></div>
        <div class="toggle-sub">${k.label}</div>
      </div>
      <input type="password" id="key-${k.env}" placeholder="วาง API key ใหม่เพื่ออัปเดต..." autocomplete="off" />
      <button class="btn-secondary" onclick="saveKey('${k.env}')">บันทึกคีย์</button>
    `;
    kc.appendChild(row);
  }

  updateRuntimeUI(data.runtime);
  if (data.gemini_status) {
    renderGeminiStatus(data.gemini_status);
  }
}

async function saveAll(andRestart) {
  setToast("กำลังบันทึกการตั้งค่า...");
  const payload = {
    brain: {
      provider: getPlannerModelUI(),
      reasoning_effort: document.getElementById("reasoningEffort").value,
      max_turns: parseInt(document.getElementById("maxTurns").value, 10) || 25,
      gate_profile: document.getElementById("gateProfile").value,
      confirmations: document.getElementById("confirmations").checked,
      stt: document.getElementById("sttPrimary").value,
      stt_fallback: document.getElementById("sttFallback").value.trim(),
      stt_language: document.getElementById("sttLanguage").value,
      stt_prompt: document.getElementById("sttPrompt").value.trim(),
      stt_refine: document.getElementById("sttRefine").checked,
      stt_refine_model: document.getElementById("sttRefineModel").value,
      stt_barge_in: document.getElementById("sttBargeIn").checked,
      stt_confirm: document.getElementById("sttConfirm").checked,
      live_provider: document.getElementById("liveProvider").value.trim(),
      log_sessions: document.getElementById("logSessions").checked,
    },
    launcher: {
      mode: document.getElementById("execMode").value,
      voice_mode: selectedVoiceMode,
      ptt_hotkey: document.getElementById("pttHotkey").value,
      mic: document.getElementById("micSelect").value,
      live_provider: document.getElementById("liveProvider").value.trim(),
      live_speak: document.getElementById("liveSpeak").checked,
      skip_local_stt: document.getElementById("skipLocalStt").checked,
      show_overlay_in_capture: document.getElementById("showOverlayCapture").checked,
    },
  };
  const res = await fetch("/api/save", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const out = await res.json();
  if (!res.ok) {
    setToast("บันทึกไม่สำเร็จ: " + (out.error || res.statusText), "err");
    return;
  }
  if (andRestart) {
    setToast("บันทึกแล้ว กำลังรีสตาร์ท Freefall...", "ok");
    await control("restart");
  } else {
    setToast("บันทึกการตั้งค่าเรียบร้อยแล้ว ✓", "ok");
  }
}

async function saveKey(envName) {
  const input = document.getElementById("key-" + envName);
  const value = input.value.trim();
  if (!value) {
    setToast("กรุณาวาง API key ก่อนกดบันทึก", "err");
    return;
  }
  const res = await fetch("/api/key", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ env: envName, value }),
  });
  const out = await res.json();
  if (res.ok) {
    input.value = "";
    setToast(`บันทึก ${envName} เข้า Windows Environment แล้ว ✓`, "ok");
    await loadState();
  } else {
    setToast("บันทึกคีย์ไม่สำเร็จ: " + (out.error || res.statusText), "err");
  }
}

async function toggleRun() {
  await control(isRunning ? "stop" : "start");
}

async function control(action) {
  document.getElementById("btnToggleRun").disabled = true;
  document.getElementById("btnRestart").disabled = true;
  setToast(action === "stop" ? "กำลังปิด Freefall..." : "กำลังเปิด Freefall...");
  try {
    const res = await fetch("/api/control", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action }),
    });
    const out = await res.json();
    updateRuntimeUI(out.runtime || { running: false, client_pids: [] });
    setToast(out.runtime?.running ? "Freefall กำลังทำงาน ✓" : "ปิด Freefall แล้ว", "ok");
  } catch (e) {
    setToast("สั่งงานไม่สำเร็จ: " + e, "err");
  } finally {
    document.getElementById("btnToggleRun").disabled = false;
    document.getElementById("btnRestart").disabled = false;
  }
}

async function refreshLogs() {
  const res = await fetch("/api/logs");
  const d = await res.json();
  document.getElementById("clientLogName").textContent = d.client_file || "-";
  document.getElementById("clientLogBox").textContent = d.client_log || "(ว่าง)";
  document.getElementById("brainLogName").textContent = d.brain_file || "-";
  document.getElementById("brainLogBox").textContent = d.brain_log || "(ว่าง)";
}

async function openLogsFolder() {
  await fetch("/api/open-logs", { method: "POST" });
}

loadState();
setInterval(async () => {
  try {
    const r = await fetch("/api/status");
    updateRuntimeUI(await r.json());
  } catch {}
}, 3000);
</script>
</body>
</html>
"""


class SettingsHandler(BaseHTTPRequestHandler):
    last_activity: float = time.monotonic()

    def log_message(self, fmt: str, *args: Any) -> None:
        return  # quiet console

    def _is_local_origin(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        if host not in ("127.0.0.1", "localhost"):
            return False
        origin = self.headers.get("Origin")
        if origin:
            parsed = urllib.parse.urlsplit(origin)
            if (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost"):
                return False
        return True

    def _send_json(self, code: int, data: Any) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 256_000:
            return {}
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}

    def do_GET(self) -> None:
        SettingsHandler.last_activity = time.monotonic()
        path = urllib.parse.urlsplit(self.path).path
        if path in ("/", "/index.html"):
            body = HTML_PAGE.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/state":
            self._send_json(HTTPStatus.OK, build_state_payload())
        elif path == "/api/status":
            self._send_json(HTTPStatus.OK, runtime_status())
        elif path == "/api/logs":
            self._send_json(HTTPStatus.OK, read_latest_logs())
        else:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        SettingsHandler.last_activity = time.monotonic()
        if not self._is_local_origin():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden origin"})
            return
        path = urllib.parse.urlsplit(self.path).path
        try:
            body = self._read_json()
            if path == "/api/save":
                save_configs(body.get("brain") or {}, body.get("launcher") or {})
                self._send_json(HTTPStatus.OK, {"ok": True})
            elif path == "/api/key":
                set_windows_user_env(str(body.get("env") or ""), str(body.get("value") or ""))
                self._send_json(HTTPStatus.OK, {"ok": True})
            elif path == "/api/control":
                action = str(body.get("action") or "")
                if action == "stop":
                    rt = stop_freefall()
                elif action == "start":
                    rt = start_freefall()
                elif action == "restart":
                    stop_freefall()
                    rt = start_freefall()
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid action"})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "runtime": rt})
            elif path == "/api/open-logs":
                LOGS_DIR.mkdir(parents=True, exist_ok=True)
                subprocess.Popen(["explorer.exe", str(LOGS_DIR)])
                self._send_json(HTTPStatus.OK, {"ok": True})
            elif path == "/api/gemini-reset":
                gs = reset_gemini_status()
                self._send_json(HTTPStatus.OK, {"ok": True, "gemini_status": gs})
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


def find_app_browser() -> str | None:
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        / r"Microsoft\Edge\Application\msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / r"Microsoft\Edge\Application\msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / r"BraveSoftware\Brave-Browser\Application\brave.exe",
    ]
    for p in candidates:
        if p.is_file():
            return str(p)
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Freefall Settings & Control Center")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    url = f"http://127.0.0.1:{args.port}/"
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), SettingsHandler)
    except OSError:
        # Already running: just open the window pointing to the existing server.
        if not args.no_browser:
            browser = find_app_browser()
            if browser:
                subprocess.Popen([browser, f"--app={url}", "--window-size=960,780"])
        return

    SettingsHandler.last_activity = time.monotonic()
    if not args.no_browser:
        browser = find_app_browser()
        if browser:
            profile_dir = str(CONFIG_DIR / "settings-ui-profile")
            proc = subprocess.Popen(
                [
                    browser,
                    f"--app={url}",
                    f"--user-data-dir={profile_dir}",
                    "--window-size=960,780",
                ]
            )

            def _watch_window() -> None:
                proc.wait()
                # Edge/Brave often hand off `--app` to an existing browser process and
                # exit immediately (<5s). Keep the local server alive while the open UI
                # is polling `/api/status` every 3s, and shut down only after 25s idle.
                while True:
                    time.sleep(2.0)
                    if time.monotonic() - SettingsHandler.last_activity >= 25.0:
                        server.shutdown()
                        return

            threading.Thread(target=_watch_window, daemon=True).start()
        elif sys.platform == "win32":
            os.startfile(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
