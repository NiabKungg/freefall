"""Tests for coding safety rules and STT auto-fallback."""

from __future__ import annotations

import asyncio

import pytest

from freefall.audio.local_speech import LocalSpeechError
from freefall.audio.stt import FallbackSTT, make_stt
from freefall.commands import parse_line
from freefall.config import Config, load_config
from freefall.safety.gate import SafetyGate, coding_risky_command


class _FailingSTT:
    name = "whisper-local:small"
    key_missing = False

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        raise LocalSpeechError("No local Whisper server.", "connection refused")


class _WorkingSTT:
    def __init__(self, name: str, reply: str, key_missing: bool = False):
        self.name = name
        self.reply = reply
        self.key_missing = key_missing
        self.last_ms = 42.0
        self.calls = 0

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        self.calls += 1
        return self.reply


def test_coding_risky_commands_require_forced_confirmation():
    for text, expected in [
        ("git push origin main", "git push"),
        ("git -C C:\\repo push --force", "git push"),
        ("git reset --hard HEAD~1", "git reset --hard"),
        ("git clean -fdx", "git clean"),
        ("rm temp.log", "deletes files"),
    ]:
        why = coding_risky_command(text)
        assert why is not None and expected in why, f"expected {expected} for {text!r}, got {why!r}"

    # Safe commands and ordinary prose must not trigger coding_risky_command.
    for safe in [
        "git status",
        "git commit -m 'update'",
        "git rm --cached secret.txt",
        "please delete the old comment in our model",
        "npm run build",
    ]:
        assert coding_risky_command(safe) is None, f"unexpected trigger for {safe!r}"


def test_safety_gate_text_rules_forces_confirm_on_git_push(monkeypatch: pytest.MonkeyPatch):
    import brain_host

    brain_host.as_brain_host(monkeypatch, "windows")
    gate = SafetyGate(confirmations=False, platform="windows")
    cmd = parse_line('type "git push origin main"')
    assert cmd is not None
    verdict = gate.rule_check(cmd)
    assert verdict is not None
    assert verdict.action == "confirm"
    assert verdict.force is True
    assert "git push" in verdict.reason


def test_fallback_stt_uses_fallback_when_primary_fails():
    primary = _FailingSTT()
    fallback = _WorkingSTT("groq:whisper-large-v3-turbo", "เปิด VS Code")
    stt = FallbackSTT(primary, fallback)
    result = asyncio.run(stt.transcribe(b"\x00\x00" * 1600, 16000))
    assert result == "เปิด VS Code"
    assert stt.last_used == "groq:whisper-large-v3-turbo"
    assert "whisper-local:small" in stt.last_fallback_reason
    assert fallback.calls == 1


def test_fallback_stt_stays_on_primary_when_healthy():
    primary = _WorkingSTT("whisper-local:small", "รันเทสต์เลย")
    fallback = _WorkingSTT("groq:whisper-large-v3-turbo", "should not be called")
    stt = FallbackSTT(primary, fallback)
    result = asyncio.run(stt.transcribe(b"\x00\x00" * 1600, 16000))
    assert result == "รันเทสต์เลย"
    assert stt.last_used == "whisper-local:small"
    assert fallback.calls == 0


