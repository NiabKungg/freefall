"""Pluggable speech-to-text. Specs:

  openai:<model>          OpenAI /v1/audio/transcriptions (e.g. gpt-4o-mini-transcribe)
  groq:<model>            any OpenAI-compatible transcription endpoint via base_urls
  gemini:<model>          Google Gemini generateContent with inline WAV audio
  whisper-local[:<model>] a Whisper server on this Mac (whisper.cpp or faster-whisper),
                          loopback only: the audio never leaves the machine (README: Voice that stays on your Mac)
  hex[:<model>]           local Hex CLI GPU transcription (e.g. hex:qwen3_asr_1_7b), on-device, no key
  openai-compatible:<model> a local or self-hosted server; the key is optional
  deepseek:asr            DeepSeek /v1/tools/asr (one model, up to 120 s per request;
                          only when DeepSeek is the model, see cli.serve_notes)
  parakeet:v3, canary:180m-flash, whisper:small, whisper:turbo
                          a speech model on this computer, no key (audio/local_speech.py)
  fake:<text>             returns fixed text (tests)

`stt_language` (config, `--stt-language`) is an ISO 639-1 code such as "es"
sent as the transcription `language` (Gemini: named in its prompt); empty
means the service detects it.
"""

from __future__ import annotations

import asyncio
import base64
import io
import ipaddress
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path
from typing import Protocol

import httpx

from ..config import Config, split_spec
from ..platforms import THIS_COMPUTER
from ..providers import _http
from ..providers._http import _safe_error_text
from ..providers.gemini import default_thinking, is_thinking_rejection, supports_temperature
from ..redact import redact

# LANGUAGES and voice_stays_local are still imported from here; they live
# where the brain can read them at start without the HTTP clients.
from .languages import LANGUAGES, language_name, normalize_language  # noqa: F401
from .local_speech import (  # noqa: F401
    HEX_VENDOR,
    LOCAL_VENDOR,
    LocalSpeechError,
    LocalTranscription,
    is_local,
    voice_stays_local,
)


def client(base_url: str = "") -> httpx.AsyncClient:
    return _http.client(base_url)


LOCAL_RATE = 16000  # what Whisper models take; resampling here keeps the server simple
LOCAL_DEFAULT_MODEL = "whisper-1"  # whisper.cpp ignores the name; faster-whisper servers want a real one


VENDOR_LABELS = {"openai": "OpenAI", "groq": "Groq", "deepseek": "DeepSeek", "gemini": "Gemini"}


class MissingSTTKey(RuntimeError):
    """The configured speech-to-text vendor has no key."""

    def __init__(self, name: str):
        super().__init__(f"no API key for STT {name}")
        vendor = split_spec(name)[0]
        self.vendor_label = VENDOR_LABELS.get(vendor, vendor)


def missing_key(stt: object) -> bool:
    """True when `stt` would refuse every utterance for want of a key, so a
    caller can say so before recording instead of after each utterance.
    Local, scripted and keyless backends have no key to miss. The backends'
    own transcribe() checks the same `key_missing`, so the two never disagree."""
    return getattr(stt, "key_missing", False) is True


class STT(Protocol):
    name: str

    async def transcribe(self, pcm: bytes, rate: int) -> str: ...


def pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


# Common Whisper silence hallucinations (Thai & English).
_HALLUCINATION_PHRASES = frozenset(
    {
        "thank you for watching",
        "thanks for watching",
        "please subscribe",
        "subtitles by",
        "amara.org",
        "ขอบคุณที่รับชม",
        "ขอบคุณครับที่รับชม",
        "ขอบคุณค่ะที่รับชม",
        "ขอบคุณที่ติดตาม",
        "โปรดกดติดตาม",
        "โปรดติดตามตอนต่อไป",
        "โปรดติดตามตอนต่อไปนะครับ",
        "โปรดติดตามตอนต่อไปนะคะ",
        "อย่าลืมกดติดตาม",
    }
)


