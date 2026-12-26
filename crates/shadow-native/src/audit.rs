use crate::protocol::{AuditRecord, AuditStateResult};
use windows::Win32::Foundation::{HWND, POINT};
use windows::Win32::System::DataExchange::GetClipboardSequenceNumber;
use windows::Win32::UI::WindowsAndMessaging::{
    GetCursorPos, GetForegroundWindow, GetWindowThreadProcessId,
};

#[derive(Debug, Clone, Copy)]
pub struct AuditSnapshot {
    pub cursor: [i32; 2],
    pub foreground_hwnd: i64,
    pub foreground_pid: u32,
    pub clipboard_seq: u32,
}

pub fn hwnd_pid(hwnd_val: i64) -> u32 {
    if hwnd_val == 0 {
        return 0;
    }
    let hwnd = HWND(hwnd_val as isize as *mut core::ffi::c_void);
    let mut pid = 0u32;
    unsafe {
        GetWindowThreadProcessId(hwnd, Some(&mut pid));
    }
    pid
}

pub fn snapshot() -> AuditSnapshot {
    let mut pt = POINT::default();
    let cursor = unsafe {
        if GetCursorPos(&mut pt).is_ok() {
            [pt.x, pt.y]
        } else {
            [0, 0]
        }
    };
    let fg_hwnd = unsafe { GetForegroundWindow() };
    let fg = fg_hwnd.0 as isize as i64;
    let mut fg_pid = 0u32;
    if fg != 0 {
        unsafe {
            GetWindowThreadProcessId(fg_hwnd, Some(&mut fg_pid));
        }
    }
    let clipboard_seq = unsafe { GetClipboardSequenceNumber() };
    AuditSnapshot {
        cursor,
        foreground_hwnd: fg,
        foreground_pid: fg_pid,
        clipboard_seq,
    }
}

pub fn state() -> AuditStateResult {
    let s = snapshot();
    AuditStateResult {
        cursor: s.cursor,
        foreground_hwnd: s.foreground_hwnd,
        clipboard_seq: s.clipboard_seq,
    }
}

pub fn build_record_with_pids(
    before: AuditSnapshot,
    after: AuditSnapshot,
    target_hwnd: Option<i64>,
    target_pid: u32,
) -> AuditRecord {
    let hwnd_stolen = match target_hwnd {
        Some(target) if target != 0 => {
            before.foreground_hwnd != target && after.foreground_hwnd == target
        }
        _ => false,
    };
    let pid_stolen =
        target_pid != 0 && before.foreground_pid != target_pid && after.foreground_pid == target_pid;
    let agent_stole_focus = hwnd_stolen || pid_stolen;
    let clipboard_mutated = before.clipboard_seq != after.clipboard_seq;
    let interfered = agent_stole_focus || clipboard_mutated;
    AuditRecord {
        cursor_before: before.cursor,
        cursor_after: after.cursor,
        fg_before: before.foreground_hwnd,
        fg_after: after.foreground_hwnd,
        fg_before_pid: before.foreground_pid,
        fg_after_pid: after.foreground_pid,
        target_pid,
        clipboard_seq_before: before.clipboard_seq,
        clipboard_seq_after: after.clipboard_seq,
        agent_stole_focus,
        clipboard_mutated,
        interfered,
    }
}

pub fn build_record(
    before: AuditSnapshot,
    after: AuditSnapshot,
    target_hwnd: Option<i64>,
) -> AuditRecord {
    let target_pid = target_hwnd.map(hwnd_pid).unwrap_or(0);
    build_record_with_pids(before, after, target_hwnd, target_pid)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_audit_no_interference() {
        let b = AuditSnapshot {
            cursor: [10, 20],
            foreground_hwnd: 100,
            foreground_pid: 10,
            clipboard_seq: 5,
        };
        let a = AuditSnapshot {
            cursor: [15, 25], // user moved mouse
            foreground_hwnd: 100,
            foreground_pid: 10,
            clipboard_seq: 5,
        };
        let rec = build_record_with_pids(b, a, Some(200), 20);
        assert!(!rec.agent_stole_focus);
        assert!(!rec.clipboard_mutated);
        assert!(!rec.interfered);
    }

    #[test]
    fn test_audit_focus_steal_and_clipboard_detected() {
        let b = AuditSnapshot {
            cursor: [0, 0],
            foreground_hwnd: 100,
            foreground_pid: 10,
            clipboard_seq: 5,
        };
        let a = AuditSnapshot {
            cursor: [0, 0],
            foreground_hwnd: 200,
            foreground_pid: 20,
            clipboard_seq: 6,
        };
        let rec = build_record_with_pids(b, a, Some(200), 20);
        assert!(rec.agent_stole_focus);
        assert!(rec.clipboard_mutated);
        assert!(rec.interfered);
    }

    #[test]
    fn test_audit_detects_same_pid_child_hwnd_focus_steal() {
        // WinUI 3 case: target_hwnd is top-level 990380 (pid 33176),
        // but foreground jumped to child InputSiteWindowClass 2300746 (same pid 33176).
        let b = AuditSnapshot {
            cursor: [258, 883],
            foreground_hwnd: 1704694,
            foreground_pid: 59116,
            clipboard_seq: 3683,
        };
        let a = AuditSnapshot {
            cursor: [258, 883],
            foreground_hwnd: 2300746,
            foreground_pid: 33176,
            clipboard_seq: 3683,
        };
        let rec = build_record_with_pids(b, a, Some(990380), 33176);
        assert!(rec.agent_stole_focus);
        assert!(!rec.clipboard_mutated);
        assert!(rec.interfered);
        assert_eq!(rec.target_pid, 33176);
        assert_eq!(rec.fg_after_pid, 33176);
    }
}
