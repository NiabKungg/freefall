"""Google Gemini `streamGenerateContent` (SSE) over httpx with Free-Tier Auto-Fallback."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import sys
import threading
import time
from io import BytesIO
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Mapping, Sequence

import httpx

from .planner_tools import commands, has_planner_tools
from ..redact import redact_provider_text
from ._http import sse_json
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec

# Ordered Free-Tier fallback chain (distinct quota buckets, smartest -> lightest).
# Excluded: aliases pointing to duplicate modelVersions and paid/404 models.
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

GEMINI_AUTO_ALIASES = frozenset({"auto", "free", "free-auto"})
DEFAULT_FIRST_TOKEN_TIMEOUT_S = 15.0
COOLDOWN_429_S = 300.0
COOLDOWN_503_S = 90.0
COOLDOWN_TIMEOUT_S = 60.0
STATUS_PATH = Path.home() / ".config" / "freefall" / "gemini_status.json"

# Error text shown to the user is cut here (after scrubbing, never before).
ERROR_TEXT_LIMIT = 400
# Google's whole message when a field value is refused without saying which
# one. The thinking setting is the only model-specific field we send, so this
# one is treated as a thinking rejection too.
_GENERIC_INVALID_ARGUMENT = "request contains an invalid argument"


def gemini_fallback_chain(model: str) -> list[str]:
    """Return the ordered list of Gemini models to try starting from `model`.

    - `"auto"` / `"free"` starts at `#1 gemini-3.8-flash` through `#10 gemma-4-26b-a4b-it`.
    - Any model in `GEMINI_FREE_FALLBACK_MODELS` starts at that model and cascades
      down through all remaining lower-ranked models.
    - Any other explicit model runs alone without unexpected fallback.
    """
    clean = (model or "auto").strip().removeprefix("models/")
    if clean.lower() in GEMINI_AUTO_ALIASES:
        return list(GEMINI_FREE_FALLBACK_MODELS)
    if clean in GEMINI_FREE_FALLBACK_MODELS:
        idx = GEMINI_FREE_FALLBACK_MODELS.index(clean)
        return list(GEMINI_FREE_FALLBACK_MODELS[idx:])
    return [clean]


def _classify_fallback_error(exc: Exception, timeout_s: float) -> tuple[str, str, float] | None:
    """Return `(state_code, human_reason, cooldown_s)` if `exc` should trigger
    automatic fallback to the next model in the chain, else `None`."""
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return ("cooldown_timeout", f"Timeout > {timeout_s:g}s", COOLDOWN_TIMEOUT_S)
    if isinstance(exc, ProviderError):
        status = getattr(exc, "status", None)
        text = str(exc)
        low = text.lower()
        retry_after = getattr(exc, "retry_after", None) or 0.0
        if status == 429 or "http 429" in low or "resource_exhausted" in low or "quota" in low:
            return ("cooldown_429", "HTTP 429 (โควตาเต็ม)", max(float(retry_after), COOLDOWN_429_S))
        if (
            status == 503
            or "http 503" in low
            or "unavailable" in low
            or "high demand" in low
            or "overloaded" in low
        ):
            return ("cooldown_503", "HTTP 503 (เซิร์ฟเวอร์แน่น)", max(float(retry_after), COOLDOWN_503_S))
    return None


class _GeminiFallbackTracker:
    """Shared in-process cooldown & active-model tracker persisted to
    `~/.config/freefall/gemini_status.json` for Settings UI live display."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.configured_model: str = "auto"
        self.active_model: str = GEMINI_FREE_FALLBACK_MODELS[0]
        self.cooldowns: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []

    def reset(self, *, persist: bool = False, status_path: Path = STATUS_PATH) -> None:
        with self._lock:
            self.cooldowns.clear()
            self.events.clear()
            self.active_model = GEMINI_FREE_FALLBACK_MODELS[0]
            if persist:
                self._write_locked(status_path)

    def _prune_locked(self, now: float) -> None:
        expired = [m for m, info in self.cooldowns.items() if info.get("cooldown_until", 0.0) <= now]
        for m in expired:
            self.cooldowns.pop(m, None)

    def ordered_candidates(self, chain: Sequence[str], now: float | None = None) -> list[str]:
        """Non-cooldown models in chain order first, then cooled-down models by
        soonest expiry as a last-resort pass if all models are on cooldown."""
        t = time.time() if now is None else now
        with self._lock:
            self._prune_locked(t)
            ready = [m for m in chain if m not in self.cooldowns]
            cooled = sorted(
                (m for m in chain if m in self.cooldowns),
                key=lambda m: self.cooldowns[m].get("cooldown_until", 0.0),
            )
            return ready + cooled

    def mark_failed(
        self,
        model: str,
        state: str,
        reason: str,
        cooldown_s: float,
        *,
        next_model: str | None = None,
        configured: str = "auto",
        persist: bool = False,
        status_path: Path = STATUS_PATH,
    ) -> None:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            self.configured_model = configured
            self.cooldowns[model] = {
                "state": state,
                "reason": reason,
                "cooldown_until": now + cooldown_s,
                "failed_at": now,
            }
            if next_model:
                self.active_model = next_model
                self.events.insert(
                    0,
                    {
                        "ts": now,
                        "from": model,
                        "to": next_model,
                        "reason": reason,
                    },
                )
                del self.events[12:]
            if persist:
                self._write_locked(status_path)

    def mark_active(
        self,
        model: str,
        *,
        configured: str = "auto",
        persist: bool = False,
        status_path: Path = STATUS_PATH,
    ) -> None:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            self.configured_model = configured
            self.active_model = model
            self.cooldowns.pop(model, None)
            if persist:
                self._write_locked(status_path)

    def snapshot(self, configured: str | None = None) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            cfg_model = configured or self.configured_model or "auto"
            chain = gemini_fallback_chain(cfg_model)
            primary = chain[0] if chain else self.active_model
            active = self.active_model if self.active_model in GEMINI_FREE_FALLBACK_MODELS else primary
            active_rank = (
                GEMINI_FREE_FALLBACK_MODELS.index(active) + 1 if active in GEMINI_FREE_FALLBACK_MODELS else 1
            )
            models_out = []
            for idx, m in enumerate(GEMINI_FREE_FALLBACK_MODELS, start=1):
                cd = self.cooldowns.get(m)
                if m == active:
                    state = "active"
                    reason = "กำลังใช้งาน"
                    cd_until = 0.0
                elif cd:
                    state = cd["state"]
                    reason = cd["reason"]
                    cd_until = cd["cooldown_until"]
                else:
                    state = "ready"
                    reason = "พร้อมสำรอง"
                    cd_until = 0.0
                models_out.append(
                    {
                        "id": m,
                        "rank": idx,
                        "state": state,
                        "reason": reason,
                        "cooldown_until": cd_until,
                        "in_chain": m in chain,
                    }
                )
            return {
                "updated_at": now,
                "configured_model": cfg_model,
                "primary_model": primary,
                "active_model": active,
                "active_rank": active_rank,
                "total_models": len(GEMINI_FREE_FALLBACK_MODELS),
                "fallback_active": active != primary,
                "models": models_out,
                "events": list(self.events),
            }

    def _write_locked(self, status_path: Path) -> None:
        try:
            status_path.parent.mkdir(parents=True, exist_ok=True)
            data = self._snapshot_unlocked()
            tmp = status_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(status_path)
        except OSError:
            pass

    def _snapshot_unlocked(self) -> dict[str, Any]:
        now = time.time()
        self._prune_locked(now)
        cfg_model = self.configured_model or "auto"
        chain = gemini_fallback_chain(cfg_model)
        primary = chain[0] if chain else self.active_model
        active = self.active_model if self.active_model in GEMINI_FREE_FALLBACK_MODELS else primary
        active_rank = GEMINI_FREE_FALLBACK_MODELS.index(active) + 1 if active in GEMINI_FREE_FALLBACK_MODELS else 1
        models_out = []
        for idx, m in enumerate(GEMINI_FREE_FALLBACK_MODELS, start=1):
            cd = self.cooldowns.get(m)
            if m == active:
                state, reason, cd_until = "active", "กำลังใช้งาน", 0.0
            elif cd:
                state, reason, cd_until = cd["state"], cd["reason"], cd["cooldown_until"]
            else:
                state, reason, cd_until = "ready", "พร้อมสำรอง", 0.0
            models_out.append(
                {
                    "id": m,
                    "rank": idx,
                    "state": state,
                    "reason": reason,
                    "cooldown_until": cd_until,
                    "in_chain": m in chain,
                }
            )
        return {
            "updated_at": now,
            "configured_model": cfg_model,
            "primary_model": primary,
            "active_model": active,
            "active_rank": active_rank,
            "total_models": len(GEMINI_FREE_FALLBACK_MODELS),
            "fallback_active": active != primary,
            "models": models_out,
            "events": list(self.events),
        }


