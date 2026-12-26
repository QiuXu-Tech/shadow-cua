// Pure zero-interference sub-3ms classic Win32 HWND tree introspector and action engine.
// ZERO calls to SendInput, SetCursorPos, mouse_event, keybd_event, SetForegroundWindow,
// BringWindowToTop, SetActiveWindow, SwitchToThisWindow, OpenClipboard, SetClipboardData,
// or UIA SetFocus().

use crate::bg_input::classify_bg_support;
use crate::protocol::{
    AppError, AppResult, UiaActParams, UiaActResult, UiaElementInfo, UiaTreeParams, UiaTreeResult,
};
use crate::window_mgr::{get_window_class, get_window_rect, hwnd_from_i64, is_window_elevated};
use std::ffi::OsStr;
use std::os::windows::ffi::OsStrExt;
use std::time::Instant;
use windows::core::BOOL;
use windows::Win32::Foundation::{HWND, LPARAM, RECT, WPARAM};
use windows::Win32::UI::Input::KeyboardAndMouse::IsWindowEnabled;
use windows::Win32::UI::WindowsAndMessaging::{
    EnumChildWindows, GetDlgCtrlID, GetParent, GetWindow, GetWindowLongW, GetWindowRect,
    IsWindowVisible, SendMessageTimeoutW, GWL_STYLE, GW_CHILD, GW_HWNDNEXT, SMTO_ABORTIFHUNG,
    SMTO_NORMAL, WM_COMMAND, WM_GETTEXT, WM_GETTEXTLENGTH, WM_SETTEXT,
};

const WS_VSCROLL: u32 = 0x0020_0000;
const WS_GROUP: u32 = 0x0002_0000;

const BM_GETCHECK: u32 = 0x00F0;
const BM_SETCHECK: u32 = 0x00F1;
const BST_UNCHECKED: usize = 0;
const BST_CHECKED: usize = 1;
const BST_INDETERMINATE: usize = 2;
const BN_CLICKED: usize = 0;

const EN_CHANGE: usize = 0x0300;
const EM_GETPASSWORDCHAR: u32 = 0x00D2;

const CB_GETCURSEL: u32 = 0x0147;
const CB_GETLBTEXT: u32 = 0x0148;
const CB_GETLBTEXTLEN: u32 = 0x0149;

const SEND_TIMEOUT_MS: u32 = 100;
const ACT_TIMEOUT_MS: u32 = 1000;
const MAX_TEXT_LEN: usize = 4096;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ButtonKind {
    Push,
    CheckBox,
    RadioButton,
    GroupBox,
}

fn classify_button_style(style: u32) -> ButtonKind {
    match style & 0xF {
        2 | 3 | 5 | 6 => ButtonKind::CheckBox,
        4 | 9 => ButtonKind::RadioButton,
        7 => ButtonKind::GroupBox,
        _ => ButtonKind::Push,
    }
}

fn is_modern_bridge_class(class_name: &str) -> bool {
    let low = class_name.to_ascii_lowercase();
    low.contains("desktopchildsitebridge")
        || low.contains("inputsitewindowclass")
        || low.contains("corewindow")
        || low.contains("chrome_renderwidgethosthwnd")
        || low.contains("intermediate d3d window")
        || low.contains("mozillawindowclass")
        || low == "tkchild"
}

fn is_classic_win32_control_class(class_name: &str) -> bool {
    let low = class_name.to_ascii_lowercase();
    matches!(
        low.as_str(),
        "button"
            | "edit"
            | "combobox"
            | "listbox"
            | "static"
            | "systabcontrol32"
            | "syslistview32"
            | "systreeview32"
            | "msctls_trackbar32"
    ) || low.starts_with("richedit")
}

#[derive(Debug, Clone)]
struct StaticCandidate {
    text: String,
    rect: [i32; 4],
}

