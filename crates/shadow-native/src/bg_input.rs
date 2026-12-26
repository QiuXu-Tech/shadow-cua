// Pure zero-interference background Win32 input engine.
// ZERO calls to SendInput, SetCursorPos, mouse_event, keybd_event, SetForegroundWindow,
// BringWindowToTop, SetActiveWindow, SwitchToThisWindow, OpenClipboard, or SetClipboardData.

use crate::foreground_escalate;
use crate::protocol::{
    AppError, AppResult, BgInputParams, BgInputResult, DetectBgCapabilityParams,
    DetectBgCapabilityResult,
};
use crate::uia::UiaWorker;
use crate::window_mgr::{get_window_class, hwnd_from_i64, is_window_elevated};
use std::os::windows::ffi::OsStrExt;
use std::time::Duration;
use windows::core::BOOL;
use windows::Win32::Foundation::{HWND, LPARAM, POINT, RECT, WPARAM};
use windows::Win32::Graphics::Gdi::{ClientToScreen, ScreenToClient};
use windows::Win32::UI::Input::KeyboardAndMouse::{
    IsWindowEnabled, MapVirtualKeyW, VkKeyScanW, MAPVK_VK_TO_VSC, VIRTUAL_KEY, VK_BACK,
    VK_CONTROL, VK_DELETE, VK_DOWN, VK_END, VK_ESCAPE, VK_F1, VK_F10, VK_F11, VK_F12, VK_F2,
    VK_F3, VK_F4, VK_F5, VK_F6, VK_F7, VK_F8, VK_F9, VK_HOME, VK_LEFT, VK_MENU, VK_NEXT, VK_PRIOR,
    VK_RETURN, VK_RIGHT, VK_SHIFT, VK_SPACE, VK_TAB, VK_UP,
};
use windows::Win32::UI::WindowsAndMessaging::{
    EnumChildWindows, GetWindowRect, IsWindowVisible, PostMessageW, SendMessageTimeoutW,
    SMTO_ABORTIFHUNG, SMTO_NORMAL, WM_CHAR, WM_HSCROLL, WM_KEYDOWN, WM_KEYUP, WM_LBUTTONDBLCLK,
    WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MOUSEMOVE, WM_MOUSEWHEEL, WM_RBUTTONDOWN, WM_RBUTTONUP,
    WM_SETTEXT, WM_VSCROLL,
};

const MK_LBUTTON: usize = 0x0001;
const MK_RBUTTON: usize = 0x0002;
const SB_LINEUP: usize = 0;
const SB_LINEDOWN: usize = 1;

#[inline]
fn make_lparam(x: i32, y: i32) -> LPARAM {
    let lo = (x as i16) as u16 as u32;
    let hi = (y as i16) as u16 as u32;
    LPARAM(((hi << 16) | lo) as isize)
}

#[inline]
fn area(r: &RECT) -> i64 {
    ((r.right - r.left).max(0) as i64) * ((r.bottom - r.top).max(0) as i64)
}

struct HitTestCtx {
    sx: i32,
    sy: i32,
    best_hwnd: HWND,
    best_area: i64,
}

unsafe extern "system" fn hit_test_child_proc(hwnd: HWND, lparam: LPARAM) -> BOOL {
    let ctx = &mut *(lparam.0 as *mut HitTestCtx);
    if !IsWindowVisible(hwnd).as_bool() || !IsWindowEnabled(hwnd).as_bool() {
        return BOOL(1);
    }
    let mut r = RECT::default();
    if GetWindowRect(hwnd, &mut r).is_err() {
        return BOOL(1);
    }
    if ctx.sx >= r.left && ctx.sx < r.right && ctx.sy >= r.top && ctx.sy < r.bottom {
        let a = area(&r);
        if a > 0 && a <= ctx.best_area {
            ctx.best_area = a;
            ctx.best_hwnd = hwnd;
        }
    }
    BOOL(1)
}

