//! Topmost Win32 confirmation popup with a countdown timer (fail-closed on timeout).
//!
//! Used by `ConfirmPolicy::Ask` (brain `confirm.request`) and by the first-type
//! guard when Drive mode is about to type into an unconfirmed Terminal/PowerShell window.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::channel;

use windows::Win32::Foundation::{HINSTANCE, HWND, LPARAM, LRESULT, WPARAM};
use windows::Win32::Graphics::Gdi::{COLOR_WINDOW, HBRUSH, UpdateWindow};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::WindowsAndMessaging::{
    BS_DEFPUSHBUTTON, BS_PUSHBUTTON, CS_HREDRAW, CS_VREDRAW, CreateWindowExW, DefWindowProcW, DestroyWindow,
    DispatchMessageW, GWLP_USERDATA, GetForegroundWindow, GetMessageW, GetSystemMetrics, GetWindowLongPtrW, KillTimer,
    MSG, PostQuitMessage, RegisterClassW, SM_CXSCREEN, SM_CYSCREEN, SW_SHOWNORMAL, SetForegroundWindow, SetTimer,
    SetWindowLongPtrW, SetWindowTextW, ShowWindow, TranslateMessage, WINDOW_EX_STYLE, WINDOW_STYLE, WM_CLOSE,
    WM_COMMAND, WM_DESTROY, WM_KEYDOWN, WM_TIMER, WNDCLASSW, WS_CAPTION, WS_CHILD, WS_EX_TOPMOST, WS_EX_TOOLWINDOW,
    WS_SYSMENU, WS_TABSTOP, WS_VISIBLE,
};
use windows::core::{PCWSTR, w};

const ID_ALLOW: usize = 101;
const ID_CANCEL: usize = 102;
const TIMER_ID: usize = 1;
const VK_ESCAPE: usize = 0x1B;
const VK_RETURN: usize = 0x0D;
const VK_Y: usize = 0x59;
const VK_N: usize = 0x4E;

struct DialogState {
    approved: AtomicBool,
    remaining_secs: u64,
    countdown_hwnd: HWND,
}

fn to_wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

unsafe extern "system" fn wnd_proc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    let ptr = unsafe { GetWindowLongPtrW(hwnd, GWLP_USERDATA) } as *mut DialogState;
    match msg {
        WM_COMMAND => {
            let id = wparam.0 & 0xFFFF;
            if id == ID_ALLOW {
                if !ptr.is_null() {
                    unsafe { (*ptr).approved.store(true, Ordering::SeqCst) };
                }
                let _ = unsafe { DestroyWindow(hwnd) };
                return LRESULT(0);
            }
            if id == ID_CANCEL {
                let _ = unsafe { DestroyWindow(hwnd) };
                return LRESULT(0);
            }
        }
        WM_KEYDOWN => {
            let vk = wparam.0;
            if vk == VK_Y || vk == VK_RETURN {
                if !ptr.is_null() {
                    unsafe { (*ptr).approved.store(true, Ordering::SeqCst) };
                }
                let _ = unsafe { DestroyWindow(hwnd) };
                return LRESULT(0);
            }
            if vk == VK_N || vk == VK_ESCAPE {
                let _ = unsafe { DestroyWindow(hwnd) };
                return LRESULT(0);
            }
        }
        WM_TIMER => {
            if wparam.0 == TIMER_ID && !ptr.is_null() {
                let state = unsafe { &mut *ptr };
                if state.remaining_secs <= 1 {
                    let _ = unsafe { DestroyWindow(hwnd) };
                    return LRESULT(0);
                }
                state.remaining_secs -= 1;
                let text = to_wide(&format!(
                    "Auto-cancel in {}s (press Y/Enter to Allow, N/Esc to Cancel)",
                    state.remaining_secs
                ));
                let _ = unsafe { SetWindowTextW(state.countdown_hwnd, PCWSTR(text.as_ptr())) };
                return LRESULT(0);
            }
        }
        WM_CLOSE => {
            let _ = unsafe { DestroyWindow(hwnd) };
            return LRESULT(0);
        }
        WM_DESTROY => {
            let _ = unsafe { KillTimer(Some(hwnd), TIMER_ID) };
            unsafe { PostQuitMessage(0) };
            return LRESULT(0);
        }
        _ => {}
    }
    unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) }
}

/// Show a topmost Win32 confirmation popup with a `timeout_secs` countdown.
/// Returns `true` only if the user explicitly clicks Allow or presses Y/Enter
/// before the timer expires. Any error, close, Cancel, or timeout returns `false`.
pub fn ask_confirmation(summary: &str, timeout_secs: u64) -> bool {
    let summary = summary.to_string();
    let timeout_secs = timeout_secs.clamp(1, 10);
    // Remember the foreground window so we can restore focus when the user approves.
    let prev_hwnd = unsafe { GetForegroundWindow() }.0 as isize;
    let (tx, rx) = channel::<bool>();

    let spawned = std::thread::Builder::new()
        .name("freefall-confirm-popup".into())
        .spawn(move || {
            let approved = run_dialog(&summary, timeout_secs);
            let _ = tx.send(approved);
        });

    let approved = match spawned {
        Ok(handle) => {
            let res = rx.recv().unwrap_or(false);
            let _ = handle.join();
            res
        }
        Err(_) => false,
    };
    if approved && prev_hwnd != 0 {
        // Restore focus back to the previous window so the approved action lands there.
        unsafe {
            let _ = SetForegroundWindow(HWND(prev_hwnd as *mut _));
        }
        std::thread::sleep(std::time::Duration::from_millis(100));
    }
    approved
}