fn match_static_label(target_rect: [i32; 4], statics: &[StaticCandidate]) -> String {
    let target_cy = (target_rect[1] + target_rect[3]) / 2;
    let target_left = target_rect[0];
    let mut best: Option<(i32, i32, &str)> = None;

    for st in statics {
        let trimmed = st.text.trim();
        if trimmed.is_empty() {
            continue;
        }
        let st_cy = (st.rect[1] + st.rect[3]) / 2;
        let cy_diff = (st_cy - target_cy).abs();
        let top_diff = (st.rect[1] - target_rect[1]).abs();
        if cy_diff > 16 && top_diff > 16 {
            continue;
        }
        let st_right = st.rect[2];
        if st_right > target_left + 12 {
            continue;
        }
        let h_gap = (target_left - st_right).abs();
        let score = (h_gap, cy_diff.min(top_diff));
        if best.map(|(bg, bc, _)| score < (bg, bc)).unwrap_or(true) {
            best = Some((h_gap, cy_diff, trimmed));
        }
    }

    best.map(|(_, _, s)| s.to_string()).unwrap_or_default()
}

fn filter_by_query(elements: Vec<UiaElementInfo>, query: &str) -> Vec<UiaElementInfo> {
    let terms: Vec<String> = query
        .split('|')
        .map(|s| s.trim().to_ascii_lowercase())
        .filter(|s| !s.is_empty())
        .collect();
    if terms.is_empty() {
        return elements;
    }

    elements
        .into_iter()
        .filter(|el| {
            let hay = format!(
                "{} {} {} {}",
                el.name,
                el.control_type,
                el.automation_id,
                el.value.as_deref().unwrap_or("")
            )
            .to_ascii_lowercase();
            terms.iter().any(|t| hay.contains(t))
        })
        .collect()
}

pub fn parse_w32_ref_id(ref_id: &str) -> AppResult<(i64, i64)> {
    let mut parts = ref_id.split(':');
    let prefix = parts.next().unwrap_or("");
    let root_hex = parts.next().unwrap_or("");
    let child_hex = parts.next().unwrap_or("");
    if prefix != "w32" || parts.next().is_some() || root_hex.is_empty() || child_hex.is_empty() {
        return Err(AppError::new(
            "INVALID_REF_ID",
            format!("invalid win32 ref_id format: '{ref_id}'"),
        ));
    }
    let root = u64::from_str_radix(root_hex, 16)
        .map(|v| v as i64)
        .map_err(|_| AppError::new("INVALID_REF_ID", format!("bad root hwnd hex in '{ref_id}'")))?;
    let child = u64::from_str_radix(child_hex, 16)
        .map(|v| v as i64)
        .map_err(|_| AppError::new("INVALID_REF_ID", format!("bad child hwnd hex in '{ref_id}'")))?;
    Ok((root, child))
}

fn find_radio_group_members(siblings: &[(i64, bool, bool)], target: i64) -> Vec<i64> {
    let Some(pos) = siblings.iter().position(|&(h, _, _)| h == target) else {
        return vec![target];
    };
    let mut start = pos;
    while start > 0 {
        if siblings[start].2 {
            break;
        }
        start -= 1;
    }
    let mut end = pos + 1;
    while end < siblings.len() {
        if siblings[end].2 {
            break;
        }
        end += 1;
    }
    let mut group = Vec::new();
    for &(h, is_radio, _) in &siblings[start..end] {
        if is_radio {
            group.push(h);
        }
    }
    if group.is_empty() {
        vec![target]
    } else {
        group
    }
}

#[derive(Default)]
struct RawChild {
    hwnd: HWND,
    class_name: String,
    visible: bool,
    enabled: bool,
    rect: [i32; 4],
    style: u32,
    ctrl_id: i32,
}

unsafe extern "system" fn collect_children_proc(hwnd: HWND, lparam: LPARAM) -> BOOL {
    let out = &mut *(lparam.0 as *mut Vec<HWND>);
    if out.len() >= 1024 {
        return BOOL(0);
    }
    out.push(hwnd);
    BOOL(1)
}

fn send_msg_timeout(
    hwnd: HWND,
    msg: u32,
    wparam: usize,
    lparam: isize,
    timeout_ms: u32,
) -> Option<usize> {
    let mut result_val: usize = 0;
    let res = unsafe {
        SendMessageTimeoutW(
            hwnd,
            msg,
            WPARAM(wparam),
            LPARAM(lparam),
            SMTO_ABORTIFHUNG | SMTO_NORMAL,
            timeout_ms,
            Some(&mut result_val),
        )
    };
    if res.0 == 0 {
        None
    } else {
        Some(result_val)
    }
}