pub fn find_deepest_child(root: HWND, sx: i32, sy: i32) -> HWND {
    let mut root_rect = RECT::default();
    let root_area = if unsafe { GetWindowRect(root, &mut root_rect).is_ok() } {
        area(&root_rect).max(1)
    } else {
        i64::MAX
    };
    let mut ctx = HitTestCtx {
        sx,
        sy,
        best_hwnd: root,
        best_area: root_area,
    };
    unsafe {
        let _ = EnumChildWindows(
            Some(root),
            Some(hit_test_child_proc),
            LPARAM(&mut ctx as *mut _ as isize),
        );
    }
    ctx.best_hwnd
}

struct ClassHitTestCtx<'a> {
    sx: i32,
    sy: i32,
    target_class: &'a str,
    best_hwnd: Option<HWND>,
    best_area: i64,
}

unsafe extern "system" fn hit_test_class_proc(hwnd: HWND, lparam: LPARAM) -> BOOL {
    let ctx = &mut *(lparam.0 as *mut ClassHitTestCtx<'_>);
    if !IsWindowVisible(hwnd).as_bool() || !IsWindowEnabled(hwnd).as_bool() {
        return BOOL(1);
    }
    let mut r = RECT::default();
    if GetWindowRect(hwnd, &mut r).is_err() {
        return BOOL(1);
    }
    if ctx.sx >= r.left && ctx.sx < r.right && ctx.sy >= r.top && ctx.sy < r.bottom {
        let cls = get_window_class(hwnd);
        if cls.eq_ignore_ascii_case(ctx.target_class) {
            let a = area(&r);
            if a > 0 && a <= ctx.best_area {
                ctx.best_area = a;
                ctx.best_hwnd = Some(hwnd);
            }
        }
    }
    BOOL(1)
}

fn find_child_by_class_at(root: HWND, sx: i32, sy: i32, class_name: &str) -> HWND {
    let mut ctx = ClassHitTestCtx {
        sx,
        sy,
        target_class: class_name,
        best_hwnd: None,
        best_area: i64::MAX,
    };
    unsafe {
        let _ = EnumChildWindows(
            Some(root),
            Some(hit_test_class_proc),
            LPARAM(&mut ctx as *mut _ as isize),
        );
    }
    ctx.best_hwnd.unwrap_or_else(|| find_deepest_child(root, sx, sy))
}

fn resolve_target_hwnd(root: HWND, sx: i32, sy: i32, target_class: Option<&str>) -> HWND {
    if let Some(cls) = target_class.map(str::trim).filter(|s| !s.is_empty()) {
        if get_window_class(root).eq_ignore_ascii_case(cls) {
            return root;
        }
        return find_child_by_class_at(root, sx, sy, cls);
    }
    find_deepest_child(root, sx, sy)
}

pub fn to_screen(root: HWND, x: i32, y: i32, coord_space: &str) -> (i32, i32) {
    match coord_space {
        "screen" => (x, y),
        "client" => {
            let mut pt = POINT { x, y };
            unsafe {
                let _ = ClientToScreen(root, &mut pt);
            }
            (pt.x, pt.y)
        }
        _ => {
            let mut r = RECT::default();
            unsafe {
                let _ = GetWindowRect(root, &mut r);
            }
            (r.left + x, r.top + y)
        }
    }
}

fn to_client(hwnd: HWND, sx: i32, sy: i32) -> (i32, i32) {
    let mut pt = POINT { x: sx, y: sy };
    unsafe {
        let _ = ScreenToClient(hwnd, &mut pt);
    }
    (pt.x, pt.y)
}

pub fn classify_bg_support(root_class: &str, child_class: &str, elevated: bool) -> (bool, &'static str, &'static str) {
    if elevated {
        return (false, "target_elevated_uipi", "run_elevated_or_foreground");
    }
    let child_low = child_class.to_ascii_lowercase();
    let root_low = root_class.to_ascii_lowercase();

    if child_low.contains("desktopchildsitebridge")
        || child_low.contains("inputsitewindowclass")
        || child_low.contains("corewindow")
        || root_low.contains("applicationframewindow")
        || root_low.contains("winuidesktopwin32windowclass")
    {
        return (false, "winui3_direct_composition_drops_post_message", "uia_or_foreground");
    }
    if child_low.contains("chrome_renderwidgethosthwnd")
        || child_low.contains("intermediate d3d window")
        || root_low.contains("chrome_widgetwin")
    {
        return (false, "chromium_electron_drops_post_message", "use_cdp");
    }
    if child_low.contains("mozillawindowclass") || root_low.contains("mozillawindowclass") {
        return (false, "gecko_drops_post_message", "uia_or_foreground");
    }
    if child_low == "tkchild" || root_low == "tktoplevel" {
        return (false, "tk_drops_background_button_messages", "uia_or_foreground");
    }
    (true, "classic_win32_supported", "post_message")
}

pub fn detect_bg_capability(params: DetectBgCapabilityParams) -> AppResult<DetectBgCapabilityResult> {
    let root = hwnd_from_i64(params.hwnd)?;
    let root_class = get_window_class(root);
    let elevated = is_window_elevated(root);
    let target = if let (Some(x), Some(y)) = (params.x, params.y) {
        let (sx, sy) = to_screen(root, x, y, &params.coord_space);
        find_deepest_child(root, sx, sy)
    } else {
        let mut r = RECT::default();
        let _ = unsafe { GetWindowRect(root, &mut r) };
        find_deepest_child(root, (r.left + r.right) / 2, (r.top + r.bottom) / 2)
    };
    let child_class = get_window_class(target);
    let (supported, reason, route) = classify_bg_support(&root_class, &child_class, elevated);

    Ok(DetectBgCapabilityResult {
        hwnd: params.hwnd,
        child_hwnd: target.0 as isize as i64,
        root_class,
        child_class,
        elevated,
        background_supported: supported,
        reason: reason.to_string(),
        recommended_route: route.to_string(),
    })
}

pub fn map_key_name(name: &str) -> Option<(u16, bool, Option<u16>)> {
    let lower = name.trim().to_ascii_lowercase();
    match lower.as_str() {
        "enter" | "return" => Some((VK_RETURN.0, false, Some('\r' as u16))),
        "tab" => Some((VK_TAB.0, false, Some('\t' as u16))),
        "escape" | "esc" => Some((VK_ESCAPE.0, false, None)),
        "backspace" | "bksp" => Some((VK_BACK.0, false, Some(0x08))),
        "delete" | "del" => Some((VK_DELETE.0, true, None)),
        "space" | " " => Some((VK_SPACE.0, false, Some(' ' as u16))),
        "up" | "arrowup" => Some((VK_UP.0, true, None)),
        "down" | "arrowdown" => Some((VK_DOWN.0, true, None)),
        "left" | "arrowleft" => Some((VK_LEFT.0, true, None)),
        "right" | "arrowright" => Some((VK_RIGHT.0, true, None)),
        "home" => Some((VK_HOME.0, true, None)),
        "end" => Some((VK_END.0, true, None)),
        "pageup" | "pgup" => Some((VK_PRIOR.0, true, None)),
        "pagedown" | "pgdn" => Some((VK_NEXT.0, true, None)),
        "ctrl" | "control" => Some((VK_CONTROL.0, false, None)),
        "shift" => Some((VK_SHIFT.0, false, None)),
        "alt" | "menu" => Some((VK_MENU.0, false, None)),
        "f1" => Some((VK_F1.0, false, None)),
        "f2" => Some((VK_F2.0, false, None)),
        "f3" => Some((VK_F3.0, false, None)),
        "f4" => Some((VK_F4.0, false, None)),
        "f5" => Some((VK_F5.0, false, None)),
        "f6" => Some((VK_F6.0, false, None)),
        "f7" => Some((VK_F7.0, false, None)),
        "f8" => Some((VK_F8.0, false, None)),
        "f9" => Some((VK_F9.0, false, None)),
        "f10" => Some((VK_F10.0, false, None)),
        "f11" => Some((VK_F11.0, false, None)),
        "f12" => Some((VK_F12.0, false, None)),
        _ => {
            let mut chars = name.chars();
            if let (Some(ch), None) = (chars.next(), chars.next()) {
                let code = ch as u16;
                let vk_scan = unsafe { VkKeyScanW(code) };
                if vk_scan != -1 {
                    let vk = (vk_scan & 0xff) as u16;
                    return Some((vk, false, Some(code)));
                }
                if ch.is_ascii_alphanumeric() {
                    return Some((ch.to_ascii_uppercase() as u16, false, Some(code)));
                }
            }
            None
        }
    }
}

pub fn map_modifier(name: &str) -> Option<u16> {
    match name.trim().to_ascii_lowercase().as_str() {
        "ctrl" | "control" => Some(VK_CONTROL.0),
        "shift" => Some(VK_SHIFT.0),
        "alt" | "menu" => Some(VK_MENU.0),
        _ => None,
    }
}

fn key_lparam(vk: u16, extended: bool, is_up: bool) -> LPARAM {
    let scan = unsafe { MapVirtualKeyW(vk as u32, MAPVK_VK_TO_VSC) };
    let mut lp: u32 = 1 | (scan << 16);
    if extended {
        lp |= 1 << 24;
    }
    if is_up {
        lp |= (1 << 30) | (1 << 31);
    }
    LPARAM(lp as isize)
}

fn post(hwnd: HWND, msg: u32, wparam: usize, lparam: LPARAM) -> AppResult<()> {
    unsafe {
        PostMessageW(Some(hwnd), msg, WPARAM(wparam), lparam)
            .map_err(|e| AppError::new("POST_MESSAGE_FAILED", format!("PostMessageW failed: {e}")))
    }
}

pub fn interpolate_line(x0: i32, y0: i32, x1: i32, y1: i32, steps: u32) -> Vec<[i32; 2]> {
    let n = steps.clamp(2, 500) as usize;
    let denom = (n - 1) as f64;
    (0..n)
        .map(|i| {
            let t = i as f64 / denom;
            let x = (x0 as f64 + (x1 - x0) as f64 * t).round() as i32;
            let y = (y0 as f64 + (y1 - y0) as f64 * t).round() as i32;
            [x, y]
        })
        .collect()
}

fn validate_drag_params(params: &BgInputParams) -> AppResult<(i32, i32, i32, i32)> {
    let x0 = params
        .x
        .ok_or_else(|| AppError::new("INVALID_PARAMS", "x is required for drag"))?;
    let y0 = params
        .y
        .ok_or_else(|| AppError::new("INVALID_PARAMS", "y is required for drag"))?;
    let x1 = params
        .to_x
        .ok_or_else(|| AppError::new("INVALID_PARAMS", "to_x is required for drag"))?;
    let y1 = params
        .to_y
        .ok_or_else(|| AppError::new("INVALID_PARAMS", "to_y is required for drag"))?;
    Ok((x0, y0, x1, y1))
}

fn validate_stroke_points<'a>(params: &'a BgInputParams) -> AppResult<&'a [[i32; 2]]> {
    let pts = params
        .points
        .as_deref()
        .ok_or_else(|| AppError::new("INVALID_PARAMS", "points is required for stroke"))?;
    if pts.len() < 2 {
        return Err(AppError::new(
            "INVALID_PARAMS",
            "stroke requires at least 2 points",
        ));
    }
    Ok(pts)
}