def normalize_pcm16(pcm: bytes, target_peak: float = 0.72, max_gain: float = 6.0) -> bytes:
    """Boost quiet microphone recordings (e.g. peak 10-14%) so Whisper does not
    hallucinate foreign languages, without amplifying pure silence/fan noise."""
    n = len(pcm) // 2
    if n == 0:
        return pcm
    samples = struct.unpack(f"<{n}h", pcm[: n * 2])
    peak = max(abs(s) for s in samples)
    # Ignore near-silence (< ~1.2% full scale) so background hum is never amplified.
    if peak < 400:
        return pcm
    desired = int(32767 * target_peak)
    if peak >= desired:
        return pcm
    gain = min(max_gain, desired / peak)
    if gain <= 1.15:
        return pcm
    boosted = [max(-32768, min(32767, int(round(s * gain)))) for s in samples]
    return struct.pack(f"<{n}h", *boosted)


_REPEAT_HALLUCINATION_RE = re.compile(r"^(.{1,6})\1{2,}$")


def is_thai_or_english(text: str) -> bool:
    """True when `text` consists primarily of Thai (U+0E00..U+0E7F) and/or ASCII
    English letters, rejecting Russian (Cyrillic), Icelandic, CJK, Arabic, and
    repeated-syllable speaker-echo hallucinations (e.g. 'การการการการ')."""
    cleaned = text.strip()
    if not cleaned:
        return False
    low = cleaned.lower().strip(".!?, ")
    if low in _HALLUCINATION_PHRASES:
        return False
    compact = re.sub(r"\s+", "", low)
    if len(compact) >= 4 and _REPEAT_HALLUCINATION_RE.match(compact):
        return False
    letters = [ch for ch in cleaned if ch.isalpha()]
    if not letters:
        return True
    allowed = sum(
        1 for ch in letters if ("\u0e00" <= ch <= "\u0e7f") or ("a" <= ch <= "z") or ("A" <= ch <= "Z")
    )
    return (allowed / len(letters)) >= 0.85


# Local OpenAI-compatible servers (LiteLLM, vLLM, faster-whisper-server, ...)
# often run without a key, like the openai-compatible planner provider.
KEYLESS_VENDORS = {"openai-compatible"}


def _json_object(resp: httpx.Response, label: str) -> dict:
    try:
        data = resp.json()
    except ValueError:
        raise RuntimeError(f"{label} returned invalid JSON") from None
    if not isinstance(data, dict):
        raise RuntimeError(f"{label} returned unexpected JSON")
    return data


class OpenAITranscription:
    def __init__(
        self,
        model: str,
        api_key: str | None,
        base_url: str,
        vendor: str = "openai",
        language: str = "",
        prompt: str = "",
    ):
        self.model = model
        self.vendor = vendor
        self.name = f"{vendor}:{model}"
        self._key = api_key
        self.base_url = base_url
        self.language = normalize_language(language)
        self.prompt = (prompt or "").strip()
        self.last_ms = 0.0
        self.last_request: dict[str, str] = {}  # form fields of the last call (tests, logs); never the key

    def form(self) -> dict[str, str]:
        data = {"model": self.model, "response_format": "json"}
        if self.language:
            data["language"] = self.language
        if self.prompt:
            data["prompt"] = self.prompt
        return data

    @property
    def key_missing(self) -> bool:
        return not self._key and self.vendor not in KEYLESS_VENDORS

    async def _post_transcription(self, wav: bytes, language: str) -> str:
        data = {"model": self.model, "response_format": "json"}
        if language:
            data["language"] = language
        if self.prompt:
            data["prompt"] = self.prompt
        self.last_request = data
        resp = await client(self.base_url).post(
            f"{self.base_url}/audio/transcriptions",
            headers={"authorization": f"Bearer {self._key}"} if self._key else {},
            data=data,
            files={"file": ("audio.wav", wav, "audio/wav")},
            timeout=httpx.Timeout(30.0),
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"STT HTTP {resp.status_code}: {_safe_error_text(resp.content, 200)}")
        return (_json_object(resp, "STT").get("text") or "").strip()

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        if self.key_missing:
            raise MissingSTTKey(self.name)
        t0 = time.perf_counter()
        wav = pcm_to_wav(normalize_pcm16(pcm), rate)
        text = await self._post_transcription(wav, self.language)
        # Guard against Whisper hallucinating Russian/Icelandic/etc. when the
        # user only speaks Thai and English: retry once with the alternate
        # language ("th" <-> "en"), and drop any remaining foreign gibberish.
        if text and self.language in ("th", "en") and not is_thai_or_english(text):
            alt_lang = "en" if self.language == "th" else "th"
            retry = await self._post_transcription(wav, alt_lang)
            text = retry if (retry and is_thai_or_english(retry)) else ""
        elif text and self.language in ("th", "en") and text.lower().strip(".!?, ") in _HALLUCINATION_PHRASES:
            text = ""
        self.last_ms = (time.perf_counter() - t0) * 1000
        return text