fn read_window_text_fast(hwnd: HWND) -> String {
    let len = send_msg_timeout(hwnd, WM_GETTEXTLENGTH, 0, 0, SEND_TIMEOUT_MS).unwrap_or(0);
    if len == 0 {
        return String::new();
    }
    let cap = len.min(MAX_TEXT_LEN) + 1;
    let mut buf = vec![0u16; cap];
    let copied = send_msg_timeout(hwnd, WM_GETTEXT, cap, buf.as_mut_ptr() as isize, SEND_TIMEOUT_MS)
        .unwrap_or(0)
        .min(cap.saturating_sub(1));
    String::from_utf16_lossy(&buf[..copied])
}

fn read_combo_selected_text(hwnd: HWND) -> Option<String> {
    let sel_raw = send_msg_timeout(hwnd, CB_GETCURSEL, 0, 0, SEND_TIMEOUT_MS)? as isize;
    if sel_raw < 0 {
        return None;
    }
    let sel = sel_raw as usize;
    let len_raw = send_msg_timeout(hwnd, CB_GETLBTEXTLEN, sel, 0, SEND_TIMEOUT_MS)? as isize;
    if len_raw < 0 {
        return Some(String::new());
    }
    let cap = (len_raw as usize).min(MAX_TEXT_LEN) + 1;
    let mut buf = vec![0u16; cap];
    let copied = send_msg_timeout(
        hwnd,
        CB_GETLBTEXT,
        sel,
        buf.as_mut_ptr() as isize,
        SEND_TIMEOUT_MS,
    )? as isize;
    if copied < 0 {
        return None;
    }
    let n = (copied as usize).min(cap.saturating_sub(1));
    Some(String::from_utf16_lossy(&buf[..n]))
}

fn read_check_state_str(hwnd: HWND) -> &'static str {
    match send_msg_timeout(hwnd, BM_GETCHECK, 0, 0, SEND_TIMEOUT_MS).unwrap_or(BST_UNCHECKED) {
        BST_CHECKED => "on",
        BST_INDETERMINATE => "indeterminate",
        _ => "off",
    }
}

