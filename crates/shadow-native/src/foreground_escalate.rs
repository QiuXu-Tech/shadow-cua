// Strictly isolated opt-in foreground escalation engine.
// NEVER invoked unless caller explicitly passes delivery_mode="foreground" AND allow_foreground=true.
// Includes:
//   1. RAII ForegroundRestoreGuard restoring both original foreground HWND and cursor position.
//   2. Skydive-style Human-Priority Preemption: cancels immediately if human presses Escape
//      or moves the physical mouse >20px away from the last injected point.

use crate::bg_input::{interpolate_line, map_key_name, map_modifier, to_screen};
use crate::protocol::{AppError, AppResult, BgInputParams, BgInputResult};
use crate::window_mgr::hwnd_from_i64;
use std::mem::size_of;
use std::time::{Duration, Instant};
use windows::Win32::Foundation::{HWND, POINT};
use windows::Win32::UI::Input::KeyboardAndMouse::{
    GetAsyncKeyState, SendInput, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, KEYBDINPUT,
    KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE, MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, MOUSEEVENTF_MOVE, MOUSEEVENTF_RIGHTDOWN,
    MOUSEEVENTF_RIGHTUP, MOUSEEVENTF_VIRTUALDESK, MOUSEEVENTF_WHEEL, MOUSEINPUT, VIRTUAL_KEY,
    VK_ESCAPE,
};
use windows::Win32::System::Threading::{AttachThreadInput, GetCurrentThreadId};
use windows::Win32::UI::WindowsAndMessaging::{
    AllowSetForegroundWindow, GetCursorPos, GetForegroundWindow, GetSystemMetrics,
    GetWindowThreadProcessId, SetCursorPos, SetForegroundWindow, ASFW_ANY, SM_CXVIRTUALSCREEN,
    SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN,
};

struct ForegroundRestoreGuard {
    orig_fg: HWND,
    orig_cursor: POINT,
    has_cursor: bool,
    mouse_button_held: bool,
}

impl ForegroundRestoreGuard {
    fn capture() -> Self {
        let orig_fg = unsafe { GetForegroundWindow() };
        let mut orig_cursor = POINT::default();
        let has_cursor = unsafe { GetCursorPos(&mut orig_cursor).is_ok() };
        Self {
            orig_fg,
            orig_cursor,
            has_cursor,
            mouse_button_held: false,
        }
    }
}

pub fn restore_foreground(orig_fg: HWND) -> bool {
    if orig_fg.0.is_null() {
        return false;
    }
    unsafe {
        let _ = AllowSetForegroundWindow(ASFW_ANY);
        let cur_tid = GetCurrentThreadId();
        let fg_now = GetForegroundWindow();
        let fg_tid = if !fg_now.0.is_null() {
            GetWindowThreadProcessId(fg_now, None)
        } else {
            0
        };
        let orig_tid = GetWindowThreadProcessId(orig_fg, None);
        let attach_fg = fg_tid != 0 && fg_tid != cur_tid;
        let attach_orig = orig_tid != 0 && orig_tid != cur_tid && orig_tid != fg_tid;
        if attach_fg {
            let _ = AttachThreadInput(cur_tid, fg_tid, true);
        }
        if attach_orig {
            let _ = AttachThreadInput(cur_tid, orig_tid, true);
        }
        let ok = SetForegroundWindow(orig_fg).as_bool();
        if attach_orig {
            let _ = AttachThreadInput(cur_tid, orig_tid, false);
        }
        if attach_fg {
            let _ = AttachThreadInput(cur_tid, fg_tid, false);
        }
        ok
    }
}

impl Drop for ForegroundRestoreGuard {
    fn drop(&mut self) {
        if self.mouse_button_held {
            let _ = send_mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0);
            self.mouse_button_held = false;
        }
        if self.has_cursor {
            unsafe {
                let _ = SetCursorPos(self.orig_cursor.x, self.orig_cursor.y);
            }
        }
        let _ = restore_foreground(self.orig_fg);
    }
}