class GeminiTranscription:
    _PROMPT = "Transcribe this audio verbatim. Return only the spoken words, or an empty string if there is no speech."

    def __init__(self, model: str, api_key: str | None, base_url: str, language: str = ""):
        self.model = (model or "gemini-3.5-flash-lite").removeprefix("models/")
        self.name = f"gemini:{self.model}"
        self._key = api_key
        self.base_url = base_url
        self.language = normalize_language(language)
        # The planner's lowest-latency setting; None once the model refused it.
        self._thinking = default_thinking(self.model)
        self.last_ms = 0.0

    @property
    def prompt(self) -> str:
        if not self.language:
            return self._PROMPT
        return f"The speaker uses {language_name(self.language)}. " + self._PROMPT

    @property
    def key_missing(self) -> bool:
        return not self._key

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        if self.key_missing:
            raise MissingSTTKey(self.name)
        audio_b64 = base64.b64encode(pcm_to_wav(pcm, rate)).decode("ascii")
        while True:
            # Thinking counts toward maxOutputTokens: room for it and the words.
            gen: dict = {"maxOutputTokens": 1024}
            # Same rule as the planner: no temperature for models that deprecate it.
            if supports_temperature(self.model):
                gen["temperature"] = 0.0
            thinking = self._thinking
            if thinking:
                gen["thinkingConfig"] = dict(thinking)
            payload = {
                "contents": [
                    {
                        "role": "user",
                        "parts": [
                            {"inline_data": {"mime_type": "audio/wav", "data": audio_b64}},
                            {"text": self.prompt},
                        ],
                    }
                ],
                "generationConfig": gen,
            }
            t0 = time.perf_counter()
            resp = await client(self.base_url).post(
                f"{self.base_url}/models/{self.model}:generateContent",
                headers={"x-goog-api-key": self._key, "content-type": "application/json"},
                json=payload,
                timeout=httpx.Timeout(30.0),
            )
            self.last_ms = (time.perf_counter() - t0) * 1000
            if resp.status_code < 400:
                break
            error = RuntimeError(f"STT HTTP {resp.status_code}: {_safe_error_text(resp.content, 200)}")
            # Same rule as the planner: drop thinking for good, only when the
            # 400 is about it. A bad key or region is reported as is.
            if thinking and is_thinking_rejection(error):
                self._thinking = None
                continue
            raise error
        # Candidates are alternative transcripts. Only parts within one answer belong together.
        candidates = _json_object(resp, "STT").get("candidates") or []
        if not isinstance(candidates, list):
            return ""
        cut = False
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            cut = cut or candidate.get("finishReason") == "MAX_TOKENS"
            parts = (candidate.get("content") or {}).get("parts") or []
            text = "".join(
                part["text"]
                for part in parts
                if isinstance(part, dict)
                and isinstance(part.get("text"), str)
                and part["text"]
                and not part.get("thought")
            ).strip()
            if text:
                # A transcript cut off at the output limit could be the start
                # of a different command ("delete the draft" ... "s folder").
                if candidate.get("finishReason") == "MAX_TOKENS":
                    raise RuntimeError("Gemini cut off the transcription at the output limit")
                return text
        if cut:
            # The limit was spent before any text (thinking): not silence.
            raise RuntimeError("Gemini cut off the transcription at the output limit")
        return ""


class LocalURLError(ValueError):
    """The local speech-to-text URL is not a loopback address."""