pub fn try_collect_fast_tree(params: &UiaTreeParams) -> Option<AppResult<UiaTreeResult>> {
    if !params.prefer_fast_win32 {
        return None;
    }
    let t0 = Instant::now();
    let root = match hwnd_from_i64(params.hwnd) {
        Ok(h) => h,
        Err(e) => return Some(Err(e)),
    };

    let root_class = get_window_class(root);
    let elevated = is_window_elevated(root);
    let (supported, _, _) = classify_bg_support(&root_class, &root_class, elevated);
    if !supported {
        return None;
    }

    let mut child_hwnds: Vec<HWND> = Vec::with_capacity(64);
    unsafe {
        let _ = EnumChildWindows(
            Some(root),
            Some(collect_children_proc),
            LPARAM(&mut child_hwnds as *mut _ as isize),
        );
    }

    let mut classic_visible_count = 0usize;
    let mut raw_children: Vec<RawChild> = Vec::with_capacity(child_hwnds.len());

    // Inspect ALL children (including hidden ones) to reject any modern hybrid host.
    for ch in child_hwnds {
        let class_name = get_window_class(ch);
        if is_modern_bridge_class(&class_name) {
            return None;
        }
        let visible = unsafe { IsWindowVisible(ch).as_bool() };
        if !visible {
            continue;
        }
        if is_classic_win32_control_class(&class_name) {
            classic_visible_count += 1;
        }
        let enabled = unsafe { IsWindowEnabled(ch).as_bool() };
        let mut r = RECT::default();
        let _ = unsafe { GetWindowRect(ch, &mut r) };
        let style = unsafe { GetWindowLongW(ch, GWL_STYLE) } as u32;
        let ctrl_id = unsafe { GetDlgCtrlID(ch) };
        raw_children.push(RawChild {
            hwnd: ch,
            class_name,
            visible,
            enabled,
            rect: [r.left, r.top, r.right, r.bottom],
            style,
            ctrl_id,
        });
    }

    if classic_visible_count < 2 {
        return None;
    }

    let win_rect = get_window_rect(root);

    // Pre-pass: gather visible Static labels for Edit/ComboBox/ListBox name resolution.
    let mut statics: Vec<StaticCandidate> = Vec::new();
    let mut static_texts: Vec<Option<String>> = vec![None; raw_children.len()];
    for (idx, ch) in raw_children.iter().enumerate() {
        if ch.class_name.eq_ignore_ascii_case("static") {
            let text = read_window_text_fast(ch.hwnd);
            if !text.trim().is_empty() {
                statics.push(StaticCandidate {
                    text: text.clone(),
                    rect: ch.rect,
                });
            }
            static_texts[idx] = Some(text);
        }
    }

    let max_elements = params.max_elements.max(1);
    let mut elements = Vec::new();
    let mut observations = Vec::new();
    let mut truncated = false;
    let mut truncation_reason: Option<String> = None;
    let mut nodes_visited = 0usize;

    for (idx_raw, ch) in raw_children.iter().enumerate() {
        if !ch.visible {
            continue;
        }
        let cls_low = ch.class_name.to_ascii_lowercase();
        let child_i64 = ch.hwnd.0 as isize as i64;
        let ref_id = format!("w32:{:x}:{:x}", params.hwnd, child_i64);
        let window_rel_rect = [
            ch.rect[0] - win_rect[0],
            ch.rect[1] - win_rect[1],
            (ch.rect[2] - ch.rect[0]).max(0),
            (ch.rect[3] - ch.rect[1]).max(0),
        ];

        let control_type: &'static str;
        let mut patterns: Vec<String> = Vec::new();
        let mut name = String::new();
        let mut value: Option<String> = None;
        let mut toggle_state: Option<String> = None;
        let mut is_password = false;
        let mut is_static_obs = false;

        if cls_low == "button" {
            name = read_window_text_fast(ch.hwnd);
            match classify_button_style(ch.style) {
                ButtonKind::CheckBox => {
                    control_type = "CheckBox";
                    patterns.push("invoke".to_string());
                    patterns.push("toggle".to_string());
                    toggle_state = Some(read_check_state_str(ch.hwnd).to_string());
                }
                ButtonKind::RadioButton => {
                    control_type = "RadioButton";
                    patterns.push("invoke".to_string());
                    patterns.push("select".to_string());
                    toggle_state = Some(read_check_state_str(ch.hwnd).to_string());
                }
                ButtonKind::GroupBox => {
                    control_type = "Group";
                }
                ButtonKind::Push => {
                    control_type = "Button";
                    patterns.push("invoke".to_string());
                }
            }
        } else if cls_low == "edit" || cls_low.starts_with("richedit") {
            // Skip inner Edit hosted inside a dropdown ComboBox.
            if let Ok(parent) = unsafe { GetParent(ch.hwnd) } {
                if !parent.0.is_null() && get_window_class(parent).eq_ignore_ascii_case("combobox") {
                    continue;
                }
            }
            control_type = "Edit";
            patterns.push("value".to_string());
            if (ch.style & WS_VSCROLL) != 0 {
                patterns.push("scroll".to_string());
            }
            let pwd = send_msg_timeout(ch.hwnd, EM_GETPASSWORDCHAR, 0, 0, SEND_TIMEOUT_MS).unwrap_or(0);
            is_password = pwd != 0;
            value = Some(read_window_text_fast(ch.hwnd));
            name = match_static_label(ch.rect, &statics);
        } else if cls_low == "combobox" {
            control_type = "ComboBox";
            patterns.push("value".to_string());
            patterns.push("expand_collapse".to_string());
            value = read_combo_selected_text(ch.hwnd);
            name = match_static_label(ch.rect, &statics);
        } else if cls_low == "listbox" {
            control_type = "ListBox";
            patterns.push("select".to_string());
            patterns.push("scroll".to_string());
            name = match_static_label(ch.rect, &statics);
        } else if cls_low == "systabcontrol32" {
            control_type = "Tab";
            patterns.push("select".to_string());
        } else if cls_low == "syslistview32" {
            control_type = "List";
            patterns.push("select".to_string());
            patterns.push("scroll".to_string());
        } else if cls_low == "systreeview32" {
            control_type = "Tree";
            patterns.push("select".to_string());
            patterns.push("scroll".to_string());
        } else if cls_low == "msctls_trackbar32" {
            control_type = "Slider";
            patterns.push("range".to_string());
        } else if cls_low == "static" {
            control_type = "Text";
            name = static_texts[idx_raw].clone().unwrap_or_default();
            is_static_obs = true;
        } else {
            continue;
        }

        nodes_visited += 1;
        let interactive = !patterns.is_empty();
        let make_info = |index: usize| UiaElementInfo {
            ref_id: ref_id.clone(),
            runtime_id: vec![42, child_i64 as i32],
            name: name.clone(),
            automation_id: ch.ctrl_id.to_string(),
            control_type: control_type.to_string(),
            class_name: ch.class_name.clone(),
            rect: ch.rect,
            window_rel_rect,
            enabled: ch.enabled,
            offscreen: false,
            value: value.clone(),
            toggle_state: toggle_state.clone(),
            patterns: patterns.clone(),
            depth: 1,
            index,
            parent_index: None,
            is_password,
        };

        if params.interactive_only && !interactive {
            if is_static_obs && params.include_observations && !name.trim().is_empty() && observations.len() < 120 {
                observations.push(make_info(0));
            }
            continue;
        }

        if is_static_obs && params.include_observations && !name.trim().is_empty() && observations.len() < 120 {
            observations.push(make_info(0));
        }

        if elements.len() >= max_elements {
            truncated = true;
            truncation_reason = Some("max_elements".to_string());
            break;
        }
        let next_idx = elements.len() + 1;
        elements.push(make_info(next_idx));
    }

    let total_element_count = elements.len();
    let final_elements = match params.query.as_deref() {
        Some(q) if !q.trim().is_empty() => filter_by_query(elements, q),
        _ => elements,
    };
    let returned_element_count = final_elements.len();
    let tree_ms = t0.elapsed().as_secs_f64() * 1000.0;

    Some(Ok(UiaTreeResult {
        hwnd: params.hwnd,
        elements: final_elements,
        observations,
        truncated,
        truncation_reason,
        elements_complete: !truncated,
        total_element_count,
        returned_element_count,
        nodes_visited,
        tree_ms,
        tree_source: "win32_fast".to_string(),
    }))
}

