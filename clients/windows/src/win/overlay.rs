//! Smooth 60 FPS top-center Skydive-style Dynamic Pill HUD for Windows.
//!
//! - Positioned centered below top status bars (`TOP_MARGIN = 54`).
//! - 60 FPS smooth ease-out width/height morphing between compact pill (344x44)
//!   and expanded card (468x108), then auto-collapsing after Done.
//! - True 32-bit per-pixel alpha (`UpdateLayeredWindow`) with pure SDF anti-aliased
//!   vector graphics (zero jagged GDI shapes):
//!   - Smooth capsule silhouette + subtle top glass rim highlight
//!   - Breathing radial glow orb
//!   - Expanding dual sound ripple rings while Listening
//!   - Rotating smooth arc spinner while Thinking
//!   - Crisp anti-aliased checkmark while Done
//!   - Anti-aliased circular Stop button with rounded square glyph
//! - Never steals focus (`WS_EX_NOACTIVATE`) and invisible to screen capture (`WDA_EXCLUDEFROMCAPTURE`).

use std::collections::VecDeque;
use std::f32::consts::TAU;
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use freefall_client_core::runner::UiUpdate;
use windows::Win32::Foundation::{COLORREF, HINSTANCE, HWND, LPARAM, LRESULT, POINT, RECT, SIZE, WPARAM};
use windows::Win32::Graphics::Gdi::{
    AC_SRC_ALPHA, AC_SRC_OVER, BI_RGB, BITMAPINFO, BITMAPINFOHEADER, BLENDFUNCTION, CLEARTYPE_QUALITY,
    CreateCompatibleDC, CreateDIBSection, CreateFontW, CreateSolidBrush, DEFAULT_CHARSET, DIB_RGB_COLORS,
    DT_END_ELLIPSIS, DT_LEFT, DT_NOPREFIX, DT_SINGLELINE, DT_VCENTER, DeleteDC, DeleteObject, DrawTextW,
    FONT_CLIP_PRECISION, FONT_OUTPUT_PRECISION, FillRect, HFONT, SelectObject, SetBkMode, SetTextColor, TRANSPARENT,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::WindowsAndMessaging::{
    CS_HREDRAW, CS_VREDRAW, CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, GWLP_USERDATA,
    GetMessageW, GetSystemMetrics, GetWindowLongPtrW, GetWindowRect, HTTRANSPARENT, KillTimer, MSG, PostMessageW, PostQuitMessage,
    RegisterClassW, SM_CXSCREEN, SM_CYSCREEN, SW_SHOWNOACTIVATE, SetTimer, SetWindowDisplayAffinity, SetWindowLongPtrW,
    ShowWindow, TranslateMessage, ULW_ALPHA, UpdateLayeredWindow, WDA_EXCLUDEFROMCAPTURE, WINDOW_EX_STYLE,
    WINDOW_STYLE, WM_APP, WM_DESTROY, WM_ERASEBKGND, WM_NCHITTEST, WM_TIMER, WNDCLASSW, WS_EX_LAYERED,
    WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_POPUP, WS_VISIBLE,
};
use windows::core::{PCWSTR, w};

const COMPACT_W: f32 = 344.0;
const COMPACT_H: f32 = 44.0;
const EXPANDED_W: f32 = 468.0;
const EXPANDED_H: f32 = 108.0;
const TOP_MARGIN: i32 = 54;

const LOG_W: i32 = 392;
const LOG_H: i32 = 252;
const LOG_MARGIN_LEFT: i32 = 18;
const LOG_MARGIN_BOTTOM: i32 = 64;
const MAX_LOG_ENTRIES: usize = 9;

const TIMER_FRAME: usize = 1;
const FRAME_MS: u32 = 16; // ~60 FPS
const WM_HUD_REFRESH: u32 = WM_APP + 1;
const WM_HUD_CLOSE: u32 = WM_APP + 2;

const fn rgb(r: u8, g: u8, b: u8) -> COLORREF {
    COLORREF((r as u32) | ((g as u32) << 8) | ((b as u32) << 16))
}

#[derive(Clone)]
struct StepItem {
    id: String,
    text: String,
    ok: Option<bool>,
    error: String,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum LogKind {
    Heard,
    Thought,
    StepPending,
    StepOk,
    StepFail,
    Say,
    Error,
}

#[derive(Clone)]
struct LogEntry {
    id: Option<String>,
    kind: LogKind,
    text: String,
}

#[derive(Clone)]
struct HudModel {
    status: String,
    detail: String,
    hotkey_hint: String,
    heard: String,
    thought: String,
    last_step: Option<StepItem>,
    say: String,
    history: VecDeque<LogEntry>,
    expanded: bool,
    collapse_at: Option<Instant>,
    // Smooth 60 FPS animation state
    cur_w: f32,
    cur_h: f32,
    smooth_level: f32,
    bars: [f32; 7],
    anim_start: Instant,
    dirty: bool,
}

impl HudModel {
    fn new(hotkey: &str, _mode_badge: &str) -> Self {
        HudModel {
            status: "Idle".into(),
            detail: format!("Hold {hotkey} to speak"),
            hotkey_hint: hotkey.into(),
            heard: String::new(),
            thought: String::new(),
            last_step: None,
            say: String::new(),
            history: VecDeque::new(),
            expanded: false,
            collapse_at: None,
            cur_w: COMPACT_W,
            cur_h: COMPACT_H,
            smooth_level: 0.0,
            bars: [0.0; 7],
            anim_start: Instant::now(),
            dirty: true,
        }
    }

    fn push_log(&mut self, id: Option<String>, kind: LogKind, text: String) {
        if text.trim().is_empty() {
            return;
        }
        if kind == LogKind::Thought
            && self
                .history
                .back()
                .is_some_and(|e| e.kind == LogKind::Thought && e.text == text)
        {
            return;
        }
        self.history.push_back(LogEntry { id, kind, text });
        while self.history.len() > MAX_LOG_ENTRIES {
            self.history.pop_front();
        }
    }

    fn target_size(&self) -> (f32, f32) {
        if self.expanded {
            (EXPANDED_W, EXPANDED_H)
        } else {
            (COMPACT_W, COMPACT_H)
        }
    }

    fn is_morphing(&self) -> bool {
        let (tw, th) = self.target_size();
        (self.cur_w - tw).abs() > 0.6 || (self.cur_h - th).abs() > 0.6
    }

    fn is_active_anim(&self, target_mic: f32) -> bool {
        matches!(self.status.as_str(), "Listening" | "Thinking" | "Working")
            || self.is_morphing()
            || self.collapse_at.is_some()
            || self.smooth_level > 0.015
            || target_mic > 0.015
            || self.dirty
    }

    fn step_animation(&mut self, target_mic: f32) -> bool {
        let mut changed = self.dirty;
        self.dirty = false;

        // Smooth 60 FPS mic level envelope (fast attack, silky decay)
        let mic = target_mic.clamp(0.0, 1.0);
        let rate = if mic > self.smooth_level { 0.46 } else { 0.16 };
        let next_lvl = self.smooth_level + (mic - self.smooth_level) * rate;
        let next_lvl = if next_lvl < 0.008 && mic < 0.008 { 0.0 } else { next_lvl };
        if (next_lvl - self.smooth_level).abs() > 0.002 || next_lvl > 0.015 {
            self.smooth_level = next_lvl;
            changed = true;
        }
        let t = self.anim_start.elapsed().as_secs_f32();
        const ENV: [f32; 7] = [0.44, 0.72, 0.94, 1.00, 0.94, 0.72, 0.44];
        for (i, bar) in self.bars.iter_mut().enumerate() {
            let phase = t * (9.2 + i as f32 * 1.65) + i as f32 * 0.92;
            let wave = 0.66 + 0.34 * phase.sin();
            let floor = if self.status == "Listening" { 0.14 } else { 0.0 };
            let target_bar = (floor + self.smooth_level * ENV[i] * wave).clamp(0.0, 1.0);
            *bar += (target_bar - *bar) * 0.38;
        }

        if let Some(at) = self.collapse_at
            && Instant::now() >= at
        {
            self.expanded = false;
            self.collapse_at = None;
            if self.status == "Done" {
                self.status = "Idle".into();
                self.detail = format!("Hold {} to speak", self.hotkey_hint);
            }
            changed = true;
        }

        let (tw, th) = self.target_size();
        if (self.cur_w - tw).abs() > 0.6 || (self.cur_h - th).abs() > 0.6 {
            self.cur_w += (tw - self.cur_w) * 0.26;
            self.cur_h += (th - self.cur_h) * 0.26;
            if (self.cur_w - tw).abs() <= 0.6 {
                self.cur_w = tw;
            }
            if (self.cur_h - th).abs() <= 0.6 {
                self.cur_h = th;
            }
            changed = true;
        }

        if matches!(self.status.as_str(), "Listening" | "Thinking" | "Working") {
            changed = true;
        }
        changed
    }

    fn apply(&mut self, upd: UiUpdate) {
        self.dirty = true;
        match upd {
            UiUpdate::Status { status, detail } => {
                self.status = status;
                if !detail.is_empty() {
                    self.detail = detail;
                } else if self.status.eq_ignore_ascii_case("idle") {
                    self.detail = format!("Hold {} to speak", self.hotkey_hint);
                }
                match self.status.as_str() {
                    "Idle" | "Listening" => {
                        self.expanded = false;
                        self.collapse_at = None;
                    }
                    "Thinking" | "Working" | "Error" => {
                        self.expanded = true;
                        self.collapse_at = None;
                    }
                    "Done" | "Paused" => {
                        self.collapse_at = Some(Instant::now() + Duration::from_secs(4));
                    }
                    _ => {}
                }
            }
            UiUpdate::Heard(text) => {
                self.heard = text.clone();
                self.thought.clear();
                self.say.clear();
                self.last_step = None;
                self.expanded = true;
                self.collapse_at = None;
                self.push_log(None, LogKind::Heard, text);
            }
            UiUpdate::Thought(text) => {
                self.thought = text.clone();
                self.expanded = true;
                self.collapse_at = None;
                self.push_log(None, LogKind::Thought, text);
            }
            UiUpdate::StepStart { id, text } => {
                if self.thought.is_empty() {
                    self.thought = format!("Running: {text}");
                }
                self.push_log(Some(id.clone()), LogKind::StepPending, text.clone());
                self.last_step = Some(StepItem {
                    id,
                    text,
                    ok: None,
                    error: String::new(),
                });
                self.expanded = true;
                self.collapse_at = None;
            }
            UiUpdate::StepDone { id, ok, error } => {
                if let Some(item) = self.last_step.as_mut()
                    && item.id == id
                {
                    item.ok = Some(ok);
                    if !ok {
                        item.error = error.clone();
                    }
                }
                if let Some(entry) = self
                    .history
                    .iter_mut()
                    .rev()
                    .find(|e| e.id.as_deref() == Some(id.as_str()))
                {
                    entry.kind = if ok { LogKind::StepOk } else { LogKind::StepFail };
                    if !ok && !error.is_empty() {
                        entry.text = format!("{} — {error}", entry.text);
                    }
                }
            }
            UiUpdate::Say(text) => {
                self.say = text.clone();
                self.expanded = true;
                self.collapse_at = Some(Instant::now() + Duration::from_secs(6));
                self.push_log(None, LogKind::Say, text);
            }
            UiUpdate::Error(msg) => {
                self.status = "Error".into();
                self.detail = msg.clone();
                self.expanded = true;
                self.collapse_at = Some(Instant::now() + Duration::from_secs(5));
                self.push_log(None, LogKind::Error, msg);
            }
        }
    }
}

struct SharedHud {
    model: Mutex<HudModel>,
    stop_clicked: AtomicBool,
    mic_level_bits: AtomicU32,
    timer_running: AtomicBool,
    hwnd: Mutex<isize>,
    log_hwnd: Mutex<isize>,
}

pub struct OverlayHud {
    shared: Arc<SharedHud>,
    handle: Option<JoinHandle<()>>,
}

#[derive(Clone)]
pub struct HudHandle {
    shared: Arc<SharedHud>,
}

impl OverlayHud {
    pub fn start(hotkey: &str, mode_badge: &str) -> Self {
        let shared = Arc::new(SharedHud {
            model: Mutex::new(HudModel::new(hotkey, mode_badge)),
            stop_clicked: AtomicBool::new(false),
            mic_level_bits: AtomicU32::new(0.0f32.to_bits()),
            timer_running: AtomicBool::new(false),
            hwnd: Mutex::new(0),
            log_hwnd: Mutex::new(0),
        });
        let thread_shared = shared.clone();
        let handle = std::thread::Builder::new()
            .name("freefall-hud-overlay".into())
            .spawn(move || run_hud_thread(thread_shared))
            .ok();
        OverlayHud { shared, handle }
    }

    pub fn handle(&self) -> HudHandle {
        HudHandle {
            shared: self.shared.clone(),
        }
    }
}

impl HudHandle {
    pub fn update(&self, upd: UiUpdate) {
        if let Ok(mut m) = self.shared.model.lock() {
            m.apply(upd);
        }
        if let Ok(raw) = self.shared.hwnd.lock()
            && *raw != 0
        {
            unsafe {
                let _ = PostMessageW(Some(HWND(*raw as *mut _)), WM_HUD_REFRESH, WPARAM(0), LPARAM(0));
            }
        }
        if let Ok(raw) = self.shared.log_hwnd.lock()
            && *raw != 0
        {
            unsafe {
                let _ = PostMessageW(Some(HWND(*raw as *mut _)), WM_HUD_REFRESH, WPARAM(0), LPARAM(0));
            }
        }
    }

    pub fn take_stop_clicked(&self) -> bool {
        self.shared.stop_clicked.swap(false, Ordering::SeqCst)
    }

    /// Feed normalized real-time microphone amplitude (`0.0..=1.0`) to drive
    /// the 60 FPS circular sound wave and 7-bar audio equalizer on the pill.
    pub fn set_mic_level(&self, level: f32) {
        let clamped = level.clamp(0.0, 1.0);
        self.shared.mic_level_bits.store(clamped.to_bits(), Ordering::Relaxed);
        if clamped > 0.025 && !self.shared.timer_running.load(Ordering::Relaxed) {
            if let Ok(raw) = self.shared.hwnd.lock()
                && *raw != 0
            {
                unsafe {
                    let _ = PostMessageW(Some(HWND(*raw as *mut _)), WM_HUD_REFRESH, WPARAM(0), LPARAM(0));
                }
            }
        }
    }
}

impl Drop for OverlayHud {
    fn drop(&mut self) {
        if let Ok(raw) = self.shared.log_hwnd.lock()
            && *raw != 0
        {
            unsafe {
                let _ = PostMessageW(Some(HWND(*raw as *mut _)), WM_HUD_CLOSE, WPARAM(0), LPARAM(0));
            }
        }
        if let Ok(raw) = self.shared.hwnd.lock()
            && *raw != 0
        {
            unsafe {
                let _ = PostMessageW(Some(HWND(*raw as *mut _)), WM_HUD_CLOSE, WPARAM(0), LPARAM(0));
            }
        }
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

fn to_wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

#[inline]
fn sd_rounded_box(px: f32, py: f32, bx: f32, by: f32, r: f32) -> f32 {
    let qx = px.abs() - bx + r;
    let qy = py.abs() - by + r;
    let outside = (qx.max(0.0).powi(2) + qy.max(0.0).powi(2)).sqrt();
    let inside = qx.max(qy).min(0.0);
    outside + inside - r
}

#[inline]
fn sd_segment(px: f32, py: f32, ax: f32, ay: f32, bx: f32, by: f32) -> f32 {
    let pax = px - ax;
    let pay = py - ay;
    let bax = bx - ax;
    let bay = by - ay;
    let h = ((pax * bax + pay * bay) / (bax * bax + bay * bay)).clamp(0.0, 1.0);
    ((pax - bax * h).powi(2) + (pay - bay * h).powi(2)).sqrt()
}

#[inline]
fn blend_over(dst: (f32, f32, f32), src: (f32, f32, f32), alpha: f32) -> (f32, f32, f32) {
    let a = alpha.clamp(0.0, 1.0);
    (
        dst.0 * (1.0 - a) + src.0 * a,
        dst.1 * (1.0 - a) + src.1 * a,
        dst.2 * (1.0 - a) + src.2 * a,
    )
}

unsafe fn render_layered(hwnd: HWND, m: &HudModel) {
    let w = (m.cur_w.round() as i32).max(COMPACT_W as i32);
    let h = (m.cur_h.round() as i32).max(COMPACT_H as i32);
    let t = m.anim_start.elapsed().as_secs_f32();

    let screen_w = unsafe { GetSystemMetrics(SM_CXSCREEN) };
    let mut win_rc = RECT::default();
    let has_pos = unsafe { GetWindowRect(hwnd, &mut win_rc) }.is_ok();
    let cur_w = win_rc.right - win_rc.left;
    let (pos_x, pos_y) = if has_pos && cur_w > 0 {
        let center_x = win_rc.left + cur_w / 2;
        ((center_x - w / 2).clamp(8, (screen_w - w - 8).max(8)), win_rc.top)
    } else {
        (((screen_w - w) / 2).max(12), TOP_MARGIN)
    };

    let bmi = BITMAPINFO {
        bmiHeader: BITMAPINFOHEADER {
            biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
            biWidth: w,
            biHeight: -h,
            biPlanes: 1,
            biBitCount: 32,
            biCompression: BI_RGB.0,
            ..Default::default()
        },
        ..Default::default()
    };

    let mem = unsafe { CreateCompatibleDC(None) };
    let mut bits_ptr: *mut std::ffi::c_void = std::ptr::null_mut();
    let Ok(dib) = (unsafe { CreateDIBSection(Some(mem), &bmi, DIB_RGB_COLORS, &mut bits_ptr, None, 0) }) else {
        let _ = unsafe { DeleteDC(mem) };
        return;
    };
    if bits_ptr.is_null() {
        let _ = unsafe { DeleteObject(dib.into()) };
        let _ = unsafe { DeleteDC(mem) };
        return;
    }
    let old_bmp = unsafe { SelectObject(mem, dib.into()) };

    // 1. Paint solid base background + crisp ClearType text ONLY (all icons are drawn with SDF below)
    let full_rc = RECT {
        left: 0,
        top: 0,
        right: w,
        bottom: h,
    };
    let bg = unsafe { CreateSolidBrush(rgb(13, 16, 23)) };
    unsafe { FillRect(mem, &full_rc, bg) };
    let _ = unsafe { DeleteObject(bg.into()) };

    let (accent, border_col, status_label) = match m.status.as_str() {
        "Listening" => ((255.0, 92.0, 82.0), (168.0, 68.0, 74.0), "Listening"),
        "Thinking" => ((96.0, 165.0, 250.0), (76.0, 120.0, 196.0), "Thinking"),
        "Working" => ((251.0, 146.0, 60.0), (166.0, 98.0, 52.0), "Working"),
        "Done" => ((52.0, 211.0, 153.0), (54.0, 146.0, 112.0), "Done"),
        "Error" => ((248.0, 113.0, 113.0), (176.0, 66.0, 74.0), "Error"),
        "Paused" => ((251.0, 191.0, 36.0), (168.0, 126.0, 44.0), "Paused"),
        _ => ((148.0, 163.0, 184.0), (56.0, 66.0, 88.0), "Ready"),
    };

    let make_font = |height: i32, weight: i32| -> HFONT {
        unsafe {
            CreateFontW(
                height,
                0,
                0,
                0,
                weight,
                0,
                0,
                0,
                DEFAULT_CHARSET,
                FONT_OUTPUT_PRECISION(0),
                FONT_CLIP_PRECISION(0),
                CLEARTYPE_QUALITY,
                0,
                w!("Segoe UI"),
            )
        }
    };
    let font_bold = make_font(-14, 600);
    let font_reg = make_font(-13, 400);
    let font_sub = make_font(-12, 400);
    let _ = unsafe { SetBkMode(mem, TRANSPARENT) };
    let old_font = unsafe { SelectObject(mem, font_bold.into()) };

    // Row 1 text
    let show_eq = m.status == "Listening" || m.smooth_level > 0.03;
    unsafe { SetTextColor(mem, rgb(244, 247, 252)) };
    let mut row1_rc = RECT {
        left: 44,
        top: 8,
        right: if show_eq { w - 70 } else { w - 18 },
        bottom: 36,
    };
    let row1_str = if h < 68 {
        if m.status == "Listening" {
            "Listening… speak now".to_string()
        } else {
            format!("{status_label}  ·  {}", m.detail)
        }
    } else if !m.heard.is_empty() {
        format!("{status_label}  ·  “{}”", m.heard)
    } else {
        format!("{status_label}  ·  {}", m.detail)
    };
    let mut row1_txt = to_wide(&row1_str);
    unsafe {
        DrawTextW(
            mem,
            &mut row1_txt,
            &mut row1_rc,
            DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX | DT_END_ELLIPSIS,
        )
    };

    // Expanded rows (fade in smoothly as height opens past 68 px)
    if h >= 72 {
        let div_brush = unsafe { CreateSolidBrush(rgb(30, 37, 52)) };
        let div_rc = RECT {
            left: 18,
            top: 44,
            right: w - 18,
            bottom: 45,
        };
        unsafe { FillRect(mem, &div_rc, div_brush) };
        let _ = unsafe { DeleteObject(div_brush.into()) };

        let _ = unsafe { SelectObject(mem, font_reg.into()) };
        let thought_line = if !m.say.is_empty() {
            unsafe { SetTextColor(mem, rgb(186, 230, 253)) };
            format!("💬  {}", m.say)
        } else if !m.thought.is_empty() {
            unsafe { SetTextColor(mem, rgb(196, 222, 255)) };
            format!("💭  {}", m.thought)
        } else {
            unsafe { SetTextColor(mem, rgb(148, 163, 184)) };
            format!("💭  {}", m.detail)
        };
        let mut row2_rc = RECT {
            left: 18,
            top: 50,
            right: w - 18,
            bottom: 74,
        };
        let mut row2_txt = to_wide(&thought_line);
        unsafe {
            DrawTextW(
                mem,
                &mut row2_txt,
                &mut row2_rc,
                DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX | DT_END_ELLIPSIS,
            )
        };

        if h >= 92 {
            let _ = unsafe { SelectObject(mem, font_sub.into()) };
            let (step_col, step_str) = if let Some(step) = &m.last_step {
                let (icon, col) = match step.ok {
                    Some(true) => ("✓", rgb(110, 231, 183)),
                    Some(false) => ("✕", rgb(252, 165, 165)),
                    None => ("●", rgb(253, 186, 116)),
                };
                let s = if step.error.is_empty() {
                    format!("{icon}  {}", step.text)
                } else {
                    format!("{icon}  {} — {}", step.text, step.error)
                };
                (col, s)
            } else {
                (rgb(115, 128, 152), "Press Esc ×2 to stop".to_string())
            };
            unsafe { SetTextColor(mem, step_col) };
            let mut row3_rc = RECT {
                left: 18,
                top: 76,
                right: w - 18,
                bottom: 98,
            };
            let mut row3_txt = to_wide(&step_str);
            unsafe {
                DrawTextW(
                    mem,
                    &mut row3_txt,
                    &mut row3_rc,
                    DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX | DT_END_ELLIPSIS,
                )
            };
        }
    }

    let _ = unsafe { SelectObject(mem, old_font) };
    let _ = unsafe { DeleteObject(font_bold.into()) };
    let _ = unsafe { DeleteObject(font_reg.into()) };
    let _ = unsafe { DeleteObject(font_sub.into()) };

    // 2. Per-pixel SDF anti-aliased icons + capsule border + glass highlight + alpha
    let total_px = (w * h) as usize;
    let pixels = unsafe { std::slice::from_raw_parts_mut(bits_ptr as *mut u8, total_px * 4) };
    let wf = w as f32;
    let hf = h as f32;
    let half_w = wf * 0.5;
    let half_h = hf * 0.5;
    let bx = half_w - 1.2;
    let by = half_h - 1.2;
    // Smoothly interpolate corner radius from full pill (21px) to sleek rounded card (20px)
    let radius = by.min(20.5);
    let max_alpha = 242.0f32;

    let orb_cx = 23.0f32;
    let orb_cy = 22.0f32;
    let breath = 0.5 + 0.5 * (t * 3.4).sin();
    let spin_angle = (t * 4.2) % TAU;
    let ripple1 = (t * 1.15).fract();
    let ripple2 = (t * 1.15 + 0.5).fract();

    for py in 0..h {
        let fy = (py as f32 + 0.5) - half_h;
        let y_f = py as f32 + 0.5;
        let row_off = (py * w) as usize * 4;
        for px in 0..w {
            let fx = (px as f32 + 0.5) - half_w;
            let x_f = px as f32 + 0.5;
            let d = sd_rounded_box(fx, fy, bx, by, radius);
            let idx = row_off + (px as usize) * 4;

            let cov = (0.65 - d).clamp(0.0, 1.0);
            if cov <= 0.001 {
                pixels[idx] = 0;
                pixels[idx + 1] = 0;
                pixels[idx + 2] = 0;
                pixels[idx + 3] = 0;
                continue;
            }

            let mut col = (
                pixels[idx + 2] as f32,
                pixels[idx + 1] as f32,
                pixels[idx] as f32,
            );

            // Subtle top glass sheen along upper 18 px
            if y_f < 18.0 {
                let sheen = ((18.0 - y_f) / 18.0).powi(2) * 0.06;
                col = blend_over(col, (255.0, 255.0, 255.0), sheen);
            }

            // Left status icon (pure SDF anti-aliased, 60 FPS)
            let odx = x_f - orb_cx;
            let ody = y_f - orb_cy;
            let odist2 = odx * odx + ody * ody;
            if odist2 <= 19.0 * 19.0 {
                let odist = odist2.sqrt();
                // Soft Gaussian radial glow
                let glow_strength = match m.status.as_str() {
                    "Listening" | "Thinking" | "Working" => 0.30 + 0.22 * breath,
                    "Done" => 0.28,
                    _ => 0.14,
                };
                let glow = (-(odist * odist) / 88.0).exp() * glow_strength;
                col = blend_over(col, accent, glow);

                if m.status == "Listening" || (m.status == "Idle" && m.smooth_level > 0.03) {
                    let wave_col = if m.status == "Listening" {
                        accent
                    } else {
                        (56.0, 189.0, 248.0) // bright sky-cyan when mic hears sound in Idle/Hands-Free
                    };
                    let amp = m.smooth_level.clamp(0.0, 1.0);
                    // Two reactive circular soundwave ripple rings scaled by real mic amplitude
                    for phase in [ripple1, ripple2] {
                        let ring_r = 5.4 + phase * (9.5 + amp * 4.5);
                        let ring_a = (1.0 - phase).powi(2)
                            * (0.45 + 0.50 * amp)
                            * (1.0 - (odist - ring_r).abs() / 1.25).clamp(0.0, 1.0);
                        col = blend_over(col, wave_col, ring_a);
                    }
                    // Voice-reactive breathing core dot
                    let core_r = 4.6 + 0.55 * breath + 2.5 * amp;
                    let core_a = (core_r + 0.6 - odist).clamp(0.0, 1.0);
                    col = blend_over(col, wave_col, core_a);
                } else if m.status == "Thinking" || m.status == "Working" {
                    // Smooth 60 FPS rotating arc spinner around orb
                    let ring_r = 9.2;
                    let ring_cov = (1.0 - (odist - ring_r).abs() / 1.25).clamp(0.0, 1.0);
                    if ring_cov > 0.0 {
                        let mut ang = ody.atan2(odx);
                        if ang < 0.0 {
                            ang += TAU;
                        }
                        let mut diff = ang - spin_angle;
                        if diff < 0.0 {
                            diff += TAU;
                        }
                        // Comet tail arc (~220 degrees)
                        let arc_len = TAU * 0.62;
                        if diff < arc_len {
                            let tail = 1.0 - (diff / arc_len);
                            col = blend_over(col, accent, ring_cov * tail.powf(1.3) * 0.95);
                        }
                    }
                    let core_r = 4.2 + 0.45 * breath;
                    let core_a = (core_r + 0.6 - odist).clamp(0.0, 1.0);
                    col = blend_over(col, accent, core_a);
                } else if m.status == "Done" {
                    // Smooth circle + crisp anti-aliased checkmark
                    let bg_a = (9.0 + 0.6 - odist).clamp(0.0, 1.0);
                    col = blend_over(col, (22.0, 74.0, 56.0), bg_a * 0.95);
                    let ring_a = (1.0 - (odist - 8.6).abs() / 1.1).clamp(0.0, 1.0);
                    col = blend_over(col, accent, ring_a * 0.9);
                    let d1 = sd_segment(odx, ody, -3.4, 0.2, -0.8, 3.0);
                    let d2 = sd_segment(odx, ody, -0.8, 3.0, 4.0, -2.8);
                    let ck = (1.15 - d1.min(d2)).clamp(0.0, 1.0);
                    col = blend_over(col, (240.0, 255.0, 248.0), ck);
                } else {
                    let core_a = (4.6 + 0.6 - odist).clamp(0.0, 1.0);
                    col = blend_over(col, accent, core_a);
                }
            }

            // 7-bar live audio equalizer waveform (smooth 60 FPS SDF rounded bars)
            if show_eq && y_f >= 6.0 && y_f <= 38.0 {
                let eq_left = wf - 62.0;
                let eq_right = wf - 14.0;
                if x_f >= eq_left - 3.0 && x_f <= eq_right + 3.0 {
                    let eq_col = if m.status == "Listening" {
                        (255.0, 118.0, 108.0)
                    } else {
                        (56.0, 189.0, 248.0)
                    };
                    let peak_col = if m.status == "Listening" {
                        (255.0, 210.0, 198.0)
                    } else {
                        (186.0, 238.0, 255.0)
                    };
                    for (bi, &val) in m.bars.iter().enumerate() {
                        let bx_c = eq_left + 3.0 + (bi as f32) * 6.8;
                        let dx = x_f - bx_c;
                        if dx.abs() <= 4.0 {
                            let dy = y_f - 22.0;
                            let bar_half_h = 2.0 + val * 11.5;
                            let bd = sd_rounded_box(dx, dy, 1.65, bar_half_h, 1.65);
                            let ba = (0.65 - bd).clamp(0.0, 1.0);
                            if ba > 0.005 {
                                let hi = (val * 0.65).clamp(0.0, 1.0);
                                let bcol = (
                                    eq_col.0 + (peak_col.0 - eq_col.0) * hi,
                                    eq_col.1 + (peak_col.1 - eq_col.1) * hi,
                                    eq_col.2 + (peak_col.2 - eq_col.2) * hi,
                                );
                                col = blend_over(col, bcol, ba * 0.95);
                            }
                        }
                    }
                }
            }

            // Smooth anti-aliased outer border
            let border_t = (1.0 - (d + 0.55).abs() / 1.05).clamp(0.0, 1.0) * 0.88;
            if border_t > 0.0 {
                col = blend_over(col, border_col, border_t);
            }

            let a = (cov * max_alpha).round().clamp(0.0, 255.0);
            let af = a / 255.0;
            pixels[idx] = (col.2 * af).round().clamp(0.0, 255.0) as u8;
            pixels[idx + 1] = (col.1 * af).round().clamp(0.0, 255.0) as u8;
            pixels[idx + 2] = (col.0 * af).round().clamp(0.0, 255.0) as u8;
            pixels[idx + 3] = a as u8;
        }
    }

    // 3. Push premultiplied surface to Windows compositor
    let dst_pt = POINT { x: pos_x, y: pos_y };
    let dst_sz = SIZE { cx: w, cy: h };
    let src_pt = POINT { x: 0, y: 0 };
    let blend = BLENDFUNCTION {
        BlendOp: AC_SRC_OVER as u8,
        BlendFlags: 0,
        SourceConstantAlpha: 255,
        AlphaFormat: AC_SRC_ALPHA as u8,
    };
    let _ = unsafe {
        UpdateLayeredWindow(
            hwnd,
            None,
            Some(&dst_pt),
            Some(&dst_sz),
            Some(mem),
            Some(&src_pt),
            COLORREF(0),
            Some(&blend),
            ULW_ALPHA,
        )
    };

    let _ = unsafe { SelectObject(mem, old_bmp) };
    let _ = unsafe { DeleteObject(dib.into()) };
    let _ = unsafe { DeleteDC(mem) };
}

unsafe extern "system" fn hud_wnd_proc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    let ptr = unsafe { GetWindowLongPtrW(hwnd, GWLP_USERDATA) } as *const SharedHud;
    match msg {
        WM_ERASEBKGND => return LRESULT(1),
        WM_NCHITTEST => return LRESULT(HTTRANSPARENT as isize),
        WM_TIMER => {
            if wparam.0 == TIMER_FRAME && !ptr.is_null() {
                let shared = unsafe { &*ptr };
                let target_mic = f32::from_bits(shared.mic_level_bits.load(Ordering::Relaxed));
                let (snap, keep_timer) = if let Ok(mut m) = shared.model.lock() {
                    let changed = m.step_animation(target_mic);
                    let active = m.is_active_anim(target_mic);
                    (changed.then(|| m.clone()), active)
                } else {
                    (None, false)
                };
                if let Some(model) = snap {
                    unsafe { render_layered(hwnd, &model) };
                }
                if !keep_timer {
                    shared.timer_running.store(false, Ordering::Relaxed);
                    let _ = unsafe { KillTimer(Some(hwnd), TIMER_FRAME) };
                }
            }
            return LRESULT(0);
        }
        WM_HUD_REFRESH => {
            if !ptr.is_null() {
                let shared = unsafe { &*ptr };
                let target_mic = f32::from_bits(shared.mic_level_bits.load(Ordering::Relaxed));
                let (snap, need_timer) = if let Ok(mut m) = shared.model.lock() {
                    m.step_animation(target_mic);
                    let active = m.is_active_anim(target_mic);
                    (Some(m.clone()), active)
                } else {
                    (None, false)
                };
                if let Some(model) = snap {
                    unsafe { render_layered(hwnd, &model) };
                }
                if need_timer {
                    shared.timer_running.store(true, Ordering::Relaxed);
                    let _ = unsafe { SetTimer(Some(hwnd), TIMER_FRAME, FRAME_MS, None) };
                }
            }
            return LRESULT(0);
        }
        WM_HUD_CLOSE => {
            let _ = unsafe { DestroyWindow(hwnd) };
            return LRESULT(0);
        }
        WM_DESTROY => {
            let _ = unsafe { KillTimer(Some(hwnd), TIMER_FRAME) };
            unsafe { PostQuitMessage(0) };
            return LRESULT(0);
        }
        _ => {}
    }
    unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) }
}

/// Render the bottom-left persistent Thought & Activity history panel using
/// the same 32-bit per-pixel anti-aliased SDF rounded card renderer.
unsafe fn render_log_panel(hwnd: HWND, m: &HudModel) {
    let w = LOG_W;
    let h = LOG_H;
    let screen_h = unsafe { GetSystemMetrics(SM_CYSCREEN) };
    let mut win_rc = RECT::default();
    let has_pos = unsafe { GetWindowRect(hwnd, &mut win_rc) }.is_ok();
    let (pos_x, pos_y) = if has_pos && (win_rc.right - win_rc.left) > 0 {
        (win_rc.left, win_rc.top)
    } else {
        (LOG_MARGIN_LEFT, (screen_h - h - LOG_MARGIN_BOTTOM).max(60))
    };

    let bmi = BITMAPINFO {
        bmiHeader: BITMAPINFOHEADER {
            biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
            biWidth: w,
            biHeight: -h,
            biPlanes: 1,
            biBitCount: 32,
            biCompression: BI_RGB.0,
            ..Default::default()
        },
        ..Default::default()
    };

    let mem = unsafe { CreateCompatibleDC(None) };
    let mut bits_ptr: *mut std::ffi::c_void = std::ptr::null_mut();
    let Ok(dib) = (unsafe { CreateDIBSection(Some(mem), &bmi, DIB_RGB_COLORS, &mut bits_ptr, None, 0) }) else {
        let _ = unsafe { DeleteDC(mem) };
        return;
    };
    if bits_ptr.is_null() {
        let _ = unsafe { DeleteObject(dib.into()) };
        let _ = unsafe { DeleteDC(mem) };
        return;
    }
    let old_bmp = unsafe { SelectObject(mem, dib.into()) };

    let full_rc = RECT {
        left: 0,
        top: 0,
        right: w,
        bottom: h,
    };
    let bg = unsafe { CreateSolidBrush(rgb(13, 16, 23)) };
    unsafe { FillRect(mem, &full_rc, bg) };
    let _ = unsafe { DeleteObject(bg.into()) };

    let make_font = |height: i32, weight: i32| -> HFONT {
        unsafe {
            CreateFontW(
                height,
                0,
                0,
                0,
                weight,
                0,
                0,
                0,
                DEFAULT_CHARSET,
                FONT_OUTPUT_PRECISION(0),
                FONT_CLIP_PRECISION(0),
                CLEARTYPE_QUALITY,
                0,
                w!("Segoe UI"),
            )
        }
    };
    let font_hdr = make_font(-12, 700);
    let font_row = make_font(-12, 400);
    let _ = unsafe { SetBkMode(mem, TRANSPARENT) };
    let old_font = unsafe { SelectObject(mem, font_hdr.into()) };

    unsafe { SetTextColor(mem, rgb(148, 168, 204)) };
    let mut hdr_rc = RECT {
        left: 16,
        top: 10,
        right: w - 16,
        bottom: 28,
    };
    let mut hdr_txt = to_wide("MODEL THOUGHTS & ACTIVITY");
    unsafe { DrawTextW(mem, &mut hdr_txt, &mut hdr_rc, DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX) };

    let div = unsafe { CreateSolidBrush(rgb(30, 38, 54)) };
    let div_rc = RECT {
        left: 14,
        top: 32,
        right: w - 14,
        bottom: 33,
    };
    unsafe { FillRect(mem, &div_rc, div) };
    let _ = unsafe { DeleteObject(div.into()) };

    let _ = unsafe { SelectObject(mem, font_row.into()) };
    let mut y = 39;
    if m.history.is_empty() {
        unsafe { SetTextColor(mem, rgb(118, 130, 154)) };
        let mut empty_rc = RECT {
            left: 16,
            top: y,
            right: w - 16,
            bottom: y + 22,
        };
        let mut empty_txt = to_wide("Waiting for your voice or text command...");
        unsafe { DrawTextW(mem, &mut empty_txt, &mut empty_rc, DT_LEFT | DT_SINGLELINE | DT_NOPREFIX) };
    } else {
        for entry in &m.history {
            if y + 20 > h - 10 {
                break;
            }
            let (prefix, col) = match entry.kind {
                LogKind::Heard => ("🎤", rgb(243, 246, 252)),
                LogKind::Thought => ("💭", rgb(147, 197, 253)),
                LogKind::StepPending => ("●", rgb(253, 186, 116)),
                LogKind::StepOk => ("✓", rgb(110, 231, 183)),
                LogKind::StepFail => ("✕", rgb(252, 165, 165)),
                LogKind::Say => ("💬", rgb(186, 230, 253)),
                LogKind::Error => ("⚠", rgb(248, 113, 113)),
            };
            unsafe { SetTextColor(mem, col) };
            let mut r_rc = RECT {
                left: 16,
                top: y,
                right: w - 16,
                bottom: y + 20,
            };
            let mut line = to_wide(&format!("{prefix}  {}", entry.text));
            unsafe {
                DrawTextW(
                    mem,
                    &mut line,
                    &mut r_rc,
                    DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX | DT_END_ELLIPSIS,
                )
            };
            y += 22;
        }
    }

    let _ = unsafe { SelectObject(mem, old_font) };
    let _ = unsafe { DeleteObject(font_hdr.into()) };
    let _ = unsafe { DeleteObject(font_row.into()) };

    // Apply smooth SDF anti-aliased rounded card mask & subtle border
    let total_px = (w * h) as usize;
    let pixels = unsafe { std::slice::from_raw_parts_mut(bits_ptr as *mut u8, total_px * 4) };
    let half_w = (w as f32) * 0.5;
    let half_h = (h as f32) * 0.5;
    let bx = half_w - 1.2;
    let by = half_h - 1.2;
    let radius = 16.0f32;
    let max_alpha = 226.0f32;
    let border_col = (54.0f32, 66.0f32, 90.0f32);

    for py in 0..h {
        let fy = (py as f32 + 0.5) - half_h;
        let y_f = py as f32 + 0.5;
        let row_off = (py * w) as usize * 4;
        for px in 0..w {
            let fx = (px as f32 + 0.5) - half_w;
            let d = sd_rounded_box(fx, fy, bx, by, radius);
            let idx = row_off + (px as usize) * 4;
            let cov = (0.65 - d).clamp(0.0, 1.0);
            if cov <= 0.001 {
                pixels[idx] = 0;
                pixels[idx + 1] = 0;
                pixels[idx + 2] = 0;
                pixels[idx + 3] = 0;
                continue;
            }
            let mut col = (
                pixels[idx + 2] as f32,
                pixels[idx + 1] as f32,
                pixels[idx] as f32,
            );
            if y_f < 16.0 {
                let sheen = ((16.0 - y_f) / 16.0).powi(2) * 0.045;
                col = blend_over(col, (255.0, 255.0, 255.0), sheen);
            }
            let border_t = (1.0 - (d + 0.55).abs() / 1.05).clamp(0.0, 1.0) * 0.85;
            if border_t > 0.0 {
                col = blend_over(col, border_col, border_t);
            }
            let a = (cov * max_alpha).round().clamp(0.0, 255.0);
            let af = a / 255.0;
            pixels[idx] = (col.2 * af).round().clamp(0.0, 255.0) as u8;
            pixels[idx + 1] = (col.1 * af).round().clamp(0.0, 255.0) as u8;
            pixels[idx + 2] = (col.0 * af).round().clamp(0.0, 255.0) as u8;
            pixels[idx + 3] = a as u8;
        }
    }

    let dst_pt = POINT { x: pos_x, y: pos_y };
    let dst_sz = SIZE { cx: w, cy: h };
    let src_pt = POINT { x: 0, y: 0 };
    let blend = BLENDFUNCTION {
        BlendOp: AC_SRC_OVER as u8,
        BlendFlags: 0,
        SourceConstantAlpha: 255,
        AlphaFormat: AC_SRC_ALPHA as u8,
    };
    let _ = unsafe {
        UpdateLayeredWindow(
            hwnd,
            None,
            Some(&dst_pt),
            Some(&dst_sz),
            Some(mem),
            Some(&src_pt),
            COLORREF(0),
            Some(&blend),
            ULW_ALPHA,
        )
    };

    let _ = unsafe { SelectObject(mem, old_bmp) };
    let _ = unsafe { DeleteObject(dib.into()) };
    let _ = unsafe { DeleteDC(mem) };
}

unsafe extern "system" fn log_wnd_proc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    let ptr = unsafe { GetWindowLongPtrW(hwnd, GWLP_USERDATA) } as *const SharedHud;
    match msg {
        WM_ERASEBKGND => return LRESULT(1),
        WM_NCHITTEST => return LRESULT(HTTRANSPARENT as isize),
        WM_HUD_REFRESH => {
            if !ptr.is_null() {
                let shared = unsafe { &*ptr };
                let snap = shared.model.lock().ok().map(|m| m.clone());
                if let Some(model) = snap {
                    unsafe { render_log_panel(hwnd, &model) };
                }
            }
            return LRESULT(0);
        }
        WM_HUD_CLOSE => {
            let _ = unsafe { DestroyWindow(hwnd) };
            return LRESULT(0);
        }
        _ => {}
    }
    unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) }
}