pub fn bg_input(params: BgInputParams, uia: Option<&UiaWorker>) -> AppResult<BgInputResult> {
    if params.delivery_mode.eq_ignore_ascii_case("foreground") {
        return foreground_escalate::execute_foreground(&params);
    }

    let root = hwnd_from_i64(params.hwnd)?;
    let (has_xy, sx, sy) = match (params.x, params.y) {
        (Some(x), Some(y)) => {
            let (sx, sy) = to_screen(root, x, y, &params.coord_space);
            (true, sx, sy)
        }
        _ => (false, 0, 0),
    };

    let (check_x, check_y) = if has_xy {
        (Some(sx), Some(sy))
    } else if params.action == "stroke" {
        if let Some(pts) = params.points.as_deref().filter(|p| !p.is_empty()) {
            let (psx, psy) = to_screen(root, pts[0][0], pts[0][1], &params.coord_space);
            (Some(psx), Some(psy))
        } else {
            (None, None)
        }
    } else {
        (None, None)
    };

    let target = if let (Some(px), Some(py)) = (check_x, check_y) {
        resolve_target_hwnd(root, px, py, params.target_class.as_deref())
    } else {
        root
    };

    // v2: Classify surface capability FIRST so classic Win32 PostMessageW stays sub-ms.
    let is_mouse_action = matches!(
        params.action.as_str(),
        "click" | "double_click" | "right_click" | "drag" | "stroke" | "mouse_down"
    );
    let bg_check = if is_mouse_action {
        let root_cls = get_window_class(root);
        let child_cls = get_window_class(target);
        let elev = is_window_elevated(root);
        let (supported, reason, route) = classify_bg_support(&root_cls, &child_cls, elev);
        Some((root_cls, child_cls, elev, supported, reason, route))
    } else {
        None
    };

    // Only pay for UIA ElementFromPoint hit-test on non-classic surfaces (WinUI3/UWP/Tk/Chromium)
    if let Some((_, _, elev, supported, _, _)) = &bg_check {
        if !*supported && !*elev && params.uia_hit_test && has_xy && params.action == "click" {
            if let Some(worker) = uia {
                if let Ok(ht) = worker.uia_hit_test(crate::protocol::UiaHitTestParams {
                    hwnd: params.hwnd,
                    x: params.x.unwrap_or(0),
                    y: params.y.unwrap_or(0),
                    coord_space: params.coord_space.clone(),
                    invoke_if_supported: true,
                }) {
                    if ht.invoked {
                        return Ok(BgInputResult {
                            target_hwnd: params.hwnd,
                            client_xy: [sx, sy],
                            messages_sent: 0,
                            delivery_used: "uia_hit_test".to_string(),
                            pattern_used: ht.pattern_used,
                            human_preempted: false,
                        });
                    }
                }
            }
        }
    }

    // Refuse known background-dropping surfaces instead of silently swallowing mouse actions
    if let Some((root_cls, child_cls, _, supported, reason, route)) = bg_check {
        if !supported && !params.force_post_message {
            return Err(AppError::new(
                "BACKGROUND_UNAVAILABLE",
                format!(
                    "background input unsupported on root={root_cls} child={child_cls} reason={reason} recommended_route={route}"
                ),
            ));
        }
    }

    let (cx, cy) = if has_xy {
        to_client(target, sx, sy)
    } else {
        (0, 0)
    };
    let lp_client = make_lparam(cx, cy);
    let mut sent = 0u32;

    match params.action.as_str() {
        "move" => {
            post(target, WM_MOUSEMOVE, 0, lp_client)?;
            sent += 1;
        }
        "mouse_down" => {
            post(target, WM_MOUSEMOVE, 0, lp_client)?;
            post(target, WM_LBUTTONDOWN, MK_LBUTTON, lp_client)?;
            sent += 2;
        }
        "mouse_up" => {
            post(target, WM_LBUTTONUP, 0, lp_client)?;
            sent += 1;
        }
        "click" => {
            post(target, WM_MOUSEMOVE, 0, lp_client)?;
            post(target, WM_LBUTTONDOWN, MK_LBUTTON, lp_client)?;
            post(target, WM_LBUTTONUP, 0, lp_client)?;
            sent += 3;
        }
        "drag" => {
            let (x0, y0, x1, y1) = validate_drag_params(&params)?;
            let steps = params.steps.unwrap_or(16).clamp(2, 500);
            let delay_ms = params.step_delay_ms.unwrap_or(1);
            let pts = interpolate_line(x0, y0, x1, y1, steps);
            let (sx0, sy0) = to_screen(root, pts[0][0], pts[0][1], &params.coord_space);
            let drag_target = resolve_target_hwnd(root, sx0, sy0, params.target_class.as_deref());
            let (cx0, cy0) = to_client(drag_target, sx0, sy0);
            let lp0 = make_lparam(cx0, cy0);
            post(drag_target, WM_MOUSEMOVE, 0, lp0)?;
            post(drag_target, WM_LBUTTONDOWN, MK_LBUTTON, lp0)?;
            sent += 2;
            let mut last_cxy = [cx0, cy0];
            for pt in &pts[1..] {
                if delay_ms > 0 {
                    std::thread::sleep(Duration::from_millis(delay_ms));
                }
                let (sxi, syi) = to_screen(root, pt[0], pt[1], &params.coord_space);
                let (cxi, cyi) = to_client(drag_target, sxi, syi);
                last_cxy = [cxi, cyi];
                post(drag_target, WM_MOUSEMOVE, MK_LBUTTON, make_lparam(cxi, cyi))?;
                sent += 1;
            }
            post(
                drag_target,
                WM_LBUTTONUP,
                0,
                make_lparam(last_cxy[0], last_cxy[1]),
            )?;
            sent += 1;
            return Ok(BgInputResult {
                target_hwnd: drag_target.0 as isize as i64,
                client_xy: last_cxy,
                messages_sent: sent,
                delivery_used: "post_message".to_string(),
                pattern_used: None,
                human_preempted: false,
            });
        }
        "stroke" => {
            let pts = validate_stroke_points(&params)?;
            let delay_ms = params.step_delay_ms.unwrap_or(1);
            let (sx0, sy0) = to_screen(root, pts[0][0], pts[0][1], &params.coord_space);
            let stroke_target = resolve_target_hwnd(root, sx0, sy0, params.target_class.as_deref());
            let (cx0, cy0) = to_client(stroke_target, sx0, sy0);
            let lp0 = make_lparam(cx0, cy0);
            post(stroke_target, WM_MOUSEMOVE, 0, lp0)?;
            post(stroke_target, WM_LBUTTONDOWN, MK_LBUTTON, lp0)?;
            sent += 2;
            let mut last_cxy = [cx0, cy0];
            for pt in &pts[1..] {
                if delay_ms > 0 {
                    std::thread::sleep(Duration::from_millis(delay_ms));
                }
                let (sxi, syi) = to_screen(root, pt[0], pt[1], &params.coord_space);
                let (cxi, cyi) = to_client(stroke_target, sxi, syi);
                last_cxy = [cxi, cyi];
                post(stroke_target, WM_MOUSEMOVE, MK_LBUTTON, make_lparam(cxi, cyi))?;
                sent += 1;
            }
            post(
                stroke_target,
                WM_LBUTTONUP,
                0,
                make_lparam(last_cxy[0], last_cxy[1]),
            )?;
            sent += 1;
            return Ok(BgInputResult {
                target_hwnd: stroke_target.0 as isize as i64,
                client_xy: last_cxy,
                messages_sent: sent,
                delivery_used: "post_message".to_string(),
                pattern_used: None,
                human_preempted: false,
            });
        }
        "double_click" => {
            post(target, WM_MOUSEMOVE, 0, lp_client)?;
            post(target, WM_LBUTTONDOWN, MK_LBUTTON, lp_client)?;
            post(target, WM_LBUTTONUP, 0, lp_client)?;
            post(target, WM_LBUTTONDBLCLK, MK_LBUTTON, lp_client)?;
            post(target, WM_LBUTTONUP, 0, lp_client)?;
            sent += 5;
        }
        "right_click" => {
            post(target, WM_MOUSEMOVE, 0, lp_client)?;
            post(target, WM_RBUTTONDOWN, MK_RBUTTON, lp_client)?;
            post(target, WM_RBUTTONUP, 0, lp_client)?;
            sent += 3;
        }
        "scroll" => {
            let delta = params.delta.unwrap_or(-120);
            let wparam = ((delta as i16) as u16 as usize) << 16;
            let lp_screen = if has_xy {
                make_lparam(sx, sy)
            } else {
                let mut r = RECT::default();
                unsafe {
                    let _ = GetWindowRect(target, &mut r);
                }
                make_lparam((r.left + r.right) / 2, (r.top + r.bottom) / 2)
            };
            post(target, WM_MOUSEWHEEL, wparam, lp_screen)?;
            sent += 1;
            // Also post WM_VSCROLL/WM_HSCROLL for classic Win32 scroll containers
            let sb_cmd = if delta > 0 { SB_LINEUP } else { SB_LINEDOWN };
            let msg = if params.target_class.as_deref().map(|s| s.eq_ignore_ascii_case("hscroll")).unwrap_or(false) {
                WM_HSCROLL
            } else {
                WM_VSCROLL
            };
            let _ = post(target, msg, sb_cmd, LPARAM(0));
            sent += 1;
        }
        "type_text" => {
            let text = params
                .text
                .as_deref()
                .ok_or_else(|| AppError::new("INVALID_PARAMS", "text is required for type_text"))?;
            for unit in text.encode_utf16() {
                let ch = if unit == '\n' as u16 {
                    '\r' as u16
                } else {
                    unit
                };
                post(target, WM_CHAR, ch as usize, LPARAM(1))?;
                sent += 1;
            }
        }
        "set_text" => {
            let text = params
                .text
                .as_deref()
                .ok_or_else(|| AppError::new("INVALID_PARAMS", "text is required for set_text"))?;
            let wide: Vec<u16> = std::ffi::OsStr::new(text)
                .encode_wide()
                .chain(std::iter::once(0))
                .collect();
            let mut result_val: usize = 0;
            let res = unsafe {
                SendMessageTimeoutW(
                    target,
                    WM_SETTEXT,
                    WPARAM(0),
                    LPARAM(wide.as_ptr() as isize),
                    SMTO_ABORTIFHUNG | SMTO_NORMAL,
                    1000,
                    Some(&mut result_val),
                )
            };
            if res.0 == 0 {
                return Err(AppError::new(
                    "SEND_MESSAGE_TIMEOUT",
                    "WM_SETTEXT timed out or failed",
                ));
            }
            sent += 1;
        }
        "key" => {
            let key_name = params
                .key
                .as_deref()
                .ok_or_else(|| AppError::new("INVALID_PARAMS", "key is required for key action"))?;
            let (vk, ext, ch_opt) = map_key_name(key_name)
                .ok_or_else(|| AppError::new("UNKNOWN_KEY", format!("unknown key: {key_name}")))?;

            let mut mod_vks = Vec::new();
            let mut has_ctrl_or_alt = false;
            for m in &params.modifiers {
                if let Some(mvk) = map_modifier(m) {
                    if mvk == VK_CONTROL.0 || mvk == VK_MENU.0 {
                        has_ctrl_or_alt = true;
                    }
                    mod_vks.push(mvk);
                }
            }

            for &mvk in &mod_vks {
                post(target, WM_KEYDOWN, mvk as usize, key_lparam(mvk, false, false))?;
                sent += 1;
            }
            post(target, WM_KEYDOWN, vk as usize, key_lparam(vk, ext, false))?;
            sent += 1;
            if !has_ctrl_or_alt {
                if let Some(ch) = ch_opt {
                    let final_ch = if mod_vks.contains(&VK_SHIFT.0) {
                        (ch as u8 as char).to_ascii_uppercase() as u16
                    } else {
                        ch
                    };
                    let _ = VIRTUAL_KEY(vk);
                    post(target, WM_CHAR, final_ch as usize, LPARAM(1))?;
                    sent += 1;
                }
            }
            post(target, WM_KEYUP, vk as usize, key_lparam(vk, ext, true))?;
            sent += 1;
            for &mvk in mod_vks.iter().rev() {
                post(target, WM_KEYUP, mvk as usize, key_lparam(mvk, false, true))?;
                sent += 1;
            }
        }
        other => {
            return Err(AppError::new(
                "INVALID_ACTION",
                format!("unsupported bg_input action: {other}"),
            ));
        }
    }

    Ok(BgInputResult {
        target_hwnd: target.0 as isize as i64,
        client_xy: [cx, cy],
        messages_sent: sent,
        delivery_used: "post_message".to_string(),
        pattern_used: None,
        human_preempted: false,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_make_lparam() {
        let lp = make_lparam(10, 20).0 as u32;
        assert_eq!(lp & 0xffff, 10);
        assert_eq!((lp >> 16) & 0xffff, 20);
        let lp_neg = make_lparam(-5, -10).0 as u32;
        assert_eq!((lp_neg & 0xffff) as u16 as i16, -5);
        assert_eq!(((lp_neg >> 16) & 0xffff) as u16 as i16, -10);
    }

    #[test]
    fn test_map_key_name() {
        assert_eq!(map_key_name("Enter").unwrap().0, VK_RETURN.0);
        assert_eq!(map_key_name("ctrl").unwrap().0, VK_CONTROL.0);
        assert_eq!(map_key_name("escape").unwrap().0, VK_ESCAPE.0);
        assert!(map_key_name("nonexistent_key_xyz").is_none());
    }

    #[test]
    fn test_classify_bg_support() {
        let (ok, reason, route) = classify_bg_support(
            "MSPaintApp",
            "Microsoft.UI.Content.DesktopChildSiteBridge",
            false,
        );
        assert!(!ok);
        assert!(reason.contains("winui3"));
        assert_eq!(route, "uia_or_foreground");

        let (ok_c, _, route_c) = classify_bg_support("Chrome_WidgetWin_1", "Chrome_RenderWidgetHostHWND", false);
        assert!(!ok_c);
        assert_eq!(route_c, "use_cdp");

        let (ok_tk, _, _) = classify_bg_support("TkTopLevel", "TkChild", false);
        assert!(!ok_tk);

        let (ok_elev, reason_elev, _) = classify_bg_support("Notepad", "Edit", true);
        assert!(!ok_elev);
        assert_eq!(reason_elev, "target_elevated_uipi");

        let (ok_w32, _, route_w32) = classify_bg_support("ShadowCUAWin32Paint", "ShadowCUAWin32Paint", false);
        assert!(ok_w32);
        assert_eq!(route_w32, "post_message");
    }

    #[test]
    fn test_drag_and_stroke_validation() {
        let base = BgInputParams {
            hwnd: 1,
            action: "drag".to_string(),
            x: Some(10),
            y: Some(20),
            to_x: None,
            to_y: Some(40),
            steps: None,
            step_delay_ms: None,
            points: None,
            target_class: None,
            text: None,
            key: None,
            modifiers: Vec::new(),
            delta: None,
            coord_space: "window".to_string(),
            delivery_mode: "background".to_string(),
            allow_foreground: false,
            uia_hit_test: true,
            force_post_message: false,
        };
        assert!(validate_drag_params(&base).is_err());

        let valid_drag = BgInputParams {
            to_x: Some(50),
            ..base
        };
        assert_eq!(validate_drag_params(&valid_drag).unwrap(), (10, 20, 50, 40));

        let line = interpolate_line(0, 0, 100, 50, 5);
        assert_eq!(line.len(), 5);
        assert_eq!(line[0], [0, 0]);
        assert_eq!(line[2], [50, 25]);
        assert_eq!(line[4], [100, 50]);

        let short_stroke = BgInputParams {
            action: "stroke".to_string(),
            points: Some(vec![[10, 20]]),
            ..valid_drag
        };
        assert!(validate_stroke_points(&short_stroke).is_err());

        let ok_stroke = BgInputParams {
            points: Some(vec![[10, 20], [30, 40]]),
            ..short_stroke
        };
        assert_eq!(validate_stroke_points(&ok_stroke).unwrap().len(), 2);
    }
}