_FALLBACK_TRACKER = _GeminiFallbackTracker()


def reset_gemini_fallback_state(*, persist: bool = False) -> None:
    """Clear all Gemini cooldowns and fallback events."""
    _FALLBACK_TRACKER.reset(persist=persist)


def get_gemini_fallback_status(configured: str | None = None) -> dict[str, Any]:
    """Return the current Gemini fallback ladder snapshot."""
    return _FALLBACK_TRACKER.snapshot(configured=configured)


def _model_version(model: str) -> tuple[int, int]:
    """(major, minor) of a Gemini model ID. Gemini 4 models may be named
    without a number (`gemini-helium`): an ID with no digit at all after
    `gemini-` is read as the current generation, 4. An ID that has digits but
    no `gemini-N` version (`gemini-robotics-er-2-preview`) and a non-Gemini ID
    read as 2, as before."""
    low = model.lower()
    m = re.search(r"gemini-(\d+)(?:\.(\d+))?", low)
    if m:
        return int(m.group(1)), int(m.group(2)) if m.group(2) is not None else 0
    name = low.rpartition("gemini-")[2] if "gemini-" in low else ""
    if name and not any(ch.isdigit() for ch in name):
        return 4, 0
    return 2, 0


def supports_temperature(model: str) -> bool:
    """False for models that deprecate `temperature`: Gemini 3.5 Flash and
    Flash-Lite, 3.6, 3.7 and 3.8 Flash, and every Gemini 4 model. They ignore
    it today (HTTP 200) and Google says later models may reject it with HTTP
    400. Google lists only Flash and Flash-Lite at 3.5 and later 3.x versions,
    so Gemini 3.x Pro models keep it, as do 3.1, 3.0 and 2.x."""
    major, minor = _model_version(model)
    if major >= 4:
        return False
    if major == 3 and minor >= 5:
        return "flash" not in model.lower()
    return True


