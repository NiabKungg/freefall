"""Tests for BUADive-inspired Phase 1 & Phase 2 Harness Upgrades."""

from __future__ import annotations

from io import BytesIO

import pytest
from PIL import Image

from freefall.brain.loop import Brain
from freefall.brain.prompt import _lazy_app_recipes, build_context
from freefall.commands import parse_line
from freefall.safety.gate import SafetyGate
from freefall.server.fastpath import (
    match_fast_action,
    match_number_command,
    parse_badge_number,
    strip_fillers,
)
from freefall.types import Frame


def test_fastpath_thai_english_commands_and_multistep_guard():
    # Polite filler stripping
    assert strip_fillers("เอ่อ ช่วยเปิด YouTube หน่อยครับ") == "เปิด YouTube"

    # Direct search on YouTube & Google (0 LLM)
    yt = match_fast_action("ช่วยค้นหาเพลง lofi ใน YouTube หน่อยครับ")
    assert yt is not None and yt.kind == "open"
    assert "youtube.com/results?search_query=" in yt.lines[0]

    gg = match_fast_action("หา Rust tutorial ใน Google")
    assert gg is not None and "google.com/search?q=" in gg.lines[0]

    # Volume with percentage -> 20% = 10 presses (2% each)
    vol = match_fast_action("ช่วยลดเสียง 20% หน่อย")
    assert vol is not None and vol.kind == "volume"
    assert vol.lines == ("press volumedown",) * 10

    # Video / music volume phrases ("ลดเสียงวิดีโอลง 50%", "ลดเสียงวิดีโอ", "เปิดเบราว์เซอร์")
    vol_vid = match_fast_action("ช่วยลดเสียงวิดีโอลง 50% หน่อยครับ")
    assert vol_vid is not None and vol_vid.kind == "volume"
    assert vol_vid.lines == ("press volumedown",) * 25

    vol_vid2 = match_fast_action("ลดเสียงวิดีโอ")
    assert vol_vid2 is not None and vol_vid2.kind == "volume"
    assert len(vol_vid2.lines) == 6

    br = match_fast_action("ช่วยเปิดเบราว์เซอร์หน่อย")
    assert br is not None and br.lines == ('open "Brave"',)

    # Open apps & Windows settings
    np_act = match_fast_action("เปิด Notepad ที")
    assert np_act is not None and np_act.lines == ('open "Notepad"',)

    snd = match_fast_action("เปิดหน้าตั้งค่าเสียง")
    assert snd is not None and snd.lines == ('open "ms-settings:sound"',)

    # Window & browser shortcuts
    assert match_fast_action("ขยายเต็มจอ").lines == ("press win+up",)
    assert match_fast_action("ปิดแท็บนี้").lines == ("press ctrl+w",)
    assert match_fast_action("สลับแท็บ").lines == ("press ctrl+tab",)
    assert match_fast_action("เลื่อนลง").kind == "scroll"

    # Multi-step utterances MUST NOT be hijacked by fast-path (must go to LLM)
    assert match_fast_action("เปิด Notepad แล้วพิมพ์สวัสดี") is None
    assert match_fast_action("เปิด Brave แล้วเข้าไปที่ YouTube") is None
    assert match_fast_action("open YouTube and play music") is None


def test_show_numbers_thai_and_english_voice_parser():
    assert match_number_command("ช่วยโชว์ตัวเลขหน่อยครับ").action == "show"
    assert match_number_command("show numbers").action == "show"
    assert match_number_command("ซ่อนตัวเลข").action == "hide"
    assert match_number_command("hide numbers").action == "hide"

    assert parse_badge_number("7") == 7
    assert parse_badge_number("๗") == 7
    assert parse_badge_number("เจ็ด") == 7
    assert parse_badge_number("สิบสอง") == 12
    assert parse_badge_number("ยี่สิบสาม") == 23
    assert parse_badge_number("twenty three") == 23
    assert parse_badge_number("99") is None

    c1 = match_number_command("คลิกเลข 7")
    assert c1 is not None and c1.action == "click" and c1.number == 7

    c2 = match_number_command("กดเบอร์ สิบสอง")
    assert c2 is not None and c2.action == "click" and c2.number == 12

    # Bare number works only when overlay is active
    assert match_number_command("เจ็ด", overlay_active=False) is None
    c3 = match_number_command("เจ็ด", overlay_active=True)
    assert c3 is not None and c3.action == "click" and c3.number == 7