def loopback_url(url: str) -> str:
    """The base URL if it points at this Mac's loopback interface, else raise.

    Only literal 127.0.0.0/8 or ::1 pass: a name such as "localhost" could be
    pointed elsewhere in /etc/hosts, and anything else would send the audio
    off the Mac."""
    try:
        u = httpx.URL(url)
    except Exception as exc:
        raise LocalURLError(f"bad local speech-to-text URL {url!r}") from exc
    if u.scheme not in {"http", "https"} or not u.host:
        raise LocalURLError(f"local speech-to-text URL must be http://127.0.0.1:PORT/v1, got {url!r}")
    try:
        ok = ipaddress.ip_address(u.host).is_loopback
    except ValueError:
        ok = False
    if not ok:
        raise LocalURLError(
            f"local speech-to-text must listen on 127.0.0.1 ({THIS_COMPUTER} only), got host {u.host!r}"
        )
    if u.userinfo:
        raise LocalURLError("local speech-to-text URL must not carry a user name or password")
    return str(u).rstrip("/")


def safe_url(url: str) -> str:
    """`url` as scheme://host:port/path: no user name, password, query or
    fragment, any of which can hold a credential. "(URL hidden)" when it
    does not parse into a host."""
    try:
        u = httpx.URL(url)
        if not u.host:
            raise ValueError(url)
        port = f":{u.port}" if u.port else ""
        host = f"[{u.host}]" if ":" in u.host else u.host
        return f"{u.scheme}://{host}{port}{u.path.rstrip('/')}"
    except Exception:
        return "(URL hidden)"


def _credential_free(match: re.Match[str]) -> str:
    """A URL found in a reason: reduced to safe_url when it has a user name,
    query or fragment; kept as written otherwise (a placeholder such as
    http://127.0.0.1:PORT/v1 does not parse, and holds nothing to hide)."""
    url = match.group(0)
    return safe_url(url) if any(c in url for c in "@?#") else url


def setting_detail(detail: str, raw_url: str) -> str:
    """A refused speech setting's reason, safe for brain.log and last_error:
    the configured URL (quoted or not) and any other URL in it reduced to
    safe_url, then configured keys and token shapes redacted."""
    if raw_url:
        detail = detail.replace(repr(raw_url), repr(safe_url(raw_url))).replace(raw_url, safe_url(raw_url))
    detail = re.sub(r"\b[A-Za-z][A-Za-z0-9+.\-]*://[^\s'\"<>]+", _credential_free, detail)
    return redact(detail)


class LocalWhisper(OpenAITranscription):
    """OpenAI-compatible transcription on a Whisper server bound to loopback.

    Audio stays on this Mac: the URL must be 127.0.0.1 or ::1, redirects are
    refused (never followed), proxy settings from the environment are ignored
    (a proxy would carry the audio off the Mac), and no key is sent."""

    def __init__(self, model: str, base_url: str, language: str = "", timeout_s: float = 60.0, prompt: str = ""):
        super().__init__(model or LOCAL_DEFAULT_MODEL, None, loopback_url(base_url), LOCAL_VENDOR, language, prompt)
        self.timeout_s = timeout_s

    @property
    def key_missing(self) -> bool:
        return False  # a Whisper server on this Mac takes no key

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=httpx.Timeout(self.timeout_s, connect=2.0)
        )

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        from .sources import resample

        t0 = time.perf_counter()
        data = self.form()
        self.last_request = data
        wav = pcm_to_wav(resample(normalize_pcm16(pcm), rate, LOCAL_RATE), LOCAL_RATE)
        url = f"{self.base_url}/audio/transcriptions"
        try:
            async with self._client() as c:
                resp = await c.post(url, data=data, files={"file": ("audio.wav", wav, "audio/wav")})
        except httpx.TransportError as exc:
            # The message is the whole hint the app's 40-character overlay
            # shows; brain.log gets the detail. Only the loopback host and
            # port are named, never the URL's path or query.
            where = httpx.URL(self.base_url).netloc.decode("ascii")
            raise LocalSpeechError(
                "No local Whisper server. See Settings.",
                f"No local Whisper server answers at {where} ({type(exc).__name__}). Start it as in "
                "the README section Voice that stays on your Mac, pick a speech model on this Mac, or turn off Voice stays on this Mac "
                "in Settings > Voice.",
            ) from exc
        self.last_ms = (time.perf_counter() - t0) * 1000
        if resp.is_redirect or 300 <= resp.status_code < 400:
            # The audio reached the loopback server; only the redirect is not followed.
            raise LocalSpeechError(
                f"Local Whisper redirected (HTTP {resp.status_code}).",
                f"Local Whisper redirected (HTTP {resp.status_code}); not followed.",
            )
        if resp.status_code >= 400:
            # No server text: it can echo the transcript or the request.
            raise LocalSpeechError(
                f"Local Whisper error (HTTP {resp.status_code}).",
                f"Local Whisper error (HTTP {resp.status_code}). Try again or type.",
            )
        try:
            return (resp.json().get("text") or "").strip()
        except (ValueError, AttributeError):
            raise LocalSpeechError(
                "Local Whisper answer unreadable.", "Local Whisper returned an unreadable answer."
            ) from None