def default_thinking(model: str) -> dict | None:
    """Lowest-latency thinking setting for a control loop.

    Gemini 2.x Flash takes `thinkingBudget: 0`; Gemini 3.x Flash (except 3.8)
    uses `thinkingLevel: minimal`; Gemini 4 models (including IDs named
    without a number, such as `gemini-helium`) and `gemini-3.8-flash` reject
    `minimal` and support `low` as their lowest level. Gemini 2/3 Pro models
    keep defaults.
    """
    low = model.lower()
    major, minor = _model_version(model)
    if major >= 4:
        if any(tag in low for tag in ("live", "image", "tts", "embedding", "decision")):
            return None
        return {"thinkingLevel": "low"}
    if "flash" not in low:
        return None
    if major < 3:
        return {"thinkingBudget": 0}
    if major == 3 and minor >= 8:
        return {"thinkingLevel": "low"}
    return {"thinkingLevel": "minimal"}


def stream_error_text(err: Any) -> str:
    """`STATUS: message` for an error object Gemini sends inside a stream (or
    a Live session), scrubbed of keys and cut to ERROR_TEXT_LIMIT."""
    if not isinstance(err, Mapping):
        return redact_provider_text(str(err))[:ERROR_TEXT_LIMIT]
    status = str(err.get("status") or err.get("code") or "unknown")
    message = str(err.get("message") or "").strip()
    text = f"{status}: {message}" if message and status not in message else (message or status)
    return redact_provider_text(text)[:ERROR_TEXT_LIMIT]