fn run_dialog(summary: &str, timeout_secs: u64) -> bool {
    unsafe {
        let module = match GetModuleHandleW(None) {
            Ok(m) => HINSTANCE(m.0),
            Err(_) => return false,
        };
        let class_name = w!("FreefallConfirmPopupClass");
        let wc = WNDCLASSW {
            style: CS_HREDRAW | CS_VREDRAW,
            lpfnWndProc: Some(wnd_proc),
            hInstance: module,
            hbrBackground: HBRUSH((COLOR_WINDOW.0 + 1) as *mut _),
            lpszClassName: class_name,
            ..Default::default()
        };
        let _ = RegisterClassW(&wc);

        let width = 500;
        let height = 230;
        let screen_w = GetSystemMetrics(SM_CXSCREEN);
        let screen_h = GetSystemMetrics(SM_CYSCREEN);
        let x = ((screen_w - width) / 2).max(20);
        let y = ((screen_h - height) / 2).max(20);

        let title = to_wide("Freefall Safety Confirmation");
        let Ok(hwnd) = CreateWindowExW(
            WINDOW_EX_STYLE(WS_EX_TOPMOST.0 | WS_EX_TOOLWINDOW.0),
            class_name,
            PCWSTR(title.as_ptr()),
            WINDOW_STYLE(WS_CAPTION.0 | WS_SYSMENU.0 | WS_VISIBLE.0),
            x,
            y,
            width,
            height,
            None,
            None,
            Some(module),
            None,
        ) else {
            return false;
        };

        let body_text = to_wide(&format!("Freefall wants to run a sensitive action:\r\n\r\n{summary}"));
        let _ = CreateWindowExW(
            WINDOW_EX_STYLE(0),
            w!("STATIC"),
            PCWSTR(body_text.as_ptr()),
            WINDOW_STYLE(WS_CHILD.0 | WS_VISIBLE.0),
            18,
            14,
            width - 50,
            95,
            Some(hwnd),
            None,
            Some(module),
            None,
        );

        let countdown_text = to_wide(&format!(
            "Auto-cancel in {}s (press Y/Enter to Allow, N/Esc to Cancel)",
            timeout_secs
        ));
        let Ok(countdown_hwnd) = CreateWindowExW(
            WINDOW_EX_STYLE(0),
            w!("STATIC"),
            PCWSTR(countdown_text.as_ptr()),
            WINDOW_STYLE(WS_CHILD.0 | WS_VISIBLE.0),
            18,
            114,
            width - 50,
            24,
            Some(hwnd),
            None,
            Some(module),
            None,
        ) else {
            let _ = DestroyWindow(hwnd);
            return false;
        };

        let allow_text = to_wide("Allow (Y)");
        let _ = CreateWindowExW(
            WINDOW_EX_STYLE(0),
            w!("BUTTON"),
            PCWSTR(allow_text.as_ptr()),
            WINDOW_STYLE(WS_CHILD.0 | WS_VISIBLE.0 | WS_TABSTOP.0 | BS_PUSHBUTTON as u32),
            width - 250,
            148,
            105,
            34,
            Some(hwnd),
            Some(windows::Win32::UI::WindowsAndMessaging::HMENU(ID_ALLOW as *mut _)),
            Some(module),
            None,
        );

        let cancel_text = to_wide("Cancel (N)");
        let _ = CreateWindowExW(
            WINDOW_EX_STYLE(0),
            w!("BUTTON"),
            PCWSTR(cancel_text.as_ptr()),
            WINDOW_STYLE(WS_CHILD.0 | WS_VISIBLE.0 | WS_TABSTOP.0 | BS_DEFPUSHBUTTON as u32),
            width - 135,
            148,
            105,
            34,
            Some(hwnd),
            Some(windows::Win32::UI::WindowsAndMessaging::HMENU(ID_CANCEL as *mut _)),
            Some(module),
            None,
        );

        let mut state = Box::new(DialogState {
            approved: AtomicBool::new(false),
            remaining_secs: timeout_secs,
            countdown_hwnd,
        });
        let state_ptr: *mut DialogState = &mut *state;
        SetWindowLongPtrW(hwnd, GWLP_USERDATA, state_ptr as isize);

        let _ = SetTimer(Some(hwnd), TIMER_ID, 1000, None);
        let _ = ShowWindow(hwnd, SW_SHOWNORMAL);
        let _ = UpdateWindow(hwnd);
        let _ = SetForegroundWindow(hwnd);

        let mut msg = MSG::default();
        while GetMessageW(&mut msg, None, 0, 0).0 > 0 {
            let _ = TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }

        state.approved.load(Ordering::SeqCst)
    }
}