fn notify_parent_command(parent: HWND, notify_code: usize, ctrl_id: i32, child: HWND) -> AppResult<()> {
    let wparam = ((notify_code & 0xFFFF) << 16) | ((ctrl_id as usize) & 0xFFFF);
    send_msg_timeout(parent, WM_COMMAND, wparam, child.0 as isize, ACT_TIMEOUT_MS).ok_or_else(
        || AppError::new("SEND_MESSAGE_TIMEOUT", "WM_COMMAND notification timed out or failed"),
    )?;
    Ok(())
}

fn toggle_checkbox(parent: HWND, child: HWND, ctrl_id: i32) -> AppResult<UiaActResult> {
    let cur = send_msg_timeout(child, BM_GETCHECK, 0, 0, ACT_TIMEOUT_MS).unwrap_or(BST_UNCHECKED);
    let new_state = if cur == BST_CHECKED {
        BST_UNCHECKED
    } else {
        BST_CHECKED
    };
    send_msg_timeout(child, BM_SETCHECK, new_state, 0, ACT_TIMEOUT_MS)
        .ok_or_else(|| AppError::new("SEND_MESSAGE_TIMEOUT", "BM_SETCHECK timed out or failed"))?;
    notify_parent_command(parent, BN_CLICKED, ctrl_id, child)?;
    let state_str = if new_state == BST_CHECKED { "on" } else { "off" };
    Ok(UiaActResult {
        acted: true,
        pattern_used: "Win32Toggle".to_string(),
        new_value: None,
        new_toggle_state: Some(state_str.to_string()),
    })
}