fn to_normalized_virtual(sx: i32, sy: i32) -> (i32, i32) {
    let vx = unsafe { GetSystemMetrics(SM_XVIRTUALSCREEN) };
    let vy = unsafe { GetSystemMetrics(SM_YVIRTUALSCREEN) };
    let vw = unsafe { GetSystemMetrics(SM_CXVIRTUALSCREEN) }.max(1);
    let vh = unsafe { GetSystemMetrics(SM_CYVIRTUALSCREEN) }.max(1);
    let nx = (((sx - vx) as f64) * 65535.0 / (vw.saturating_sub(1).max(1) as f64))
        .round()
        .clamp(0.0, 65535.0) as i32;
    let ny = (((sy - vy) as f64) * 65535.0 / (vh.saturating_sub(1).max(1) as f64))
        .round()
        .clamp(0.0, 65535.0) as i32;
    (nx, ny)
}

fn send_mouse_event(
    flags: windows::Win32::UI::Input::KeyboardAndMouse::MOUSE_EVENT_FLAGS,
    dx: i32,
    dy: i32,
    mouse_data: u32,
) -> AppResult<u32> {
    let input = INPUT {
        r#type: INPUT_MOUSE,
        Anonymous: INPUT_0 {
            mi: MOUSEINPUT {
                dx,
                dy,
                mouseData: mouse_data,
                dwFlags: flags,
                time: 0,
                dwExtraInfo: 0,
            },
        },
    };
    let sent = unsafe { SendInput(&[input], size_of::<INPUT>() as i32) };
    if sent == 0 {
        return Err(AppError::new(
            "SEND_INPUT_FAILED",
            "SendInput(mouse) returned 0 (possibly blocked by UIPI)",
        ));
    }
    Ok(sent)
}

fn send_mouse_move_abs(sx: i32, sy: i32) -> AppResult<u32> {
    let (nx, ny) = to_normalized_virtual(sx, sy);
    send_mouse_event(
        MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
        nx,
        ny,
        0,
    )
}

fn send_key_vk(vk: u16, extended: bool, is_up: bool) -> AppResult<u32> {
    let mut flags = windows::Win32::UI::Input::KeyboardAndMouse::KEYBD_EVENT_FLAGS(0);
    if extended {
        flags |= KEYEVENTF_EXTENDEDKEY;
    }
    if is_up {
        flags |= KEYEVENTF_KEYUP;
    }
    let input = INPUT {
        r#type: INPUT_KEYBOARD,
        Anonymous: INPUT_0 {
            ki: KEYBDINPUT {
                wVk: VIRTUAL_KEY(vk),
                wScan: 0,
                dwFlags: flags,
                time: 0,
                dwExtraInfo: 0,
            },
        },
    };
    let sent = unsafe { SendInput(&[input], size_of::<INPUT>() as i32) };
    if sent == 0 {
        return Err(AppError::new(
            "SEND_INPUT_FAILED",
            "SendInput(keyboard) returned 0",
        ));
    }
    Ok(sent)
}

fn send_unicode_char(unit: u16) -> AppResult<u32> {
    let down = INPUT {
        r#type: INPUT_KEYBOARD,
        Anonymous: INPUT_0 {
            ki: KEYBDINPUT {
                wVk: VIRTUAL_KEY(0),
                wScan: unit,
                dwFlags: KEYEVENTF_UNICODE,
                time: 0,
                dwExtraInfo: 0,
            },
        },
    };
    let up = INPUT {
        r#type: INPUT_KEYBOARD,
        Anonymous: INPUT_0 {
            ki: KEYBDINPUT {
                wVk: VIRTUAL_KEY(0),
                wScan: unit,
                dwFlags: KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                time: 0,
                dwExtraInfo: 0,
            },
        },
    };
    let sent = unsafe { SendInput(&[down, up], size_of::<INPUT>() as i32) };
    Ok(sent)
}