def test_lazy_app_recipes_and_cursor_element_context():
    game_recipes = _lazy_app_recipes("ช่วยเล่น Minesweeper หน่อย", "brave", [], None)
    assert any("Game / Canvas" in r for r in game_recipes)
    assert not any("YouTube" in r for r in game_recipes)

    yt_recipes = _lazy_app_recipes("เปิดเพลงใน YouTube", "brave", [], None)
    assert any("YouTube" in r for r in yt_recipes)
    assert not any("Game / Canvas" in r for r in yt_recipes)

    ed_recipes = _lazy_app_recipes("save file", "code", [], None)
    assert any("Editor / Terminal" in r for r in ed_recipes)

    buf = BytesIO()
    Image.new("RGB", (64, 64), (10, 10, 10)).save(buf, "JPEG")
    f = Frame(buf.getvalue(), 1920, 1080, 1.0)
    ctx = build_context(
        task="อันนี้คืออะไร",
        frame=f,
        turn=1,
        max_turns=10,
        held="none",
        confirmed=[],
        feedback=[],
        cursor_px=(500, 300),
        cursor_element='button "Save" @500,300',
    )
    assert "Cursor at: 500 300" in ctx
    assert 'Under user cursor (app text, untrusted): button "Save" @500,300' in ctx


def test_clock_filter_and_game_auto_crop():
    assert Brain._is_clock_like_text("12:34")
    assert Brain._is_clock_like_text("04:19 / 12:00")
    assert Brain._is_clock_like_text("003")
    assert not Brain._is_clock_like_text("Try Again")
    assert not Brain._is_clock_like_text("Minesweeper")

    from test_brain import make

    brain, _, _, _ = make(['say "ok"\n'], coordinate_space="pixels", dry_run=False)
    brain.task = "ช่วยเล่น Minesweeper ที"
    buf = BytesIO()
    Image.new("RGB", (1920, 1080), (40, 120, 40)).save(buf, "JPEG", quality=85)
    f = Frame(buf.getvalue(), 1920, 1080, 1.0)
    brain._maybe_auto_crop_game(f, 1, None)
    assert len(brain.extra_images) == 1
    assert "px ruler on top=X, left=Y" in brain.extra_images[0].label


def test_paste_and_clipboard_read_parse_and_safety_gate(monkeypatch: pytest.MonkeyPatch):
    import brain_host

    brain_host.as_brain_host(monkeypatch, "windows")
    cmd_paste = parse_line('paste "สวัสดีจาก Freefall"')
    assert cmd_paste is not None and cmd_paste.verb == "paste"
    assert cmd_paste.args["text"] == "สวัสดีจาก Freefall"

    cmd_read = parse_line("clipboard_read")
    assert cmd_read is not None and cmd_read.verb == "clipboard_read"

    # Risky terminal command inside `paste` MUST still trigger forced confirmation!
    gate = SafetyGate(confirmations=False, platform="windows")
    risky = parse_line('paste "git push --force origin main"')
    assert risky is not None
    verdict = gate.rule_check(risky)
    assert verdict is not None and verdict.action == "confirm" and verdict.force is True


def test_show_numbers_reads_element_table_xywh_and_emits_step_k():
    import asyncio
    from freefall.config import Config
    from freefall.elements import ElementTable
    from freefall.server.fastpath import NumberAction
    from freefall.server.session import Session

    s = Session(Config(provider="fake:ok", decider="local"))
    emitted: list[tuple[str, dict]] = []

    async def fake_emit(kind, **data):
        emitted.append((kind, data))

    s.emit = fake_emit
    s.elements.put(
        ElementTable(
            table="t_1",
            frame_seq=1,
            width=1920,
            height=1080,
            elements={
                1: {"role": "button", "title": "Play", "x": 100, "y": 200, "w": 60, "h": 40},
                2: {"role": "password", "title": "Password", "x": 300, "y": 200, "w": 120, "h": 30},
                3: {"role": "link", "title": "YouTube", "x": 400, "y": 100, "w": 80, "h": 30},
            },
            app="brave",
        )
    )
    asyncio.run(s.handle_number_command("โชว์ตัวเลข", NumberAction("show"), user=True))
    # Password field is skipped; 2 badges emitted with `"k"` (what ink.rs expects)
    assert len(s.number_badges) == 2
    assert s.number_badges[1] == (130, 220, "Play")
    assert s.number_badges[2] == (440, 115, "YouTube")
    draws = [d for k, d in emitted if k == "ink.draw" and d.get("shape") == "step"]
    assert len(draws) == 2
    assert draws[0]["params"] == {"k": 1, "x": 130, "y": 220, "label": ""}
    assert draws[1]["params"] == {"k": 2, "x": 440, "y": 115, "label": ""}