fn select_radio(parent: HWND, child: HWND, ctrl_id: i32) -> AppResult<UiaActResult> {
    let target_i64 = child.0 as isize as i64;
    let mut siblings: Vec<(i64, bool, bool)> = Vec::new();
    let mut cur = unsafe { GetWindow(parent, GW_CHILD) }.unwrap_or_default();
    let mut guard = 0usize;
    while !cur.0.is_null() && guard < 1024 {
        guard += 1;
        let cls = get_window_class(cur);
        let style = unsafe { GetWindowLongW(cur, GWL_STYLE) } as u32;
        let is_radio = cls.eq_ignore_ascii_case("button")
            && classify_button_style(style) == ButtonKind::RadioButton;
        let has_group = (style & WS_GROUP) != 0;
        siblings.push((cur.0 as isize as i64, is_radio, has_group));
        cur = unsafe { GetWindow(cur, GW_HWNDNEXT) }.unwrap_or_default();
    }

    for member in find_radio_group_members(&siblings, target_i64) {
        if member == target_i64 {
            continue;
        }
        let other = HWND(member as isize as *mut core::ffi::c_void);
        let _ = send_msg_timeout(other, BM_SETCHECK, BST_UNCHECKED, 0, ACT_TIMEOUT_MS);
    }

    send_msg_timeout(child, BM_SETCHECK, BST_CHECKED, 0, ACT_TIMEOUT_MS)
        .ok_or_else(|| AppError::new("SEND_MESSAGE_TIMEOUT", "BM_SETCHECK timed out or failed"))?;
    notify_parent_command(parent, BN_CLICKED, ctrl_id, child)?;

    Ok(UiaActResult {
        acted: true,
        pattern_used: "Win32RadioSelect".to_string(),
        new_value: None,
        new_toggle_state: Some("on".to_string()),
    })
}