async def probe_local(base_url: str, timeout_s: float = 1.0) -> str:
    """Does a local Whisper server answer? Plain words, never raises.

    Asks for a tiny GET (the model list when the server has one, else its
    front page); sends no audio. Same loopback, no-redirect, no-proxy rules."""
    try:
        base = loopback_url(base_url)
    except LocalURLError as exc:
        return f"REFUSED: {setting_detail(str(exc), base_url)}"
    shown = safe_url(base)
    origin = str(httpx.URL(base).copy_with(path="/", query=None, fragment=None))
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=timeout_s) as c:
        for url in (f"{base}/models", origin):
            try:
                r = await c.get(url)
            except httpx.TransportError:
                return f"not running ({shown})"
            if r.is_redirect:
                return f"REFUSED: {safe_url(url)} redirects elsewhere"
            if r.status_code < 400:
                return f"answers at {shown}"
    return f"answers at {shown} (HTTP {r.status_code} on GET; transcription not checked)"


class AudioTooLong(RuntimeError):
    """The speech service takes shorter audio than this. Nothing was sent."""

    def __init__(self, vendor_label: str, seconds: float, limit_s: float):
        super().__init__(
            f"{vendor_label} speech-to-text takes at most {limit_s:.0f} s at a time; "
            f"this was {math.ceil(seconds)} s, so nothing was sent"
        )
        self.vendor_label, self.seconds, self.limit_s = vendor_label, seconds, limit_s


def pcm_seconds(pcm: bytes, rate: int) -> float:
    """Length of 16-bit mono PCM."""
    return len(pcm) / (2 * rate) if rate > 0 else 0.0


class DeepSeekTranscription:
    """The endpoint has no model field and detects the language itself."""

    MAX_SECONDS = 120.0  # DeepSeek's per-request audio cap

    def __init__(self, api_key: str | None, base_url: str):
        self.name = "deepseek:asr"
        self._key = api_key
        # The planner accepts a base address that already ends in the version
        # segment. The speech route below adds that segment, so it comes off
        # here first or the request goes to a doubled path (issue 3275).
        self.base_url = base_url.rstrip("/").removesuffix("/v1")
        self.last_ms = 0.0

    @property
    def key_missing(self) -> bool:
        return not self._key

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        if self.key_missing:
            raise MissingSTTKey(self.name)
        # Checked before upload: a longer recording would only come back as an
        # error after leaving the Mac. (Push to talk can run past 2 minutes.)
        if (seconds := pcm_seconds(pcm, rate)) > self.MAX_SECONDS:
            raise AudioTooLong("DeepSeek", seconds, self.MAX_SECONDS)
        t0 = time.perf_counter()
        resp = await client(self.base_url).post(
            f"{self.base_url}/v1/tools/asr",
            headers={"authorization": f"Bearer {self._key}"},
            files={"file": ("audio.wav", pcm_to_wav(pcm, rate), "audio/wav")},
            timeout=httpx.Timeout(30.0),
        )
        self.last_ms = (time.perf_counter() - t0) * 1000
        if resp.status_code >= 400:
            raise RuntimeError(f"STT HTTP {resp.status_code}: {_safe_error_text(resp.content, 200)}")
        return (_json_object(resp, "STT").get("text") or "").strip()


class SpeechOff(RuntimeError):
    """Push to talk is off: the planner runs on this computer and no speech
    model was picked for it (public #1220, safety/egress.keep_local)."""


class OffSTT:
    """stt = "off": refuses every utterance before any audio goes anywhere."""

    name = "off"

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        raise SpeechOff("push to talk is off: pick a speech model on this computer, or set stt")