def is_thinking_rejection(exc: Exception) -> bool:
    """True when an HTTP 400 is about the thinking setting: its message names
    thinking (thinkingLevel, thinkingBudget, thinking_config ...) or is
    Google's generic invalid-argument message. A bad key, an unsupported
    region or any other 400 is not retried."""
    text = str(exc)
    if "HTTP 400" not in text:
        return False
    lower = text.lower()
    # The HTTP error text ends with the body's code when it has one: "... (400)".
    lower = re.sub(r"\s*\([^()]*\)\s*$", "", lower.rstrip())
    return "think" in lower or lower.rstrip().rstrip(".").endswith(_GENERIC_INVALID_ARGUMENT)


# Gemini counts thinking tokens against maxOutputTokens: gemini-4-hydrogen at
# thinkingLevel low spent 53 to 183 of them on one planner turn, and with a
# budget below that it returned no text (finishReason MAX_TOKENS). A model
# that may think gets this much room on top of the turn's own max_tokens;
# unused room costs nothing.
THINKING_HEADROOM = 2048
# The lowest output cap among current models (gemini-4-argon and -carbon).
MAX_OUTPUT_CAP = 32768


def output_budget(max_tokens: int, thinking: dict | None) -> int:
    """maxOutputTokens for a turn of `max_tokens` visible tokens. No headroom
    when thinking is off (thinkingBudget 0) or minimal; otherwise the model
    may think, at the level asked or at its own default."""
    if thinking and (thinking.get("thinkingBudget") == 0 or thinking.get("thinkingLevel") == "minimal"):
        return max_tokens
    return max(max_tokens, min(max_tokens + THINKING_HEADROOM, MAX_OUTPUT_CAP))


# Gemini 3.5 and 3.6 models quantize frames with aspect ratios in ~1.536..1.575
# (all notched MacBooks at max_edge=1280: 1280x827..1280x832) into a 41x26 patch
# grid instead of 41x27, shifting norm1000 Y coordinates upward by ~26/27 (-3.7%).
# Nudging height into the center of the 41x27 bucket (~1.524, e.g. 1280x832 ->
# 1280x840, +0.96%) leaves 0-1000 coordinates invariant and removes the shift.
_PATCH_CLIFF_MIN_RATIO = 1.535
_PATCH_CLIFF_MAX_RATIO = 1.575
_PATCH_CLIFF_MIN_WIDTH = 640
_SAFE_ASPECT_RATIO = 1280 / 840


def _has_patch_cliff(model: str) -> bool:
    name = model.strip().lower().rsplit("/", 1)[-1]
    return name == "gemini-flash-lite-latest" or (
        name.startswith("gemini-") and _model_version(name) in ((3, 5), (3, 6))
    )


def gemini_frame_image(frame: Frame, model: str = "") -> tuple[str, str]:
    """(mime type, base64 data) of a frame for a Gemini request, nudging
    affected 3.5/3.6 frames out of the 41x26 patch-grid cliff while keeping
    0-1000 coordinates unchanged. A nudged frame is always re-encoded as JPEG,
    so its mime type is image/jpeg whatever the frame carried."""
    unchanged = (frame.mime, frame.b64())
    if not model or not _has_patch_cliff(model):
        return unchanged
    w, h = frame.width, frame.height
    if w < _PATCH_CLIFF_MIN_WIDTH or h <= 0:
        return unchanged
    ratio = w / h
    if not (_PATCH_CLIFF_MIN_RATIO <= ratio <= _PATCH_CLIFF_MAX_RATIO):
        return unchanged
    target_h = max(int(w / 1.530) + 1, round(w / _SAFE_ASPECT_RATIO / 8) * 8)
    try:
        from PIL import Image

        with Image.open(BytesIO(frame.jpeg)) as src:
            if src.size != (w, h):
                return unchanged
            im = src if src.mode in ("RGB", "L") else src.convert("RGB")
            buf = BytesIO()
            im.resize((w, target_h), Image.Resampling.BILINEAR).save(buf, "JPEG", quality=80)
            return "image/jpeg", base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return unchanged