fn run_hud_thread(shared: Arc<SharedHud>) {
    unsafe {
        let Ok(module) = GetModuleHandleW(None) else {
            return;
        };
        let module = HINSTANCE(module.0);
        let class_name = w!("FreefallSkydivePill60FpsClass");
        let wc = WNDCLASSW {
            style: CS_HREDRAW | CS_VREDRAW,
            lpfnWndProc: Some(hud_wnd_proc),
            hInstance: module,
            lpszClassName: class_name,
            ..Default::default()
        };
        let _ = RegisterClassW(&wc);

        let log_class_name = w!("FreefallThoughtLogPanelClass");
        let log_wc = WNDCLASSW {
            style: CS_HREDRAW | CS_VREDRAW,
            lpfnWndProc: Some(log_wnd_proc),
            hInstance: module,
            lpszClassName: log_class_name,
            ..Default::default()
        };
        let _ = RegisterClassW(&log_wc);

        let screen_w = GetSystemMetrics(SM_CXSCREEN);
        let screen_h = GetSystemMetrics(SM_CYSCREEN);
        let x = ((screen_w - COMPACT_W as i32) / 2).max(12);

        let title = to_wide("Freefall Pill");
        let Ok(hwnd) = CreateWindowExW(
            WINDOW_EX_STYLE(
                WS_EX_TOPMOST.0 | WS_EX_TOOLWINDOW.0 | WS_EX_NOACTIVATE.0 | WS_EX_LAYERED.0 | WS_EX_TRANSPARENT.0,
            ),
            class_name,
            PCWSTR(title.as_ptr()),
            WINDOW_STYLE(WS_POPUP.0 | WS_VISIBLE.0),
            x,
            TOP_MARGIN,
            COMPACT_W as i32,
            COMPACT_H as i32,
            None,
            None,
            Some(module),
            None,
        ) else {
            return;
        };

        let log_title = to_wide("Freefall Thought Log");
        let log_y = (screen_h - LOG_H - LOG_MARGIN_BOTTOM).max(60);
        let log_hwnd = CreateWindowExW(
            WINDOW_EX_STYLE(
                WS_EX_TOPMOST.0 | WS_EX_TOOLWINDOW.0 | WS_EX_NOACTIVATE.0 | WS_EX_LAYERED.0 | WS_EX_TRANSPARENT.0,
            ),
            log_class_name,
            PCWSTR(log_title.as_ptr()),
            WINDOW_STYLE(WS_POPUP.0 | WS_VISIBLE.0),
            LOG_MARGIN_LEFT,
            log_y,
            LOG_W,
            LOG_H,
            None,
            None,
            Some(module),
            None,
        )
        .ok();

        // Hide from screen capture unless FREEFALL_SHOW_OVERLAY_IN_CAPTURE=1 (for OBS recording).
        let show_in_capture = std::env::var("FREEFALL_SHOW_OVERLAY_IN_CAPTURE")
            .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on"))
            .unwrap_or(false);
        if !show_in_capture {
            let _ = SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE);
            if let Some(lh) = log_hwnd {
                let _ = SetWindowDisplayAffinity(lh, WDA_EXCLUDEFROMCAPTURE);
            }
        }

        let ptr = Arc::as_ptr(&shared) as isize;
        SetWindowLongPtrW(hwnd, GWLP_USERDATA, ptr);
        if let Ok(mut slot) = shared.hwnd.lock() {
            *slot = hwnd.0 as isize;
        }
        if let Some(lh) = log_hwnd {
            SetWindowLongPtrW(lh, GWLP_USERDATA, ptr);
            if let Ok(mut slot) = shared.log_hwnd.lock() {
                *slot = lh.0 as isize;
            }
        }

        if let Ok(m) = shared.model.lock() {
            let snap = m.clone();
            drop(m);
            render_layered(hwnd, &snap);
            if let Some(lh) = log_hwnd {
                render_log_panel(lh, &snap);
            }
        }

        let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
        if let Some(lh) = log_hwnd {
            let _ = ShowWindow(lh, SW_SHOWNOACTIVATE);
        }

        let mut msg = MSG::default();
        while GetMessageW(&mut msg, None, 0, 0).0 > 0 {
            let _ = TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }

        if let Ok(mut slot) = shared.hwnd.lock() {
            *slot = 0;
        }
        if let Ok(mut slot) = shared.log_hwnd.lock() {
            *slot = 0;
        }
    }
}