pub fn perform_action(params: &UiaActParams) -> AppResult<UiaActResult> {
    let (root_i64, child_i64) = parse_w32_ref_id(&params.ref_id)?;
    let child = hwnd_from_i64(child_i64)?;
    let parent = match unsafe { GetParent(child) } {
        Ok(p) if !p.0.is_null() => p,
        _ => hwnd_from_i64(root_i64)?,
    };
    let ctrl_id = unsafe { GetDlgCtrlID(child) };
    let cls = get_window_class(child);
    let style = unsafe { GetWindowLongW(child, GWL_STYLE) } as u32;
    let is_button = cls.eq_ignore_ascii_case("button");
    let btn_kind = if is_button {
        Some(classify_button_style(style))
    } else {
        None
    };

    match params.action.as_str() {
        "invoke" => match btn_kind {
            Some(ButtonKind::CheckBox) => toggle_checkbox(parent, child, ctrl_id),
            Some(ButtonKind::RadioButton) => select_radio(parent, child, ctrl_id),
            _ => {
                notify_parent_command(parent, BN_CLICKED, ctrl_id, child)?;
                Ok(UiaActResult {
                    acted: true,
                    pattern_used: "Win32CommandInvoke".to_string(),
                    new_value: None,
                    new_toggle_state: None,
                })
            }
        },
        "toggle" => {
            if btn_kind != Some(ButtonKind::CheckBox) {
                return Err(AppError::new(
                    "PATTERN_UNSUPPORTED",
                    format!("toggle is only supported on Win32 CheckBox, got class='{cls}'"),
                ));
            }
            toggle_checkbox(parent, child, ctrl_id)
        }
        "select" => {
            if btn_kind != Some(ButtonKind::RadioButton) {
                return Err(AppError::new(
                    "PATTERN_UNSUPPORTED",
                    format!("select is only supported on Win32 RadioButton, got class='{cls}'"),
                ));
            }
            select_radio(parent, child, ctrl_id)
        }
        "set_value" => {
            let val = params
                .value
                .as_deref()
                .ok_or_else(|| AppError::new("INVALID_PARAMS", "value is required for set_value"))?;
            let wide: Vec<u16> = OsStr::new(val)
                .encode_wide()
                .chain(std::iter::once(0))
                .collect();
            send_msg_timeout(
                child,
                WM_SETTEXT,
                0,
                wide.as_ptr() as isize,
                ACT_TIMEOUT_MS,
            )
            .ok_or_else(|| AppError::new("SEND_MESSAGE_TIMEOUT", "WM_SETTEXT timed out or failed"))?;
            notify_parent_command(parent, EN_CHANGE, ctrl_id, child)?;
            let actual = read_window_text_fast(child);
            Ok(UiaActResult {
                acted: true,
                pattern_used: "Win32SetText".to_string(),
                new_value: Some(actual),
                new_toggle_state: None,
            })
        }
        other => Err(AppError::new(
            "PATTERN_UNSUPPORTED",
            format!("unsupported win32_fast action: {other}"),
        )),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_parse_w32_ref_id() {
        assert_eq!(parse_w32_ref_id("w32:1a2b:3c4d").unwrap(), (0x1a2b, 0x3c4d));
        let neg_root = -42i64;
        let encoded = format!("w32:{neg_root:x}:ff");
        assert_eq!(parse_w32_ref_id(&encoded).unwrap(), (-42, 0xff));
        assert!(parse_w32_ref_id("uia:1:2").is_err());
        assert!(parse_w32_ref_id("w32:1").is_err());
        assert!(parse_w32_ref_id("w32:zz:1").is_err());
        assert!(parse_w32_ref_id("w32:1:2:3").is_err());
    }

    #[test]
    fn test_classify_button_style() {
        assert_eq!(classify_button_style(0x5001_0000), ButtonKind::Push);
        assert_eq!(classify_button_style(0x5001_0002), ButtonKind::CheckBox);
        assert_eq!(classify_button_style(0x5001_0003), ButtonKind::CheckBox);
        assert_eq!(classify_button_style(0x5001_0005), ButtonKind::CheckBox);
        assert_eq!(classify_button_style(0x5001_0006), ButtonKind::CheckBox);
        assert_eq!(classify_button_style(0x5001_0004), ButtonKind::RadioButton);
        assert_eq!(classify_button_style(0x5003_0009), ButtonKind::RadioButton);
        assert_eq!(classify_button_style(0x5000_0007), ButtonKind::GroupBox);
    }

    #[test]
    fn test_match_static_label() {
        let statics = vec![
            StaticCandidate {
                text: "Username:".to_string(),
                rect: [24, 62, 124, 84],
            },
            StaticCandidate {
                text: "Email:".to_string(),
                rect: [24, 98, 124, 120],
            },
            StaticCandidate {
                text: "Notes:".to_string(),
                rect: [24, 172, 124, 194],
            },
            StaticCandidate {
                text: "Far Label:".to_string(),
                rect: [0, 62, 16, 84],
            },
            StaticCandidate {
                text: "Right Side:".to_string(),
                rect: [400, 62, 500, 84],
            },
        ];
        assert_eq!(match_static_label([130, 58, 350, 84], &statics), "Username:");
        assert_eq!(match_static_label([130, 94, 350, 120], &statics), "Email:");
        assert_eq!(match_static_label([130, 170, 350, 258], &statics), "Notes:");
        assert_eq!(match_static_label([130, 200, 350, 226], &statics), "");
    }

    #[test]
    fn test_find_radio_group_members() {
        let siblings = vec![
            (1, false, false), // groupbox
            (2, true, true),   // group A start
            (3, true, false),  // group A
            (4, true, false),  // group A
            (5, false, false), // button
            (6, true, true),   // group B start
            (7, true, false),  // group B
            (8, true, false),  // group B
        ];
        assert_eq!(find_radio_group_members(&siblings, 3), vec![2, 3, 4]);
        assert_eq!(find_radio_group_members(&siblings, 6), vec![6, 7, 8]);
        assert_eq!(find_radio_group_members(&siblings, 99), vec![99]);
    }

    #[test]
    fn test_filter_by_query() {
        let mk = |idx: usize, name: &str, ct: &str, val: Option<&str>| UiaElementInfo {
            ref_id: format!("w32:1:{idx}"),
            runtime_id: vec![42, idx as i32],
            name: name.to_string(),
            automation_id: idx.to_string(),
            control_type: ct.to_string(),
            class_name: "Button".to_string(),
            rect: [0, 0, 10, 10],
            window_rel_rect: [0, 0, 10, 10],
            enabled: true,
            offscreen: false,
            value: val.map(str::to_string),
            toggle_state: None,
            patterns: vec!["invoke".to_string()],
            depth: 1,
            index: idx,
            parent_index: None,
            is_password: false,
        };
        let list = vec![
            mk(1, "Submit Form", "Button", None),
            mk(2, "Username:", "Edit", Some("alice")),
            mk(3, "Decrement", "Button", None),
        ];
        let matched = filter_by_query(list, "submit|alice");
        assert_eq!(matched.len(), 2);
        assert_eq!(matched[0].name, "Submit Form");
        assert_eq!(matched[1].name, "Username:");
    }
}