def _inline_image(frame: Frame, model: str) -> dict[str, dict[str, str]]:
    mime, data = gemini_frame_image(frame, model)
    return {"inline_data": {"mime_type": mime, "data": data}}


def build_payload(
    messages: list[Message],
    images: Sequence[Frame],
    max_tokens: int,
    thinking: dict | None,
    *,
    model: str = "",
) -> dict:
    system = "\n\n".join(m.content for m in messages if m.role == "system")
    contents: list[dict] = []
    for m in messages:
        if m.role == "system":
            continue
        role = "model" if m.role == "assistant" else "user"
        contents.append({"role": role, "parts": [{"text": m.content}]})
    if images:
        if not contents or contents[-1]["role"] != "user":
            contents.append({"role": "user", "parts": []})
        parts = [_inline_image(f, model) for f in images]
        contents[-1]["parts"] = parts + contents[-1]["parts"]
    # Gemma models on v1beta may reject `systemInstruction`; fold system prompt into the first user turn.
    is_gemma = model.strip().lower().startswith("gemma-")
    if system and is_gemma:
        if not contents:
            contents.append({"role": "user", "parts": [{"text": system}]})
        elif contents[0]["role"] == "user":
            contents[0]["parts"] = [{"text": system + "\n\n"}] + contents[0]["parts"]
        else:
            contents.insert(0, {"role": "user", "parts": [{"text": system}]})
    gen: dict = {"maxOutputTokens": output_budget(max_tokens, thinking)}
    # No model given (older callers): keep the old payload.
    if not model or supports_temperature(model):
        gen["temperature"] = 0.2
    if thinking:
        gen["thinkingConfig"] = dict(thinking)
    payload: dict = {"contents": contents, "generationConfig": gen}
    if system and not is_gemma:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    return payload


def _drop_thinking_for_retry(payload: dict, exc: ProviderError) -> bool:
    """Retry a bad request once, reusing the frames encoded for this turn."""
    # Only the prefix comes from the HTTP status. The error body or an SSE
    # error on a successful response can also mention "HTTP 400".
    if not str(exc).startswith("HTTP 400 from "):
        return False
    return payload["generationConfig"].pop("thinkingConfig", None) is not None