fn human_preempted(last_injected: Option<(i32, i32)>) -> bool {
    let esc_down = unsafe { (GetAsyncKeyState(VK_ESCAPE.0 as i32) as u16) & 0x8000 != 0 };
    if esc_down {
        return true;
    }
    if let Some((lx, ly)) = last_injected {
        let mut pt = POINT::default();
        if unsafe { GetCursorPos(&mut pt).is_ok() } {
            let dx = (pt.x - lx).abs();
            let dy = (pt.y - ly).abs();
            if dx > 20 || dy > 20 {
                return true;
            }
        }
    }
    false
}

fn activate_briefly(root: HWND) {
    if unsafe { GetForegroundWindow() } == root {
        return;
    }
    let _ = unsafe { SetForegroundWindow(root) };
    let deadline = Instant::now() + Duration::from_millis(120);
    while Instant::now() < deadline {
        if unsafe { GetForegroundWindow() } == root {
            break;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
}

pub fn execute_foreground(params: &BgInputParams) -> AppResult<BgInputResult> {
    if !params.allow_foreground {
        return Err(AppError::new(
            "FOREGROUND_NOT_ALLOWED",
            "delivery_mode='foreground' requires explicit allow_foreground=true",
        ));
    }
    let root = hwnd_from_i64(params.hwnd)?;
    let mut guard = ForegroundRestoreGuard::capture();
    activate_briefly(root);

    let mut sent = 0u32;
    let mut preempted = false;
    let mut last_xy = [0i32, 0i32];

    let do_stroke_points =
        |pts: &[[i32; 2]], delay_ms: u64, guard: &mut ForegroundRestoreGuard| -> AppResult<(u32, bool, [i32; 2])> {
            let mut count = 0u32;
            let (sx0, sy0) = to_screen(root, pts[0][0], pts[0][1], &params.coord_space);
            count += send_mouse_move_abs(sx0, sy0)?;
            std::thread::sleep(Duration::from_millis(4));
            if human_preempted(None) {
                return Ok((count, true, [sx0, sy0]));
            }
            count += send_mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0)?;
            guard.mouse_button_held = true;
            let mut last = (sx0, sy0);
            for pt in &pts[1..] {
                if delay_ms > 0 {
                    std::thread::sleep(Duration::from_millis(delay_ms));
                }
                if human_preempted(Some(last)) {
                    let _ = send_mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0);
                    guard.mouse_button_held = false;
                    return Ok((count, true, [last.0, last.1]));
                }
                let (sxi, syi) = to_screen(root, pt[0], pt[1], &params.coord_space);
                count += send_mouse_move_abs(sxi, syi)?;
                last = (sxi, syi);
            }
            if delay_ms > 0 {
                std::thread::sleep(Duration::from_millis(delay_ms.min(8)));
            }
            count += send_mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0)?;
            guard.mouse_button_held = false;
            Ok((count, false, [last.0, last.1]))
        };

    match params.action.as_str() {
        "move" => {
            let (x, y) = (params.x.unwrap_or(0), params.y.unwrap_or(0));
            let (sx, sy) = to_screen(root, x, y, &params.coord_space);
            sent += send_mouse_move_abs(sx, sy)?;
            last_xy = [sx, sy];
        }
        "click" | "double_click" => {
            let (x, y) = (params.x.unwrap_or(0), params.y.unwrap_or(0));
            let (sx, sy) = to_screen(root, x, y, &params.coord_space);
            sent += send_mouse_move_abs(sx, sy)?;
            std::thread::sleep(Duration::from_millis(6));
            let clicks = if params.action == "double_click" { 2 } else { 1 };
            for _ in 0..clicks {
                sent += send_mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0)?;
                std::thread::sleep(Duration::from_millis(4));
                sent += send_mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0)?;
            }
            last_xy = [sx, sy];
        }
        "right_click" => {
            let (x, y) = (params.x.unwrap_or(0), params.y.unwrap_or(0));
            let (sx, sy) = to_screen(root, x, y, &params.coord_space);
            sent += send_mouse_move_abs(sx, sy)?;
            std::thread::sleep(Duration::from_millis(6));
            sent += send_mouse_event(MOUSEEVENTF_RIGHTDOWN, 0, 0, 0)?;
            std::thread::sleep(Duration::from_millis(4));
            sent += send_mouse_event(MOUSEEVENTF_RIGHTUP, 0, 0, 0)?;
            last_xy = [sx, sy];
        }
        "drag" => {
            let x0 = params.x.ok_or_else(|| AppError::new("INVALID_PARAMS", "x required"))?;
            let y0 = params.y.ok_or_else(|| AppError::new("INVALID_PARAMS", "y required"))?;
            let x1 = params.to_x.ok_or_else(|| AppError::new("INVALID_PARAMS", "to_x required"))?;
            let y1 = params.to_y.ok_or_else(|| AppError::new("INVALID_PARAMS", "to_y required"))?;
            let pts = interpolate_line(x0, y0, x1, y1, params.steps.unwrap_or(16));
            let delay_ms = params.step_delay_ms.unwrap_or(2);
            let (c, p, end) = do_stroke_points(&pts, delay_ms, &mut guard)?;
            sent += c;
            preempted = p;
            last_xy = end;
        }
        "stroke" => {
            let pts = params
                .points
                .as_deref()
                .ok_or_else(|| AppError::new("INVALID_PARAMS", "points required for stroke"))?;
            if pts.len() < 2 {
                return Err(AppError::new("INVALID_PARAMS", "stroke needs >= 2 points"));
            }
            let delay_ms = params.step_delay_ms.unwrap_or(1);
            let (c, p, end) = do_stroke_points(pts, delay_ms, &mut guard)?;
            sent += c;
            preempted = p;
            last_xy = end;
        }
        "scroll" => {
            let delta = params.delta.unwrap_or(-120);
            if let (Some(x), Some(y)) = (params.x, params.y) {
                let (sx, sy) = to_screen(root, x, y, &params.coord_space);
                sent += send_mouse_move_abs(sx, sy)?;
                last_xy = [sx, sy];
            }
            sent += send_mouse_event(MOUSEEVENTF_WHEEL, 0, 0, delta as i32 as u32)?;
        }
        "type_text" => {
            let text = params
                .text
                .as_deref()
                .ok_or_else(|| AppError::new("INVALID_PARAMS", "text required for type_text"))?;
            for unit in text.encode_utf16() {
                if human_preempted(None) {
                    preempted = true;
                    break;
                }
                sent += send_unicode_char(unit)?;
            }
        }
        "key" => {
            let key_name = params
                .key
                .as_deref()
                .ok_or_else(|| AppError::new("INVALID_PARAMS", "key required for key"))?;
            let (vk, ext, _) = map_key_name(key_name)
                .ok_or_else(|| AppError::new("UNKNOWN_KEY", format!("unknown key: {key_name}")))?;
            let mod_vks: Vec<u16> = params
                .modifiers
                .iter()
                .filter_map(|m| map_modifier(m))
                .collect();
            for &mvk in &mod_vks {
                sent += send_key_vk(mvk, false, false)?;
            }
            sent += send_key_vk(vk, ext, false)?;
            sent += send_key_vk(vk, ext, true)?;
            for &mvk in mod_vks.iter().rev() {
                sent += send_key_vk(mvk, false, true)?;
            }
        }
        other => {
            return Err(AppError::new(
                "INVALID_ACTION",
                format!("unsupported foreground action: {other}"),
            ));
        }
    }

    Ok(BgInputResult {
        target_hwnd: root.0 as isize as i64,
        client_xy: last_xy,
        messages_sent: sent,
        delivery_used: "foreground_send_input".to_string(),
        pattern_used: None,
        human_preempted: preempted,
    })
}