class FakeSTT:
    def __init__(self, text: str = ""):
        self.text = text
        self.name = "fake"
        self.calls = 0

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        self.calls += 1
        # Partial transcripts grow with audio length, like a real recognizer.
        words = self.text.split()
        secs = len(pcm) / 2 / rate
        n = max(1, min(len(words), int(secs * 3)))
        return " ".join(words[:n])


class FallbackSTT:
    """Try `primary` first, and automatically fall back to `fallback` when the
    primary server fails, disconnects, or times out (for example `whisper-local`
    falling back to `groq:whisper-large-v3-turbo`)."""

    def __init__(self, primary: STT, fallback: STT):
        self.primary = primary
        self.fallback = fallback
        self.name = primary.name
        self.last_used = primary.name
        self.last_ms = 0.0
        self.last_fallback_reason = ""

    @property
    def key_missing(self) -> bool:
        return missing_key(self.primary) and missing_key(self.fallback)

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        self.last_fallback_reason = ""
        if missing_key(self.primary) and not missing_key(self.fallback):
            self.last_fallback_reason = f"{self.primary.name} key missing"
            text = await self.fallback.transcribe(pcm, rate)
            self.last_used = self.fallback.name
            self.last_ms = getattr(self.fallback, "last_ms", 0.0)
            return text
        try:
            text = await self.primary.transcribe(pcm, rate)
            self.last_used = self.primary.name
            self.last_ms = getattr(self.primary, "last_ms", 0.0)
            return text
        except (AudioTooLong, SpeechOff):
            raise
        except Exception as primary_exc:
            if missing_key(self.fallback):
                raise
            self.last_fallback_reason = f"{self.primary.name} failed ({type(primary_exc).__name__})"
            try:
                text = await self.fallback.transcribe(pcm, rate)
            except Exception:
                raise primary_exc from None
            self.last_used = self.fallback.name
            self.last_ms = getattr(self.fallback, "last_ms", 0.0)
            return text


HEX_DEFAULT_MODEL = "qwen3_asr_1_7b"