def _env_timeout_s() -> float:
    raw = (os.environ.get("FREEFALL_GEMINI_TIMEOUT_S") or "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_FIRST_TOKEN_TIMEOUT_S


class GeminiProvider:
    planner_tools = True
    supports_images = True
    supports_audio_in = True  # via inline audio parts; the MVP streams text only
    # Gemini writes points on a 0-1000 grid whatever the prompt asks; the brain
    # converts them to the frame's pixels (commands.grid_to_frame).
    coordinate_space = "norm1000"

    def __init__(
        self,
        model: str,
        api_key: str | None,
        base_url: str,
        thinking: dict | None | str = "auto",
        *,
        auto_fallback: bool = True,
        first_token_timeout_s: float | None = None,
        persist_status: bool = False,
        status_path: Path = STATUS_PATH,
        on_model_switch: Callable[[str, str, str], None] | None = None,
    ):
        clean = (model or "auto").strip().removeprefix("models/")
        self.configured_model = clean
        env_fb = os.environ.get("FREEFALL_GEMINI_FALLBACK", "1").strip().lower() not in ("0", "false", "off")
        self.fallback_chain = gemini_fallback_chain(clean) if (auto_fallback and env_fb) else [clean]
        if not self.fallback_chain:
            self.fallback_chain = [GEMINI_FREE_FALLBACK_MODELS[0]]
        self.primary_model = self.fallback_chain[0]
        # Start on the first non-cooldown model in the chain if fallback is enabled.
        initial = (
            _FALLBACK_TRACKER.ordered_candidates(self.fallback_chain)[0]
            if len(self.fallback_chain) > 1
            else self.primary_model
        )
        self.model = initial
        self.name = f"gemini:{self.model}"
        self._key = api_key
        self.base_url = base_url
        self._thinking_mode = thinking
        self._thinking_by_model: dict[str, dict | None] = {}
        # Flash models think by default; for a control loop latency matters more.
        self.thinking = self._thinking_for(self.model)
        self.timing = StreamTiming()
        self.first_token_timeout_s = (
            float(first_token_timeout_s) if first_token_timeout_s is not None else _env_timeout_s()
        )
        self.persist_status = persist_status
        self.status_path = status_path
        self.on_model_switch = on_model_switch
        self.last_switch_notice: str = ""
        if self.persist_status and len(self.fallback_chain) > 1:
            _FALLBACK_TRACKER.mark_active(
                self.model,
                configured=self.configured_model,
                persist=True,
                status_path=self.status_path,
            )

    def _thinking_for(self, model: str) -> dict | None:
        if model in self._thinking_by_model:
            return self._thinking_by_model[model]
        val = default_thinking(model) if self._thinking_mode == "auto" else self._thinking_mode
        self._thinking_by_model[model] = val
        return val

    @property
    def active_rank(self) -> int:
        return (
            GEMINI_FREE_FALLBACK_MODELS.index(self.model) + 1
            if self.model in GEMINI_FREE_FALLBACK_MODELS
            else 1
        )

    @property
    def is_fallback_active(self) -> bool:
        return self.model != self.primary_model

    async def _stream_single_model(
        self,
        model: str,
        messages: list[Message],
        images: Sequence[Frame],
        tools: Sequence[ToolSpec],
        max_tokens: int,
        use_first_token_timeout: bool,
    ) -> AsyncIterator[str]:
        url = f"{self.base_url}/models/{model}:streamGenerateContent?alt=sse"
        headers = {"x-goog-api-key": self._key, "content-type": "application/json"}
        thinking = self._thinking_for(model)
        self.model = model
        self.name = f"gemini:{model}"
        self.thinking = thinking
        self.timing = StreamTiming()
        payload = build_payload(messages, images, max_tokens, thinking, model=model)
        planner = has_planner_tools(tools)
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {"name": t.name, "description": t.description, "parametersJsonSchema": t.parameters}
                        for t in tools
                    ]
                }
            ]
        if planner:
            payload["toolConfig"] = {"functionCallingConfig": {"mode": "ANY"}}
        retried = False
        while True:
            yielded = False
            calls = []
            finished = False
            try:
                raw_iter = sse_json(
                    url,
                    headers=headers,
                    payload=payload,
                    timing=self.timing,
                    base_url=self.base_url,
                    model_spec=f"gemini:{model}",
                ).__aiter__()
                first_event = True
                while True:
                    try:
                        if first_event and use_first_token_timeout and self.first_token_timeout_s > 0:
                            async with asyncio.timeout(self.first_token_timeout_s):
                                ev = await raw_iter.__anext__()
                        else:
                            ev = await raw_iter.__anext__()
                    except StopAsyncIteration:
                        break
                    first_event = False
                    if "error" in ev:
                        err_obj = ev["error"]
                        err_code = err_obj.get("code") if isinstance(err_obj, Mapping) else None
                        status_int = err_code if isinstance(err_code, int) else None
                        raise ProviderError(
                            f"Gemini error: {stream_error_text(err_obj)}",
                            status=status_int,
                        )
                    for cand in ev.get("candidates", []):
                        for part in cand.get("content", {}).get("parts", []):
                            if planner:
                                if "functionCall" in part and not part.get("thought"):
                                    call = part["functionCall"]
                                    calls.append((call.get("name"), call.get("args")))
                                    self.timing.mark_token()
                                    yielded = True
                                continue
                            text = part.get("text")
                            if text and not part.get("thought"):
                                self.timing.mark_token()
                                # Any output rules out retrying the first request.
                                # Only a nonblank reply confirms the fallback.
                                if not yielded:
                                    yielded = not retried or not text.isspace()
                                yield text
                        if cand.get("finishReason"):
                            finished = cand["finishReason"] == "STOP"
                        if cand.get("finishReason") == "MAX_TOKENS":
                            self.timing.truncated = True
                    usage = ev.get("usageMetadata")
                    if usage:
                        self.timing.input_tokens = usage.get("promptTokenCount")
                        self.timing.output_tokens = usage.get("candidatesTokenCount")
                        cached = usage.get("cachedContentTokenCount")
                        if isinstance(cached, int) and not isinstance(cached, bool) and cached >= 0:
                            self.timing.cached_tokens = cached
            except ProviderError as exc:
                # Some models reject a thinking setting with HTTP 400: drop it
                # once and retry, reusing the frames encoded for this turn.
                if (
                    not yielded
                    and not retried
                    and is_thinking_rejection(exc)
                    and _drop_thinking_for_retry(payload, exc)
                ):
                    retried = True
                    self.timing = StreamTiming()
                    continue
                raise
            # An empty or blocked reply yields nothing: the loop ends the turn
            # with "the planner returned no text" (public #1064, #1165).
            if retried and yielded:
                self._thinking_by_model[model] = None
                self.thinking = None
            self.timing.mark_done()
            if planner:
                yield commands(calls, finished and not self.timing.truncated)
            return

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        if not self._key:
            raise ProviderError("no Gemini API key (set GEMINI_API_KEY)")

        use_fallback = len(self.fallback_chain) > 1
        candidates = (
            _FALLBACK_TRACKER.ordered_candidates(self.fallback_chain)
            if use_fallback
            else list(self.fallback_chain)
        )
        last_exc: Exception | None = None
        for idx, cand in enumerate(candidates):
            yielded_any = False
            try:
                async for chunk in self._stream_single_model(
                    cand,
                    messages,
                    images,
                    tools,
                    max_tokens,
                    use_first_token_timeout=use_fallback,
                ):
                    if not yielded_any:
                        yielded_any = True
                        if use_fallback:
                            _FALLBACK_TRACKER.mark_active(
                                cand,
                                configured=self.configured_model,
                                persist=self.persist_status,
                                status_path=self.status_path,
                            )
                    yield chunk
                if use_fallback and not yielded_any:
                    _FALLBACK_TRACKER.mark_active(
                        cand,
                        configured=self.configured_model,
                        persist=self.persist_status,
                        status_path=self.status_path,
                    )
                return
            except (ProviderError, TimeoutError, httpx.TimeoutException) as exc:
                if yielded_any or not use_fallback:
                    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                        raise ProviderError(f"Gemini ({cand}) timed out after {self.first_token_timeout_s:g}s") from exc
                    raise
                classified = _classify_fallback_error(exc, self.first_token_timeout_s)
                if classified is None:
                    raise
                state_code, reason_label, cooldown_s = classified
                last_exc = exc
                next_model = candidates[idx + 1] if idx + 1 < len(candidates) else None
                _FALLBACK_TRACKER.mark_failed(
                    cand,
                    state_code,
                    reason_label,
                    cooldown_s,
                    next_model=next_model,
                    configured=self.configured_model,
                    persist=self.persist_status,
                    status_path=self.status_path,
                )
                if next_model is not None:
                    notice = f"สลับโมเดลสำรองอัตโนมัติ: {cand} → {next_model} ({reason_label})"
                    self.last_switch_notice = notice
                    print(f"[gemini-fallback] {cand} -> {next_model} ({reason_label})", file=sys.stderr, flush=True)
                    if self.on_model_switch is not None:
                        try:
                            self.on_model_switch(cand, next_model, reason_label)
                        except Exception:
                            pass
                    continue
                break

        detail = str(last_exc) if last_exc else "all fallback models unavailable"
        raise ProviderError(
            f"Gemini auto-fallback exhausted all {len(candidates)} models (last: {detail})"
        )


def create(model: str, config) -> GeminiProvider:
    return GeminiProvider(
        model,
        config.api_key("gemini"),
        config.base_url("gemini"),
        auto_fallback=True,
        persist_status=True,
    )
