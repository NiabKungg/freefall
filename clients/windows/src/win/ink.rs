//! Fullscreen click-through transparent drawing overlay (`ink.draw`) for Windows.
//!
//! - Uses `WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_LAYERED | WS_EX_TRANSPARENT`
//!   so mouse clicks pass straight through to underlying apps and focus is never stolen.
//! - Excluded from AI screen capture (`WDA_EXCLUDEFROMCAPTURE`).
//! - Supports `rect`/`box`/`highlight`, `circle`, `arrow`, `label`/`point`/`step`, and `clear`,
//!   with automatic TTL expiration and zero CPU usage while idle.

use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use freefall_client_core::protocol::{InkDraw, Value};
use windows::Win32::Foundation::{COLORREF, HINSTANCE, HWND, LPARAM, LRESULT, POINT, RECT, SIZE, WPARAM};
use windows::Win32::Graphics::Gdi::{
    AC_SRC_ALPHA, AC_SRC_OVER, BI_RGB, BITMAPINFO, BITMAPINFOHEADER, BLENDFUNCTION, CLEARTYPE_QUALITY,
    CreateCompatibleDC, CreateDIBSection, CreateFontW, DEFAULT_CHARSET, DIB_RGB_COLORS, DT_LEFT, DT_NOPREFIX,
    DT_SINGLELINE, DT_VCENTER, DeleteDC, DeleteObject, DrawTextW, FONT_CLIP_PRECISION, FONT_OUTPUT_PRECISION, HFONT,
    SelectObject, SetBkMode, SetTextColor, TRANSPARENT,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::WindowsAndMessaging::{
    CS_HREDRAW, CS_VREDRAW, CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, GWLP_USERDATA,
    GetMessageW, GetSystemMetrics, GetWindowLongPtrW, KillTimer, MSG, PostMessageW, PostQuitMessage, RegisterClassW,
    SM_CXSCREEN, SM_CYSCREEN, SW_SHOWNOACTIVATE, SetTimer, SetWindowDisplayAffinity, SetWindowLongPtrW, ShowWindow,
    TranslateMessage, ULW_ALPHA, UpdateLayeredWindow, WDA_EXCLUDEFROMCAPTURE, WINDOW_EX_STYLE, WINDOW_STYLE, WM_APP,
    WM_DESTROY, WM_TIMER, WNDCLASSW, WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_EX_TOPMOST,
    WS_EX_TRANSPARENT, WS_POPUP, WS_VISIBLE,
};
use windows::core::w;

const WM_INK_REFRESH: u32 = WM_APP + 11;
const WM_INK_CLOSE: u32 = WM_APP + 12;
const TIMER_TTL: usize = 2;

#[derive(Clone)]
enum ShapeKind {
    Rect { x: f32, y: f32, w: f32, h: f32, label: String },
    Circle { x: f32, y: f32, r: f32, label: String },
    Arrow { x1: f32, y1: f32, x2: f32, y2: f32, label: String },
    Label { x: f32, y: f32, text: String },
}

#[derive(Clone)]
struct ShapeItem {
    id: Option<String>,
    kind: ShapeKind,
    color: (u8, u8, u8),
    expires_at: Instant,
}

#[derive(Clone)]
pub struct InkHandle {
    items: Arc<Mutex<Vec<ShapeItem>>>,
    hwnd_raw: Arc<Mutex<isize>>,
}

impl InkHandle {
    pub fn apply(&self, draw: &InkDraw) {
        let shape = draw.shape.as_deref().unwrap_or("").to_ascii_lowercase();
        let clear = draw.clear == Some(true) || shape == "clear";
        let mut items = self.items.lock().unwrap_or_else(|e| e.into_inner());
        if clear {
            items.clear();
        } else if let Some(kind) = parse_shape(&shape, draw.params.as_ref()) {
            let ttl = Duration::from_millis(draw.ttl_ms.unwrap_or(3500).clamp(400, 30_000));
            let color = parse_hex_color(draw.color.as_deref());
            if let Some(id) = draw.id.as_ref() {
                items.retain(|it| it.id.as_deref() != Some(id.as_str()));
            }
            items.push(ShapeItem {
                id: draw.id.clone(),
                kind,
                color,
                expires_at: Instant::now() + ttl,
            });
            if items.len() > 24 {
                let extra = items.len() - 24;
                items.drain(0..extra);
            }
        }
        drop(items);
        let raw = *self.hwnd_raw.lock().unwrap_or_else(|e| e.into_inner());
        if raw != 0 {
            unsafe {
                let _ = PostMessageW(Some(HWND(raw as *mut _)), WM_INK_REFRESH, WPARAM(0), LPARAM(0));
            }
        }
    }
}

pub struct InkOverlay {
    handle: InkHandle,
    thread: Option<JoinHandle<()>>,
}

impl InkOverlay {
    pub fn start() -> Self {
        let items = Arc::new(Mutex::new(Vec::<ShapeItem>::new()));
        let hwnd_raw = Arc::new(Mutex::new(0isize));
        let handle = InkHandle {
            items: items.clone(),
            hwnd_raw: hwnd_raw.clone(),
        };
        let thread = std::thread::Builder::new()
            .name("freefall-ink-overlay".into())
            .spawn(move || run_ink_window(items, hwnd_raw))
            .ok();
        InkOverlay { handle, thread }
    }

    pub fn handle(&self) -> InkHandle {
        self.handle.clone()
    }
}

impl Drop for InkOverlay {
    fn drop(&mut self) {
        let raw = *self.handle.hwnd_raw.lock().unwrap_or_else(|e| e.into_inner());
        if raw != 0 {
            unsafe {
                let _ = PostMessageW(Some(HWND(raw as *mut _)), WM_INK_CLOSE, WPARAM(0), LPARAM(0));
            }
        }
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}

fn f32_field(v: &Value, key: &str) -> Option<f32> {
    v.get(key).and_then(|x| x.as_f64()).map(|x| x as f32)
}

fn str_field(v: &Value, key: &str) -> String {
    v.get(key)
        .and_then(|x| x.as_str())
        .unwrap_or_default()
        .trim()
        .to_string()
}

fn parse_shape(shape: &str, params: Option<&Value>) -> Option<ShapeKind> {
    let p = params?;
    match shape {
        "rect" | "box" | "highlight" => {
            let x = f32_field(p, "x")?;
            let y = f32_field(p, "y")?;
            let w = f32_field(p, "w").or_else(|| f32_field(p, "width"))?;
            let h = f32_field(p, "h").or_else(|| f32_field(p, "height"))?;
            Some(ShapeKind::Rect {
                x,
                y,
                w,
                h,
                label: str_field(p, "label"),
            })
        }
        "circle" => {
            let x = f32_field(p, "x")?;
            let y = f32_field(p, "y")?;
            let r = f32_field(p, "r").or_else(|| f32_field(p, "radius")).unwrap_or(28.0);
            Some(ShapeKind::Circle {
                x,
                y,
                r,
                label: str_field(p, "label"),
            })
        }
        "arrow" => {
            let x1 = f32_field(p, "x1")?;
            let y1 = f32_field(p, "y1")?;
            let x2 = f32_field(p, "x2")?;
            let y2 = f32_field(p, "y2")?;
            Some(ShapeKind::Arrow {
                x1,
                y1,
                x2,
                y2,
                label: str_field(p, "label"),
            })
        }
        "label" | "point" | "step" | "card" => {
            let x = f32_field(p, "x")?;
            let y = f32_field(p, "y")?;
            let mut text = str_field(p, "text");
            if text.is_empty() {
                text = str_field(p, "label");
            }
            if shape == "step"
                && let Some(k) = p.get("k").and_then(|v| v.as_i64())
            {
                text = if text.is_empty() {
                    format!("{k}")
                } else {
                    format!("{k}. {text}")
                };
            }
            Some(ShapeKind::Label { x, y, text })
        }
        _ => None,
    }
}

fn parse_hex_color(raw: Option<&str>) -> (u8, u8, u8) {
    let s = raw.unwrap_or("").trim().to_ascii_lowercase();
    match s.as_str() {
        "red" => return (239, 68, 68),
        "green" => return (52, 211, 153),
        "yellow" | "amber" => return (251, 191, 36),
        "purple" => return (168, 85, 247),
        _ => {}
    }
    let hex = s.strip_prefix('#').unwrap_or(&s);
    if hex.len() == 6
        && let (Ok(r), Ok(g), Ok(b)) = (
            u8::from_str_radix(&hex[0..2], 16),
            u8::from_str_radix(&hex[2..4], 16),
            u8::from_str_radix(&hex[4..6], 16),
        )
    {
        return (r, g, b);
    }
    (66, 153, 255) // crisp Skydive blue default
}

struct InkWndState {
    items: Arc<Mutex<Vec<ShapeItem>>>,
    font: HFONT,
    screen_w: i32,
    screen_h: i32,
}

#[inline]
fn blend_px(buf: &mut [u32], w: i32, h: i32, x: i32, y: i32, r: u8, g: u8, b: u8, alpha: f32) {
    if x < 0 || y < 0 || x >= w || y >= h || alpha <= 0.004 {
        return;
    }
    let a = alpha.clamp(0.0, 1.0);
    let idx = (y as usize) * (w as usize) + (x as usize);
    let dst = buf[idx];
    let da = ((dst >> 24) & 0xFF) as f32 / 255.0;
    let dr = ((dst >> 16) & 0xFF) as f32;
    let dg = ((dst >> 8) & 0xFF) as f32;
    let db = (dst & 0xFF) as f32;
    let inv = 1.0 - a;
    let out_a = (a + da * inv).clamp(0.0, 1.0);
    let out_r = (r as f32 * a + dr * inv).min(255.0) as u32;
    let out_g = (g as f32 * a + dg * inv).min(255.0) as u32;
    let out_b = (b as f32 * a + db * inv).min(255.0) as u32;
    buf[idx] = ((out_a * 255.0) as u32) << 24 | (out_r << 16) | (out_g << 8) | out_b;
}

fn draw_rect_outline(buf: &mut [u32], sw: i32, sh: i32, x: f32, y: f32, w: f32, h: f32, col: (u8, u8, u8)) {
    let x0 = (x - 4.0).floor() as i32;
    let y0 = (y - 4.0).floor() as i32;
    let x1 = (x + w + 4.0).ceil() as i32;
    let y1 = (y + h + 4.0).ceil() as i32;
    let cx = x + w * 0.5;
    let cy = y + h * 0.5;
    let hx = (w * 0.5).max(2.0);
    let hy = (h * 0.5).max(2.0);
    let rad = 8.0f32.min(hx).min(hy);
    for py in y0.max(0)..=y1.min(sh - 1) {
        for px in x0.max(0)..=x1.min(sw - 1) {
            let qx = (px as f32 + 0.5 - cx).abs() - (hx - rad);
            let qy = (py as f32 + 0.5 - cy).abs() - (hy - rad);
            let d = (qx.max(0.0).hypot(qy.max(0.0)) + qx.max(qy).min(0.0) - rad).abs();
            if d < 3.2 {
                let a = (1.0 - (d - 1.4).max(0.0) / 1.8).clamp(0.0, 1.0);
                blend_px(buf, sw, sh, px, py, col.0, col.1, col.2, a * 0.92);
            }
        }
    }
}

fn draw_circle_ring(buf: &mut [u32], sw: i32, sh: i32, cx: f32, cy: f32, r: f32, col: (u8, u8, u8)) {
    let pad = r + 5.0;
    let x0 = (cx - pad).floor() as i32;
    let y0 = (cy - pad).floor() as i32;
    let x1 = (cx + pad).ceil() as i32;
    let y1 = (cy + pad).ceil() as i32;
    for py in y0.max(0)..=y1.min(sh - 1) {
        for px in x0.max(0)..=x1.min(sw - 1) {
            let dist = ((px as f32 + 0.5 - cx).hypot(py as f32 + 0.5 - cy) - r).abs();
            if dist < 3.5 {
                let a = (1.0 - (dist - 1.6).max(0.0) / 1.9).clamp(0.0, 1.0);
                blend_px(buf, sw, sh, px, py, col.0, col.1, col.2, a * 0.95);
            }
        }
    }
}

fn draw_segment(buf: &mut [u32], sw: i32, sh: i32, x1: f32, y1: f32, x2: f32, y2: f32, col: (u8, u8, u8)) {
    let min_x = x1.min(x2).floor() as i32 - 4;
    let max_x = x1.max(x2).ceil() as i32 + 4;
    let min_y = y1.min(y2).floor() as i32 - 4;
    let max_y = y1.max(y2).ceil() as i32 + 4;
    let dx = x2 - x1;
    let dy = y2 - y1;
    let len_sq = (dx * dx + dy * dy).max(1.0);
    for py in min_y.max(0)..=max_y.min(sh - 1) {
        for px in min_x.max(0)..=max_x.min(sw - 1) {
            let fx = px as f32 + 0.5;
            let fy = py as f32 + 0.5;
            let t = (((fx - x1) * dx + (fy - y1) * dy) / len_sq).clamp(0.0, 1.0);
            let d = (fx - (x1 + t * dx)).hypot(fy - (y1 + t * dy));
            if d < 3.0 {
                let a = (1.0 - (d - 1.5).max(0.0) / 1.5).clamp(0.0, 1.0);
                blend_px(buf, sw, sh, px, py, col.0, col.1, col.2, a * 0.95);
            }
        }
    }
}

fn draw_pill_bg(buf: &mut [u32], sw: i32, sh: i32, x: i32, y: i32, w: i32, h: i32, col: (u8, u8, u8)) {
    let cx = x as f32 + w as f32 * 0.5;
    let cy = y as f32 + h as f32 * 0.5;
    let hx = (w as f32 * 0.5).max(4.0);
    let hy = (h as f32 * 0.5).max(4.0);
    let rad = (hy).min(hx);
    for py in (y - 1).max(0)..=(y + h + 1).min(sh - 1) {
        for px in (x - 1).max(0)..=(x + w + 1).min(sw - 1) {
            let qx = (px as f32 + 0.5 - cx).abs() - (hx - rad);
            let qy = (py as f32 + 0.5 - cy).abs() - (hy - rad);
            let sd = qx.max(0.0).hypot(qy.max(0.0)) + qx.max(qy).min(0.0) - rad;
            if sd < 1.2 {
                let a = (0.5 - sd).clamp(0.0, 1.0);
                let border = (sd > -1.8) as u8;
                if border != 0 {
                    blend_px(buf, sw, sh, px, py, col.0, col.1, col.2, a * 0.9);
                } else {
                    blend_px(buf, sw, sh, px, py, 16, 20, 30, a * 0.88);
                }
            }
        }
    }
}

fn render_ink(hwnd: HWND, st: &InkWndState) {
    let now = Instant::now();
    let active: Vec<ShapeItem> = {
        let mut guard = st.items.lock().unwrap_or_else(|e| e.into_inner());
        guard.retain(|it| it.expires_at > now);
        guard.clone()
    };

    let w = st.screen_w;
    let h = st.screen_h;
    unsafe {
        let mem_dc = CreateCompatibleDC(None);
        if mem_dc.is_invalid() {
            return;
        }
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
        let mut bits: *mut std::ffi::c_void = std::ptr::null_mut();
        let Ok(dib) = CreateDIBSection(Some(mem_dc), &bmi, DIB_RGB_COLORS, &mut bits, None, 0) else {
            let _ = DeleteDC(mem_dc);
            return;
        };
        let old_bmp = SelectObject(mem_dc, dib.into());
        let pixels = std::slice::from_raw_parts_mut(bits as *mut u32, (w * h) as usize);
        pixels.fill(0);

        let mut labels_to_draw: Vec<(i32, i32, i32, String)> = Vec::new();
        for item in &active {
            match &item.kind {
                ShapeKind::Rect { x, y, w: rw, h: rh, label } => {
                    draw_rect_outline(pixels, w, h, *x, *y, *rw, *rh, item.color);
                    if !label.is_empty() {
                        let pw = (label.chars().count() as i32 * 8 + 22).clamp(64, 340);
                        let px = (*x as i32).clamp(8, w - pw - 8);
                        let py = (*y as i32 - 30).max(8);
                        draw_pill_bg(pixels, w, h, px, py, pw, 26, item.color);
                        labels_to_draw.push((px + 10, py, pw - 16, label.clone()));
                    }
                }
                ShapeKind::Circle { x, y, r, label } => {
                    draw_circle_ring(pixels, w, h, *x, *y, *r, item.color);
                    if !label.is_empty() {
                        let pw = (label.chars().count() as i32 * 8 + 22).clamp(64, 340);
                        let px = ((*x - pw as f32 * 0.5) as i32).clamp(8, w - pw - 8);
                        let py = ((*y - *r) as i32 - 30).max(8);
                        draw_pill_bg(pixels, w, h, px, py, pw, 26, item.color);
                        labels_to_draw.push((px + 10, py, pw - 16, label.clone()));
                    }
                }
                ShapeKind::Arrow { x1, y1, x2, y2, label } => {
                    draw_segment(pixels, w, h, *x1, *y1, *x2, *y2, item.color);
                    let ang = (y2 - y1).atan2(x2 - x1);
                    let head = 12.0f32;
                    for sign in [-1.0f32, 1.0f32] {
                        let a = ang + std::f32::consts::PI + sign * 0.5;
                        draw_segment(pixels, w, h, *x2, *y2, x2 + head * a.cos(), y2 + head * a.sin(), item.color);
                    }
                    if !label.is_empty() {
                        let pw = (label.chars().count() as i32 * 8 + 22).clamp(64, 340);
                        let px = (*x1 as i32).clamp(8, w - pw - 8);
                        let py = (*y1 as i32 - 28).max(8);
                        draw_pill_bg(pixels, w, h, px, py, pw, 26, item.color);
                        labels_to_draw.push((px + 10, py, pw - 16, label.clone()));
                    }
                }
                ShapeKind::Label { x, y, text } => {
                    if !text.is_empty() {
                        let pw = (text.chars().count() as i32 * 8 + 24).clamp(68, 380);
                        let px = ((*x - pw as f32 * 0.5) as i32).clamp(8, w - pw - 8);
                        let py = (*y as i32 - 14).clamp(8, h - 36);
                        draw_pill_bg(pixels, w, h, px, py, pw, 28, item.color);
                        labels_to_draw.push((px + 12, py, pw - 20, text.clone()));
                    }
                }
            }
        }

        if !labels_to_draw.is_empty() {
            let old_font = SelectObject(mem_dc, st.font.into());
            SetBkMode(mem_dc, TRANSPARENT);
            SetTextColor(mem_dc, COLORREF(0x00F5F7FA));
            for (lx, ly, lw, text) in &labels_to_draw {
                let mut wide: Vec<u16> = text.encode_utf16().collect();
                let mut rc = RECT {
                    left: *lx,
                    top: *ly,
                    right: lx + lw,
                    bottom: ly + 26,
                };
                DrawTextW(mem_dc, &mut wide, &mut rc, DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX);
                // Fix alpha on GDI-drawn pixels inside the label pill.
                for py in rc.top.max(0)..rc.bottom.min(h) {
                    for px in rc.left.max(0)..rc.right.min(w) {
                        let idx = (py as usize) * (w as usize) + (px as usize);
                        let px_val = pixels[idx];
                        if (px_val & 0x00FF_FFFF) != 0 && (px_val >> 24) == 0 {
                            pixels[idx] = px_val | 0xFF00_0000;
                        }
                    }
                }
            }
            SelectObject(mem_dc, old_font);
        }

        let dst_pt = POINT { x: 0, y: 0 };
        let src_pt = POINT { x: 0, y: 0 };
        let size = SIZE { cx: w, cy: h };
        let blend = BLENDFUNCTION {
            BlendOp: AC_SRC_OVER as u8,
            BlendFlags: 0,
            SourceConstantAlpha: 255,
            AlphaFormat: AC_SRC_ALPHA as u8,
        };
        let _ = UpdateLayeredWindow(
            hwnd,
            None,
            Some(&dst_pt),
            Some(&size),
            Some(mem_dc),
            Some(&src_pt),
            COLORREF(0),
            Some(&blend),
            ULW_ALPHA,
        );

        SelectObject(mem_dc, old_bmp);
        let _ = DeleteObject(dib.into());
        let _ = DeleteDC(mem_dc);
    }

    if !active.is_empty() {
        unsafe {
            let _ = SetTimer(Some(hwnd), TIMER_TTL, 150, None);
        }
    } else {
        unsafe {
            let _ = KillTimer(Some(hwnd), TIMER_TTL);
        }
    }
}

unsafe extern "system" fn ink_wnd_proc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    let ptr = unsafe { GetWindowLongPtrW(hwnd, GWLP_USERDATA) } as *mut InkWndState;
    match msg {
        WM_INK_REFRESH | WM_TIMER => {
            if !ptr.is_null() {
                render_ink(hwnd, unsafe { &*ptr });
            }
            return LRESULT(0);
        }
        WM_INK_CLOSE => {
            let _ = unsafe { DestroyWindow(hwnd) };
            return LRESULT(0);
        }
        WM_DESTROY => {
            let _ = unsafe { KillTimer(Some(hwnd), TIMER_TTL) };
            unsafe { PostQuitMessage(0) };
            return LRESULT(0);
        }
        _ => {}
    }
    unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) }
}