def test_make_stt_wraps_with_fallback_when_configured(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    cfg = Config(stt="whisper-local:small", stt_fallback="groq:whisper-large-v3-turbo", stt_language="th")
    stt = make_stt(cfg.stt, cfg)
    assert isinstance(stt, FallbackSTT)
    assert stt.primary.name == "whisper-local:small"
    assert stt.fallback.name == "groq:whisper-large-v3-turbo"


def test_config_loads_stt_fallback_from_env(monkeypatch: pytest.MonkeyPatch, tmp_path):
    monkeypatch.setenv("FREEFALL_STT_FALLBACK", "groq:whisper-large-v3-turbo")
    cfg_file = tmp_path / "empty.toml"
    cfg_file.write_text("", encoding="utf-8")
    cfg = load_config(path=cfg_file)
    assert cfg.stt_fallback == "groq:whisper-large-v3-turbo"


def test_thai_english_script_guard_rejects_russian_and_hallucinations():
    from freefall.audio.stt import is_thai_or_english, normalize_pcm16
    import struct

    assert is_thai_or_english("เปิด Brave แล้วเข้า GitHub")
    assert is_thai_or_english("Open the notepad and type hello world")
    assert not is_thai_or_english("Привет мир")
    assert not is_thai_or_english("Þótti")
    assert not is_thai_or_english("ขอบคุณที่รับชม")
    assert not is_thai_or_english("Thank you for watching.")
    assert not is_thai_or_english("การการการการ")
    assert not is_thai_or_english("โปรดติดตามตอนต่อไป")

    # Quiet 10% signal gets boosted toward ~72% peak; pure silence stays untouched.
    quiet = struct.pack("<4h", 3200, -3200, 1600, -1600)
    boosted = struct.unpack("<4h", normalize_pcm16(quiet))
    assert max(abs(x) for x in boosted) > 15000

    silence = struct.pack("<4h", 50, -50, 20, -20)
    assert normalize_pcm16(silence) == silence


class _StubProvider:
    def __init__(self, reply: str, fail: bool = False):
        self.name = "openai-compatible:deepseek-v4.1-flash"
        self.reply = reply
        self.fail = fail
        self.calls = 0

    async def stream(self, messages, *, max_tokens: int = 160):
        self.calls += 1
        if self.fail:
            raise RuntimeError("network error")
        yield self.reply


def test_stt_refine_corrects_thai_english_mishearing_and_sanitizes():
    from freefall.audio.refine import refine_transcript, sanitize_refined

    cfg = Config(
        provider="openai-compatible:deepseek-v4.1-flash",
        stt_language="th",
        stt_prompt="เปิด Notepad, เปิด Brave, เปิด LINE",
        stt_refine=True,
    )
    stub = _StubProvider('Corrected: "เปิด Notepad แล้วพิมพ์สวัสดี"')
    res = asyncio.run(refine_transcript("เปิดหมดแผด แล้วพิมพ์สวัสดี", cfg, provider_override=stub))
    assert res.changed is True
    assert res.text == "เปิด Notepad แล้วพิมพ์สวัสดี"
    assert stub.calls == 1

    # Known Whisper hallucination dropped via EMPTY sentinel, while real commands
    # are NEVER erased even if the refiner erroneously outputs EMPTY.
    noise_stub = _StubProvider("EMPTY")
    res_noise = asyncio.run(refine_transcript("โปรดติดตามตอนต่อไป", cfg, provider_override=noise_stub))
    assert res_noise.text == ""
    assert res_noise.changed is True

    real_stub = _StubProvider("EMPTY")
    res_real = asyncio.run(
        refine_transcript("โอเค คลิกเข้าไปที่วิดีโอ 1 เดือนกับ iPhone Duo", cfg, provider_override=real_stub)
    )
    assert res_real.text == "โอเค คลิกเข้าไปที่วิดีโอ 1 เดือนกับ iPhone Duo"
    assert res_real.changed is False

    # Stop words bypass the LLM immediately.
    stop_stub = _StubProvider("should not run")
    res_stop = asyncio.run(refine_transcript("stop", cfg, provider_override=stop_stub))
    assert res_stop.text == "stop"
    assert stop_stub.calls == 0

    # Fail-open to raw transcript when LLM errors.
    fail_stub = _StubProvider("", fail=True)
    res_fail = asyncio.run(refine_transcript("เปิดหลาย", cfg, provider_override=fail_stub))
    assert res_fail.text == "เปิดหลาย"
    assert res_fail.changed is False

    # Bloated/chatty model reply is rejected in favor of raw transcript.
    raw = "เปิด Brave"
    bloated = "ได้ครับ เดี๋ยวผมจะทำการเปิดโปรแกรมเบราว์เซอร์ Brave ให้คุณทันทีเลยนะครับ กรุณารอสักครู่หนึ่งครับผม ขอบคุณที่ใช้บริการครับ" * 2
    assert sanitize_refined(raw, bloated, "th") == raw


def test_config_refuses_stt_refine_and_confirm_from_cwd(tmp_path):
    from freefall.config import CWD_CONFIG_UNTRUSTED

    assert "stt_refine" in CWD_CONFIG_UNTRUSTED
    assert "stt_refine_model" in CWD_CONFIG_UNTRUSTED
    assert "stt_confirm" in CWD_CONFIG_UNTRUSTED

    cfg_file = tmp_path / "user.toml"
    cfg_file.write_text("stt_refine = true\nstt_confirm = true\n", encoding="utf-8")
    cfg = load_config(path=cfg_file)
    assert cfg.stt_refine is True
    assert cfg.stt_confirm is True


def test_three_tier_stt_fallback_chain_and_smart_interrupt(monkeypatch: pytest.MonkeyPatch):
    from freefall.server.session import is_explicit_interrupt

    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    cfg = Config(
        stt="groq:whisper-large-v3",
        stt_fallback="groq:whisper-large-v3-turbo, whisper-local:large-v3-turbo",
        stt_language="th",
    )
    stt = make_stt(cfg.stt, cfg)
    assert isinstance(stt, FallbackSTT)
    assert stt.primary.name == "groq:whisper-large-v3"
    assert isinstance(stt.fallback, FallbackSTT)
    assert stt.fallback.primary.name == "groq:whisper-large-v3-turbo"
    assert stt.fallback.fallback.name == "whisper-local:large-v3-turbo"

    # Simulate tier 1 & tier 2 failing -> tier 3 succeeds.
    chain = FallbackSTT(_FailingSTT(), FallbackSTT(_FailingSTT(), _WorkingSTT("whisper-local:large-v3-turbo", "เปิด Brave")))
    assert asyncio.run(chain.transcribe(b"\x00\x00" * 1600, 16000)) == "เปิด Brave"

    # Ordinary follow-up does NOT interrupt; explicit cancel/correction DOES.
    assert not is_explicit_interrupt("เข้าไปที่ YouTube")
    assert not is_explicit_interrupt("ขยายหน้าจอให้เต็มจอ")
    assert is_explicit_interrupt("ไม่ใช่เปิด Notepad ขยาย Brave แทน")
    assert is_explicit_interrupt("อย่าเพิ่ง เอาเพลง Bruno Mars")
    assert is_explicit_interrupt("ยกเลิกก่อน")
    assert is_explicit_interrupt("stop and open VS Code")


def test_hex_local_stt_backend_and_privacy(monkeypatch: pytest.MonkeyPatch):
    from freefall.audio.local_speech import voice_stays_local
    from freefall.audio.stt import HexTranscription, _parse_hex_json, missing_key
    from freefall.cli import _key_vendor
    from freefall.safety.egress import stt_is_local

    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    cfg = Config(
        stt="hex:qwen3_asr_1_7b",
        stt_fallback="groq:whisper-large-v3-turbo",
        stt_language="th",
    )
    assert voice_stays_local(cfg) is True
    assert stt_is_local(cfg.stt, cfg) is True
    assert _key_vendor(cfg.stt) is None

    stt = make_stt(cfg.stt, cfg)
    assert isinstance(stt, FallbackSTT)
    assert isinstance(stt.primary, HexTranscription)
    assert stt.primary.name == "hex:qwen3_asr_1_7b"
    assert missing_key(stt.primary) is False
    assert stt.fallback.name == "groq:whisper-large-v3-turbo"

    # JSON parser tolerates leading log lines before the JSON payload.
    parsed = _parse_hex_json('info: warm model\n{"version": 6, "status": "transcript", "text": "เปิด YouTube"}')
    assert parsed["text"] == "เปิด YouTube"
