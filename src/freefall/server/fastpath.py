"""Zero-LLM Thai & English Fast-Path command router + Show Numbers voice parser.

Inspired by BUADive's `local.rs` and `numbers.rs`:
- Executes unambiguous single-step desktop/browser/media commands in <50 ms with
  zero LLM calls (saving latency and API quota).
- Never hijacks multi-step tasks ("เปิด YouTube แล้วค้นหา..." still goes to the LLM,
  except explicit single-step search like "ค้นหา <query> ใน YouTube").
- Parses `"โชว์ตัวเลข"` / `"show numbers"` -> `"คลิกเลข 7"` / `"click number 7"`
  using Thai digits, Arabic digits, Thai number words, and English number words.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import quote_plus

from ..commands import quote

MAX_NUMBER_BADGES = 40

# Multi-step connectors that indicate the user wants a multi-step LLM plan, not a
# single zero-LLM shortcut.
_MULTI_STEP_RE = re.compile(
    r"(?:แล้ว(?:ก็)?|จากนั้น|เสร็จแล้ว|พร้อม(?:กับ)?|ต่อด้วย|แล้วค่อย|"
    r"\band\s+then\b|\bthen\b|\band\b|[,;])",
    re.I,
)

# Polite / conversational Thai & English prefixes and suffixes stripped before matching.
# Thai polite verbs ("ช่วยเปิด", "ขอโชว์") have no space before the next Thai word.
_PREFIX_RE = re.compile(
    r"^(?:(?:เอ่อ|อ่า|อืม|โอเค|เค|นี่|ช่วย|ขอ|ลอง|กรุณา|รบกวน)[\s,!?.]*|"
    r"(?:hey\s+freefall|freefall|please|can\s+you|could\s+you|would\s+you|just|ok|okay)[\s,!?.]+)",
    re.I,
)
_SUFFIX_RE = re.compile(
    r"[\s,!?.]*(?:ให้หน่อย|ให้ที|หน่อย(?:นะ|ครับ|ค่ะ)?|ที(?:นะ|ครับ|ค่ะ)?|"
    r"ได้ไหม(?:ครับ|ค่ะ)?|ได้มั้ย(?:ครับ|ค่ะ)?|นะครับ|นะคะ|ครับ|ค่ะ|นะ|please)[.!?\s]*$",
    re.I,
)

# Canonical sites / Windows settings URIs / apps for fast-path open.
_SITE_ALIASES: dict[str, str] = {
    "youtube": "https://www.youtube.com",
    "ยูทูป": "https://www.youtube.com",
    "ยูทูบ": "https://www.youtube.com",
    "google": "https://www.google.com",
    "กูเกิล": "https://www.google.com",
    "กูเกิ้ล": "https://www.google.com",
    "github": "https://github.com",
    "กิตฮับ": "https://github.com",
    "gmail": "https://mail.google.com",
    "จีเมล": "https://mail.google.com",
    "facebook": "https://www.facebook.com",
    "เฟซบุ๊ก": "https://www.facebook.com",
    "เฟสบุ๊ค": "https://www.facebook.com",
    "chatgpt": "https://chatgpt.com",
    "gemini": "https://gemini.google.com",
}

_APP_ALIASES: dict[str, str] = {
    "notepad": "Notepad",
    "โน้ตแพด": "Notepad",
    "โน๊ตแพด": "Notepad",
    "brave": "Brave",
    "เบรฟ": "Brave",
    "เบราว์เซอร์": "Brave",
    "เบราเซอร์": "Brave",
    "browser": "Brave",
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "โครม": "Google Chrome",
    "edge": "Microsoft Edge",
    "microsoft edge": "Microsoft Edge",
    "เอดจ์": "Microsoft Edge",
    "line": "LINE",
    "ไลน์": "LINE",
    "discord": "Discord",
    "ดิสคอร์ด": "Discord",
    "vs code": "Visual Studio Code",
    "vscode": "Visual Studio Code",
    "code": "Visual Studio Code",
    "terminal": "Windows Terminal",
    "เทอร์มินัล": "Windows Terminal",
    "powershell": "PowerShell",
    "พาวเวอร์เชลล์": "PowerShell",
    "calculator": "Calculator",
    "เครื่องคิดเลข": "Calculator",
    "explorer": "Explorer",
    "file explorer": "Explorer",
    "โฟลเดอร์": "Explorer",
    "downloads": "Downloads",
    "ดาวน์โหลด": "Downloads",
    "desktop": "Desktop",
    "เดสก์ท็อป": "Desktop",
    "documents": "Documents",
    "เอกสาร": "Documents",
    "powertoys": "PowerToys",
    "paint": "Paint",
    "เพนต์": "Paint",
    "settings": "ms-settings:",
    "ตั้งค่า": "ms-settings:",
    "การตั้งค่า": "ms-settings:",
    "ตั้งค่าเสียง": "ms-settings:sound",
    "หน้าตั้งค่าเสียง": "ms-settings:sound",
    "sound settings": "ms-settings:sound",
    "ตั้งค่าบลูทูธ": "ms-settings:bluetooth",
    "bluetooth settings": "ms-settings:bluetooth",
    "ตั้งค่าจอ": "ms-settings:display",
    "ตั้งค่าหน้าจอ": "ms-settings:display",
    "display settings": "ms-settings:display",
    "ตั้งค่าไวไฟ": "ms-settings:network-wifi",
    "wifi settings": "ms-settings:network-wifi",
}

_SEARCH_ENDPOINTS: dict[str, str] = {
    "youtube": "https://www.youtube.com/results?search_query=",
    "ยูทูป": "https://www.youtube.com/results?search_query=",
    "ยูทูบ": "https://www.youtube.com/results?search_query=",
    "google": "https://www.google.com/search?q=",
    "กูเกิล": "https://www.google.com/search?q=",
    "กูเกิ้ล": "https://www.google.com/search?q=",
    "github": "https://github.com/search?q=",
}


@dataclass(frozen=True)
class FastAction:
    """Zero-LLM command lines ready for `Brain.raw(lines)`."""

    kind: str
    label: str
    lines: tuple[str, ...]


@dataclass(frozen=True)
class NumberAction:
    """Zero-LLM `"Show numbers"` / `"Click number N"` / `"Hide numbers"` command."""

    action: str  # "show" | "hide" | "click" | "invalid"
    number: int | None = None


def strip_fillers(text: str) -> str:
    """Trim polite Thai & English filler prefixes/suffixes without altering core meaning."""
    s = re.sub(r"\s+", " ", (text or "").strip())
    for _ in range(4):
        prev = s
        s = _PREFIX_RE.sub("", s).strip()
        s = _SUFFIX_RE.sub("", s).strip()
        if s == prev:
            break
    return s.strip(" .!?")


_THAI_DIGITS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")
_EN_NUMS: dict[str, int] = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
    "thirty": 30, "forty": 40,
}
_TH_ONES: dict[str, int] = {
    "หนึ่ง": 1, "เอ็ด": 1, "สอง": 2, "ยี่": 2, "สาม": 3, "สี่": 4,
    "ห้า": 5, "หก": 6, "เจ็ด": 7, "แปด": 8, "เก้า": 9,
}


def parse_badge_number(raw: str) -> int | None:
    """Parse an Arabic, Thai, or English spoken badge number in `1..MAX_NUMBER_BADGES`."""
    s = (raw or "").translate(_THAI_DIGITS).strip().lstrip("#").lower()
    if not s:
        return None
    if s.isdigit():
        n = int(s)
        return n if 1 <= n <= MAX_NUMBER_BADGES else None
    if s in _EN_NUMS:
        n = _EN_NUMS[s]
        return n if 1 <= n <= MAX_NUMBER_BADGES else None
    # English compound: "twenty three" / "twenty-three"
    parts = re.split(r"[\s-]+", s)
    if len(parts) == 2 and parts[0] in ("twenty", "thirty") and parts[1] in _EN_NUMS and _EN_NUMS[parts[1]] <= 9:
        n = _EN_NUMS[parts[0]] + _EN_NUMS[parts[1]]
        return n if 1 <= n <= MAX_NUMBER_BADGES else None
    # Thai spoken numbers 1..40: หนึ่ง..เก้า, สิบ, สิบเอ็ด..สิบเก้า, ยี่สิบ..สี่สิบ
    compact = re.sub(r"\s+", "", s)
    if compact in _TH_ONES:
        return _TH_ONES[compact]
    if compact == "สิบ":
        return 10
    if compact.startswith("สิบ"):
        rest = compact[len("สิบ"):]
        if rest in _TH_ONES:
            return 10 + _TH_ONES[rest]
    for prefix, base in (("ยี่สิบ", 20), ("สามสิบ", 30), ("สี่สิบ", 40)):
        if compact == prefix:
            return base
        if compact.startswith(prefix):
            rest = compact[len(prefix):]
            if rest in _TH_ONES and base + _TH_ONES[rest] <= MAX_NUMBER_BADGES:
                return base + _TH_ONES[rest]
    return None


def match_number_command(text: str, *, overlay_active: bool = False) -> NumberAction | None:
    """Match `"โชว์ตัวเลข"` / `"show numbers"` / `"ซ่อนตัวเลข"` / `"คลิกเลข 7"`."""
    clean = strip_fillers(text).lower()
    if not clean:
        return None
    if clean in {
        "show numbers",
        "show the numbers",
        "number controls",
        "โชว์ตัวเลข",
        "แสดงตัวเลข",
        "โชว์เลข",
        "แสดงเลข",
        "เปิดตัวเลข",
        "เปิดเลข",
    }:
        return NumberAction("show")
    if clean in {
        "hide numbers",
        "hide the numbers",
        "clear numbers",
        "ซ่อนตัวเลข",
        "ปิดตัวเลข",
        "ซ่อนเลข",
        "ปิดเลข",
        "ลบตัวเลข",
    }:
        return NumberAction("hide")

    m = re.match(
        r"^(?:คลิกเลข|กดเลข|คลิกเบอร์|กดเบอร์|เลือกเลข|เลือกเบอร์|เลขที่|หมายเลข|"
        r"click\s+number|press\s+number|tap\s+number|click\s+#|press\s+#)\s*(.+)$",
        clean,
        re.I,
    )
    if not m and overlay_active:
        m = re.match(r"^(?:คลิก|กด|เบอร์|เลข|click|press|number)\s+(.+)$", clean, re.I)
    if not m and overlay_active and parse_badge_number(clean) is not None:
        return NumberAction("click", parse_badge_number(clean))
    if m:
        num = parse_badge_number(m.group(1))
        if num is not None:
            return NumberAction("click", num)
        return NumberAction("invalid")
    return None


def _scroll_lines(direction: str, amount: int, frame_w: int, frame_h: int) -> tuple[str, ...]:
    cx, cy = max(1, frame_w // 2), max(1, frame_h // 2)
    dy = -amount if direction == "down" else amount
    return (f"scroll {cx} {cy} 0 {dy}",)


def match_fast_action(
    text: str,
    *,
    frame_w: int = 1920,
    frame_h: int = 1080,
) -> FastAction | None:
    """Match unambiguous Thai/English single-step commands for zero-LLM execution."""
    raw = (text or "").strip()
    if not raw or len(raw) > 120:
        return None
    clean = strip_fillers(raw)
    if not clean:
        return None
    low = clean.lower()

    # 1. Explicit single-step web search (e.g. "ค้นหาเพลง lofi ใน YouTube", "หา Rust tutorial ใน Google")
    # Allowed before the multi-step guard because the query itself may contain words.
    sm = re.match(
        r"^(?:ค้นหา|เสิร์ช|หา|เปิดหา)\s*(.+?)\s*(?:ใน|บน|ที่)\s*(youtube|ยูทูป|ยูทูบ|google|กูเกิล|กูเกิ้ล|github)$",
        clean,
        re.I,
    )
    if not sm:
        sm = re.match(
            r"^(?:ค้นหา|เสิร์ช|หา)(?:ใน|บน)?\s*(youtube|ยูทูป|ยูทูบ|google|กูเกิล|กูเกิ้ล|github)\s+(?:ว่า\s+)?(.+)$",
            clean,
            re.I,
        )
        if sm:
            site_key, query = sm.group(1).lower(), sm.group(2).strip()
        else:
            site_key, query = "", ""
    else:
        query, site_key = sm.group(1).strip(), sm.group(2).lower()
    if site_key and query and len(query) <= 100 and not _MULTI_STEP_RE.search(query):
        url = _SEARCH_ENDPOINTS[site_key] + quote_plus(query)
        return FastAction("open", f"ค้นหาบน {site_key}: {query}", (f"open {quote(url)}",))

    # Reject multi-step utterances so the LLM plans them properly.
    if _MULTI_STEP_RE.search(clean):
        return None

    # 2. Volume & Mute controls (including "ลดเสียงวิดีโอ", "ลดเสียงวิดีโอลง 50%", "เพิ่มเสียงเพลง 20%", etc.)
    vm = re.match(
        r"^(?:เสียงดัง(?:เกินไป|ไป)?\s*)?"
        r"(เพิ่มเสียง|เร่งเสียง|เสียงดังขึ้น|ปรับเสียงขึ้น|ลดเสียง|เบาเสียง|เสียงเบาลง|ปรับเสียงลง|"
        r"volume\s+up|volume\s+down|turn\s+(?:up|down)\s+(?:the\s+)?volume)"
        r"(?:\s*(?:ของ)?(?:วิดีโอ|วีดีโอ|เพลง|คลิป|ยูทูป|youtube|คอม|เครื่อง|ระบบ|video|music))?"
        r"(?:\s*(?:ลง|ขึ้น|อีก|ประมาณ|สัก|ซัก|ไป|มา|เหลือ|เป็น|by|to))*"
        r"(?:\s*(\d{1,3})\s*(%|เปอร์เซ็นต์|เปอร์เซนต์|ขั้น|ระดับ|percent)?)?"
        r"(?:\s*(?:ลง|ขึ้น|อีก|หน่อย))?$",
        low,
    )
    if vm:
        verb = vm.group(1)
        up = verb.startswith(("เพิ่ม", "เร่ง", "เสียงดังขึ้น", "ปรับเสียงขึ้น", "volume up", "turn up"))
        key = "volumeup" if up else "volumedown"
        num_s, unit = vm.group(2), vm.group(3)
        if num_s:
            val = int(num_s)
            # Each Windows volume key press is ~2%
            presses = max(1, min(30, round(val / 2) if (unit in ("%", "เปอร์เซ็นต์", "เปอร์เซนต์", "percent") or val >= 10) else val))
        else:
            presses = 6  # default ~12%
        label = f"{'เพิ่ม' if up else 'ลด'}เสียง ({presses * 2}%)"
        return FastAction("volume", label, tuple(f"press {key}" for _ in range(presses)))

    if low in {"ปิดเสียง", "เงียบ", "เงียบเสียง", "เปิดเสียง", "mute", "unmute", "toggle mute"}:
        return FastAction("volume", "สลับปิด/เปิดเสียง", ("press mute",))

    # 3. Direct Open app / website / Windows settings / folder
    om = re.match(r"^(?:(?:เปิดแอป|เปิดโปรแกรม|เปิดเว็บ|เปิด|เข้า)\s*|(?:open|launch)\s+)(.+)$", clean, re.I)
    if om:
        target_raw = om.group(1).strip().strip('"\'')
        t_low = target_raw.lower()
        if t_low in _SITE_ALIASES:
            url = _SITE_ALIASES[t_low]
            return FastAction("open", f"เปิด {target_raw}", (f"open {quote(url)}",))
        if t_low in _APP_ALIASES:
            app_name = _APP_ALIASES[t_low]
            return FastAction("open", f"เปิด {app_name}", (f"open {quote(app_name)}",))

    # 4. Window & Browser shortcuts (non-destructive only)
    shortcut_map: dict[str, tuple[str, str]] = {
        "ขยายเต็มจอ": ("ขยายหน้าต่างเต็มจอ", "press win+up"),
        "ขยายหน้าต่าง": ("ขยายหน้าต่างเต็มจอ", "press win+up"),
        "เต็มจอ": ("ขยายหน้าต่างเต็มจอ", "press win+up"),
        "maximize": ("ขยายหน้าต่างเต็มจอ", "press win+up"),
        "ย่อหน้าต่าง": ("ย่อหน้าต่าง", "press win+down"),
        "พับหน้าต่าง": ("ย่อหน้าต่าง", "press win+down"),
        "minimize": ("ย่อหน้าต่าง", "press win+down"),
        "สลับหน้าต่าง": ("สลับหน้าต่าง", "press alt+tab"),
        "สลับแอป": ("สลับแอป", "press alt+tab"),
        "สลับโปรแกรม": ("สลับโปรแกรม", "press alt+tab"),
        "เปิดแท็บใหม่": ("เปิดแท็บใหม่", "press ctrl+t"),
        "แท็บใหม่": ("เปิดแท็บใหม่", "press ctrl+t"),
        "ปิดแท็บ": ("ปิดแท็บปัจจุบัน", "press ctrl+w"),
        "ปิดแท็บนี้": ("ปิดแท็บปัจจุบัน", "press ctrl+w"),
        "กู้แท็บ": ("เปิดแท็บที่เพิ่งปิด", "press ctrl+shift+t"),
        "เปิดแท็บที่ปิดไป": ("เปิดแท็บที่เพิ่งปิด", "press ctrl+shift+t"),
        "สลับแท็บ": ("แท็บถัดไป", "press ctrl+tab"),
        "แท็บถัดไป": ("แท็บถัดไป", "press ctrl+tab"),
        "แท็บก่อนหน้า": ("แท็บก่อนหน้า", "press ctrl+shift+tab"),
        "ย้อนกลับ": ("ย้อนกลับหน้าก่อน", "press alt+left"),
        "กลับหน้าก่อน": ("ย้อนกลับหน้าก่อน", "press alt+left"),
        "ไปข้างหน้า": ("ไปหน้าถัดไป", "press alt+right"),
        "รีเฟรช": ("รีเฟรชหน้าจอ", "press ctrl+r"),
        "โหลดใหม่": ("รีเฟรชหน้าจอ", "press ctrl+r"),
        "รีโหลด": ("รีเฟรชหน้าจอ", "press ctrl+r"),
        "ซูมเข้า": ("ซูมเข้า", "press ctrl+="),
        "ซูมออก": ("ซูมออก", "press ctrl+-"),
        "คัดลอก": ("คัดลอก (Ctrl+C)", "press ctrl+c"),
        "ก๊อปปี้": ("คัดลอก (Ctrl+C)", "press ctrl+c"),
        "วาง": ("วาง (Ctrl+V)", "press ctrl+v"),
        "เพสต์": ("วาง (Ctrl+V)", "press ctrl+v"),
        "เลิกทำ": ("เลิกทำ (Ctrl+Z)", "press ctrl+z"),
        "ทำซ้ำ": ("ทำซ้ำ (Ctrl+Y)", "press ctrl+y"),
        "เลือกทั้งหมด": ("เลือกทั้งหมด (Ctrl+A)", "press ctrl+a"),
        "บันทึก": ("บันทึก (Ctrl+S)", "press ctrl+s"),
        "เซฟ": ("บันทึก (Ctrl+S)", "press ctrl+s"),
        "เลื่อนลงสุด": ("เลื่อนลงล่างสุด", "press end"),
        "เลื่อนขึ้นสุด": ("เลื่อนขึ้นบนสุด", "press home"),
    }
    if low in shortcut_map:
        label, line = shortcut_map[low]
        return FastAction("shortcut", label, (line,))

    # 5. Thai Scroll shortcuts
    if low in {"เลื่อนลง", "เลื่อนลงหน่อย", "เลื่อนหน้าจอลง"}:
        return FastAction("scroll", "เลื่อนลง", _scroll_lines("down", 360, frame_w, frame_h))
    if low in {"เลื่อนลงเยอะๆ", "เลื่อนลงเยอะ", "เลื่อนลงมาก", "เลื่อนลงอีกเยอะ"}:
        return FastAction("scroll", "เลื่อนลงมาก", _scroll_lines("down", 760, frame_w, frame_h))
    if low in {"เลื่อนลงนิดนึง", "เลื่อนลงนิดเดียว", "เลื่อนลงเบาๆ"}:
        return FastAction("scroll", "เลื่อนลงเล็กน้อย", _scroll_lines("down", 160, frame_w, frame_h))
    if low in {"เลื่อนขึ้น", "เลื่อนขึ้นหน่อย", "เลื่อนหน้าจอขึ้น"}:
        return FastAction("scroll", "เลื่อนขึ้น", _scroll_lines("up", 360, frame_w, frame_h))
    if low in {"เลื่อนขึ้นเยอะๆ", "เลื่อนขึ้นเยอะ", "เลื่อนขึ้นมาก"}:
        return FastAction("scroll", "เลื่อนขึ้นมาก", _scroll_lines("up", 760, frame_w, frame_h))
    if low in {"เลื่อนขึ้นนิดนึง", "เลื่อนขึ้นนิดเดียว"}:
        return FastAction("scroll", "เลื่อนขึ้นเล็กน้อย", _scroll_lines("up", 160, frame_w, frame_h))

    return None