def find_hex_bin() -> str | None:
    """Locate the local Hex CLI executable (`hex.com` / `hex.exe` / `hex`)."""
    env_bin = (os.environ.get("FREEFALL_HEX_BIN") or "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for name in ("hex.com", "hex"):
        found = shutil.which(name)
        if found:
            return found
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        shim = Path(appdata) / "hex" / "bin" / "hex.com"
        if shim.is_file():
            return str(shim)
        versions_dir = Path(appdata) / "hex" / "versions"
        if versions_dir.is_dir():
            candidates = sorted(versions_dir.glob("*/hex.exe"), reverse=True)
            if candidates:
                return str(candidates[0])
        local_appdata = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        local_exe = Path(local_appdata) / "hex" / "hex.exe"
        if local_exe.is_file():
            return str(local_exe)
    elif sys.platform == "darwin":
        mac_bin = Path("/Applications/Hex.app/Contents/MacOS/hex")
        if mac_bin.is_file():
            return str(mac_bin)
    return None


def _parse_hex_json(raw: str) -> dict:
    """Extract the JSON object from `hex transcribe --json` stdout."""
    text = raw.strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except ValueError:
        start = text.rfind("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            try:
                data = json.loads(text[start : end + 1])
                return data if isinstance(data, dict) else {}
            except ValueError:
                pass
    raise LocalSpeechError("Hex answer unreadable.", f"Hex returned unreadable JSON: {text[:160]}")


class HexTranscription:
    """On-device GPU speech-to-text via the locally installed Hex CLI
    (e.g. `hex:qwen3_asr_1_7b`). Audio stays on this computer and requires no
    API key. Uses `hex transcribe --model <id> --json <wav>` which never pastes
    or writes to Hex History."""

    def __init__(
        self,
        model: str = HEX_DEFAULT_MODEL,
        language: str = "",
        bin_path: str | None = None,
        timeout_s: float = 25.0,
    ):
        self.model = (model or HEX_DEFAULT_MODEL).strip()
        self.name = f"{HEX_VENDOR}:{self.model}"
        self.language = normalize_language(language)
        self.bin_path = bin_path
        self.timeout_s = timeout_s
        self.last_ms = 0.0

    @property
    def key_missing(self) -> bool:
        return False

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        from .sources import resample

        exe = self.bin_path or find_hex_bin()
        if not exe:
            raise LocalSpeechError(
                "Hex CLI not found.",
                "Hex CLI was not found on this computer. Install Hex or set FREEFALL_HEX_BIN.",
            )
        t0 = time.perf_counter()
        wav = pcm_to_wav(resample(normalize_pcm16(pcm), rate, LOCAL_RATE), LOCAL_RATE)
        fd, tmp_name = tempfile.mkstemp(prefix="freefall-hex-", suffix=".wav")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(wav)
            cmd = [exe, "transcribe", "--model", self.model, "--json"]
            # Keeping Hex on its default "auto" language lets the warm Hex daemon
            # reuse the loaded GPU model (~1s vs ~6s) and natively handles Thai+English
            # code-switching. Only pass --language if explicitly forced or outside th/en.
            force_lang = os.environ.get("FREEFALL_HEX_FORCE_LANG", "").strip() == "1"
            if self.language and (force_lang or self.language not in ("th", "en")):
                cmd.extend(["--language", self.language])
            cmd.append(str(tmp_path))

            kwargs: dict = {
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

            proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
            try:
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=self.timeout_s)
            except TimeoutError:
                try:
                    proc.kill()
                    await proc.communicate()
                except Exception:
                    pass
                raise LocalSpeechError(
                    "Hex transcription timed out.",
                    f"Hex CLI ({self.model}) timed out after {self.timeout_s:.0f}s.",
                ) from None
        finally:
            tmp_path.unlink(missing_ok=True)

        self.last_ms = (time.perf_counter() - t0) * 1000
        stdout_text = stdout_b.decode("utf-8", errors="replace")
        stderr_text = stderr_b.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            detail = stderr_text or stdout_text.strip() or f"exit {proc.returncode}"
            raise LocalSpeechError(
                f"Hex transcription failed (exit {proc.returncode}).",
                f"Hex CLI ({self.model}) failed (exit {proc.returncode}): {detail[:200]}",
            )
        data = _parse_hex_json(stdout_text)
        text = (data.get("text") or "").strip()
        if text and self.language in ("th", "en") and not is_thai_or_english(text):
            return ""
        return text


def _make_single_stt(spec: str, config: Config) -> STT:
    vendor, model = split_spec(spec)
    language = getattr(config, "stt_language", "")
    prompt = getattr(config, "stt_prompt", "")
    if vendor == "fake":
        return FakeSTT(model)
    if vendor == "off":
        return OffSTT()
    if vendor == LOCAL_VENDOR:
        return LocalWhisper(model, config.base_url_unchecked(LOCAL_VENDOR), language, prompt=prompt)
    if vendor == HEX_VENDOR:
        return HexTranscription(model, language=language)
    if vendor in {"openai", "groq", "openai-compatible"}:
        return OpenAITranscription(model, config.api_key(vendor), config.base_url(vendor), vendor, language, prompt)
    if vendor == "deepseek":
        return DeepSeekTranscription(config.api_key("deepseek"), config.base_url("deepseek"))
    if is_local(spec):
        return LocalTranscription(spec, normalize_language(language))
    if vendor == "gemini":
        return GeminiTranscription(model, config.api_key("gemini"), config.base_url("gemini"), language)
    raise ValueError(f"unknown STT {spec!r}")


def make_stt(spec: str, config: Config) -> STT:
    primary = _make_single_stt(spec, config)
    raw_fallback = (getattr(config, "stt_fallback", "") or "").strip()
    if not raw_fallback or raw_fallback.lower() == "off":
        return primary
    chain = [s.strip() for s in raw_fallback.split(",") if s.strip() and s.strip().lower() != "off"]
    seen = {spec.strip()}
    backends: list[STT] = [primary]
    for fb_spec in chain:
        if fb_spec in seen:
            continue
        seen.add(fb_spec)
        backends.append(_make_single_stt(fb_spec, config))
    if len(backends) == 1:
        return primary
    # Fold right-to-left so backends[0] tries backends[1], which falls back to backends[2], ...
    cur = backends[-1]
    for prev in reversed(backends[:-1]):
        cur = FallbackSTT(prev, cur)
    return cur