fn run_ink_window(items: Arc<Mutex<Vec<ShapeItem>>>, hwnd_raw: Arc<Mutex<isize>>) {
    unsafe {
        let Ok(module) = GetModuleHandleW(None) else {
            return;
        };
        let hinst = HINSTANCE(module.0);
        let class_name = w!("FreefallInkOverlayClass");
        let wc = WNDCLASSW {
            style: CS_HREDRAW | CS_VREDRAW,
            lpfnWndProc: Some(ink_wnd_proc),
            hInstance: hinst,
            lpszClassName: class_name,
            ..Default::default()
        };
        let _ = RegisterClassW(&wc);

        let screen_w = GetSystemMetrics(SM_CXSCREEN).max(640);
        let screen_h = GetSystemMetrics(SM_CYSCREEN).max(480);
        let Ok(hwnd) = CreateWindowExW(
            WINDOW_EX_STYLE(
                WS_EX_TOPMOST.0 | WS_EX_TOOLWINDOW.0 | WS_EX_NOACTIVATE.0 | WS_EX_LAYERED.0 | WS_EX_TRANSPARENT.0,
            ),
            class_name,
            w!("Freefall Ink"),
            WINDOW_STYLE(WS_POPUP.0 | WS_VISIBLE.0),
            0,
            0,
            screen_w,
            screen_h,
            None,
            None,
            Some(hinst),
            None,
        ) else {
            return;
        };

        let show_in_capture = std::env::var("FREEFALL_SHOW_OVERLAY_IN_CAPTURE")
            .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on"))
            .unwrap_or(false);
        if !show_in_capture {
            let _ = SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE);
        }
        let font = CreateFontW(
            -14,
            0,
            0,
            0,
            600,
            0,
            0,
            0,
            DEFAULT_CHARSET,
            FONT_OUTPUT_PRECISION(0),
            FONT_CLIP_PRECISION(0),
            CLEARTYPE_QUALITY,
            0,
            w!("Segoe UI"),
        );

        let mut st = Box::new(InkWndState {
            items,
            font,
            screen_w,
            screen_h,
        });
        SetWindowLongPtrW(hwnd, GWLP_USERDATA, (&mut *st as *mut InkWndState) as isize);
        *hwnd_raw.lock().unwrap_or_else(|e| e.into_inner()) = hwnd.0 as isize;
        let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
        render_ink(hwnd, &st);

        let mut msg = MSG::default();
        while GetMessageW(&mut msg, None, 0, 0).0 > 0 {
            let _ = TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }

        *hwnd_raw.lock().unwrap_or_else(|e| e.into_inner()) = 0;
        let _ = DeleteObject(font.into());
    }
}
