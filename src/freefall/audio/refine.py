"""Stage-2 LLM transcript refiner (Groq/Whisper raw STT -> clean Thai+English command).

Reuses the configured planner provider (for example OpenCode Go
`openai-compatible:deepseek-v4.1-flash` with thinking disabled) so no extra API
key is required. Fails open to the raw transcript on timeout or error.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Sequence

from ..config import Config, split_spec
from ..providers import get_provider
from ..providers.base import Message
from .stt import _HALLUCINATION_PHRASES, is_thai_or_english
from .utterance import is_stop

_SYSTEM_PROMPT = """\
You are a fast speech-to-text post-processor for a desktop voice assistant on Windows.
The user speaks Thai, English, or Thai mixed with English app/tech terms.

Your ONLY job:
1. Fix obvious Whisper phonetic misrecognitions of Thai/English words, Windows app names, and developer terms
   (for example: "เปิดหมดแผด" -> "เปิด Notepad", "เปิดเบรฟ" / "แบทโกโกโรม" -> "เปิด Brave",
   "เปิดหลาย" -> "เปิด LINE", "พาวเวอร์เชล" -> "PowerShell", "กิ๊ตสเตตัส" -> "git status").
2. Keep the user's exact intent, language, and wording when it is already clear and valid.
3. NEVER answer the request, NEVER explain, NEVER add extra steps, NEVER wrap in quotes or markdown.
4. ALWAYS return the corrected single command line — NEVER delete or refuse a real user command.
"""

_PREFIX_RE = re.compile(
    r"^(?:corrected|refined|output|result|command|transcript|คำสั่ง|ข้อความที่แก้แล้ว|ข้อความ)\s*[:：]\s*",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RefineResult:
    text: str
    raw: str
    changed: bool
    model: str
    elapsed_ms: float
    error: str = ""


def sanitize_refined(raw: str, candidate: str, language: str = "") -> str:
    """Clean and sanity-check LLM output; fall back to `raw` if unsafe or bloated."""
    text = (candidate or "").strip()
    if not text:
        return raw
    # Strip markdown code fences if any.
    if text.startswith("```"):
        lines = [ln.strip() for ln in text.splitlines() if not ln.strip().startswith("```")]
        text = " ".join(ln for ln in lines if ln).strip()
    # Keep first non-empty line only.
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if not first_line:
        return raw
    first_line = _PREFIX_RE.sub("", first_line).strip()
    if len(first_line) >= 2 and first_line[0] == first_line[-1] and first_line[0] in ('"', "'", "`", "“", "”"):
        first_line = first_line[1:-1].strip()
    if first_line.upper() in ("EMPTY", "[EMPTY]", "[NOISE]", "NONE"):
        # Only allow dropping to empty if raw itself is a known Whisper hallucination.
        low_raw = raw.strip().lower().strip(".!?, ")
        return "" if low_raw in _HALLUCINATION_PHRASES else raw
    if not first_line:
        return raw
    # Guard against the model answering the request instead of refining it.
    max_len = max(len(raw) * 3 + 40, 120)
    if len(first_line) > max_len:
        return raw
    if language in ("th", "en") and not is_thai_or_english(first_line):
        return raw
    return first_line


def build_user_prompt(
    raw: str,
    *,
    vocab_hint: str = "",
    front_app: str | None = None,
    recent_tasks: Sequence[str] = (),
) -> str:
    parts: list[str] = []
    if vocab_hint.strip():
        parts.append(f"Known apps & terms: {vocab_hint.strip()}")
    if front_app and front_app.strip():
        parts.append(f"Active app: {front_app.strip()}")
    recent = [t.strip() for t in recent_tasks if isinstance(t, str) and t.strip()][-3:]
    if recent:
        parts.append("Recent commands: " + " | ".join(recent))
    parts.append(f"Raw STT transcript: {raw}")
    parts.append("Corrected command:")
    return "\n".join(parts)


async def refine_transcript(
    raw: str,
    cfg: Config,
    *,
    front_app: str | None = None,
    recent_tasks: Sequence[str] = (),
    timeout_s: float = 4.0,
    provider_override=None,
) -> RefineResult:
    """Refine a raw STT transcript using a fast LLM pass. Fails open to `raw`."""
    cleaned_raw = (raw or "").strip()
    if not cleaned_raw or is_stop(cleaned_raw):
        return RefineResult(cleaned_raw, cleaned_raw, False, "skip", 0.0)

    spec = (getattr(cfg, "stt_refine_model", "") or "").strip() or cfg.provider
    vendor, _ = split_spec(spec)
    if provider_override is None and vendor == "fake":
        return RefineResult(cleaned_raw, cleaned_raw, False, spec, 0.0)

    specs = [spec]
    if provider_override is None and cfg.provider and cfg.provider != spec and split_spec(cfg.provider)[0] != "fake":
        specs.append(cfg.provider)

    messages = [
        Message("system", _SYSTEM_PROMPT),
        Message(
            "user",
            build_user_prompt(
                cleaned_raw,
                vocab_hint=getattr(cfg, "stt_prompt", ""),
                front_app=front_app,
                recent_tasks=recent_tasks,
            ),
        ),
    ]

    t0 = time.perf_counter()
    last_err = ""
    for candidate_spec in specs:
        try:
            cand_vendor, _ = split_spec(candidate_spec)
            if provider_override is None:
                cfg.reload_windows_key(cand_vendor)
            provider = provider_override or get_provider(candidate_spec, cfg)
            chunks: list[str] = []
            async with asyncio.timeout(timeout_s):
                async for chunk in provider.stream(messages, max_tokens=160):
                    chunks.append(chunk)
            candidate = "".join(chunks)
            final = sanitize_refined(cleaned_raw, candidate, getattr(cfg, "stt_language", ""))
            elapsed_ms = (time.perf_counter() - t0) * 1000
            return RefineResult(
                text=final,
                raw=cleaned_raw,
                changed=(final != cleaned_raw),
                model=getattr(provider, "name", candidate_spec),
                elapsed_ms=elapsed_ms,
            )
        except Exception as exc:
            last_err = type(exc).__name__
            if provider_override is not None:
                break
    elapsed_ms = (time.perf_counter() - t0) * 1000
    return RefineResult(cleaned_raw, cleaned_raw, False, spec, elapsed_ms, error=last_err)
