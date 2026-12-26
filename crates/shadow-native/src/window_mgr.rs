use crate::bg_input::detect_bg_capability;
use crate::dpi::{dpi_to_scale, window_dpi};
use crate::protocol::{
    AppError, AppResult, ChildWindowInfo, DebugWindowInfoParams, DebugWindowInfoResult,
    DetectBgCapabilityParams, GetScreenSizeResult, KillAppParams, KillAppResult,
    ListWindowsResult, SetWindowFrameParams, SetWindowFrameResult, SpawnBackgroundParams,
    SpawnBackgroundResult, WindowInfo,
};
use std::collections::HashSet;
use std::ffi::OsStr;
use std::mem::size_of;
use std::os::windows::ffi::OsStrExt;
use std::path::Path;
use std::ptr::null_mut;
use std::time::{Duration, Instant};
use windows::core::{BOOL, PWSTR};
use windows::Win32::Foundation::{CloseHandle, HANDLE, HWND, LPARAM, RECT, WPARAM};
use windows::Win32::Graphics::Dwm::{DwmGetWindowAttribute, DWMWA_EXTENDED_FRAME_BOUNDS};
use windows::Win32::Security::{GetTokenInformation, TokenElevation, TOKEN_ELEVATION, TOKEN_QUERY};
use windows::Win32::System::Diagnostics::ToolHelp::{
    CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W, TH32CS_SNAPPROCESS,
};
use windows::Win32::System::Threading::{
    CreateProcessW, OpenProcess, OpenProcessToken, QueryFullProcessImageNameW, TerminateProcess,
    PROCESS_CREATION_FLAGS, PROCESS_INFORMATION, PROCESS_NAME_WIN32,
    PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_TERMINATE, STARTF_USESHOWWINDOW, STARTUPINFOW,
};
use windows::Win32::UI::Input::KeyboardAndMouse::IsWindowEnabled;
use windows::Win32::UI::WindowsAndMessaging::{
    EnumChildWindows, EnumWindows, GetClassNameW, GetSystemMetrics, GetWindowRect,
    GetWindowTextLengthW, GetWindowTextW, GetWindowThreadProcessId, IsIconic, IsWindow,
    IsWindowVisible, PostMessageW, SetWindowPos, HWND_BOTTOM, HWND_NOTOPMOST, SM_CXSCREEN,
    SM_CXVIRTUALSCREEN, SM_CYSCREEN, SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN,
    SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE, SWP_SHOWWINDOW, SW_SHOWNOACTIVATE, WM_CLOSE,
};

pub fn hwnd_from_i64(v: i64) -> AppResult<HWND> {
    if v == 0 {
        return Err(AppError::new("INVALID_HWND", "hwnd must be non-zero"));
    }
    let hwnd = HWND(v as isize as *mut core::ffi::c_void);
    if !unsafe { IsWindow(Some(hwnd)).as_bool() } {
        return Err(AppError::new(
            "WINDOW_NOT_FOUND",
            format!("hwnd {v} is not a valid window"),
        ));
    }
    Ok(hwnd)
}

pub fn get_window_rect(hwnd: HWND) -> [i32; 4] {
    let mut rect = RECT::default();
    let ok = unsafe { GetWindowRect(hwnd, &mut rect).is_ok() };
    if ok {
        [rect.left, rect.top, rect.right, rect.bottom]
    } else {
        [0, 0, 0, 0]
    }
}

pub fn get_extended_frame_rect(hwnd: HWND) -> [i32; 4] {
    let mut rect = RECT::default();
    let hr = unsafe {
        DwmGetWindowAttribute(
            hwnd,
            DWMWA_EXTENDED_FRAME_BOUNDS,
            &mut rect as *mut _ as *mut core::ffi::c_void,
            size_of::<RECT>() as u32,
        )
    };
    if hr.is_ok() && rect.right > rect.left && rect.bottom > rect.top {
        [rect.left, rect.top, rect.right, rect.bottom]
    } else {
        get_window_rect(hwnd)
    }
}

pub fn get_window_title(hwnd: HWND) -> String {
    let len = unsafe { GetWindowTextLengthW(hwnd) };
    if len <= 0 {
        return String::new();
    }
    let mut buf = vec![0u16; (len as usize) + 1];
    let copied = unsafe { GetWindowTextW(hwnd, &mut buf) };
    if copied <= 0 {
        return String::new();
    }
    String::from_utf16_lossy(&buf[..copied as usize])
}

pub fn get_window_class(hwnd: HWND) -> String {
    let mut buf = vec![0u16; 256];
    let copied = unsafe { GetClassNameW(hwnd, &mut buf) };
    if copied <= 0 {
        return String::new();
    }
    String::from_utf16_lossy(&buf[..copied as usize])
}

pub fn get_process_full_info(pid: u32) -> (String, String, bool) {
    if pid == 0 {
        return (String::new(), String::new(), false);
    }
    let proc_handle = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid) };
    let handle = match proc_handle {
        Ok(h) => h,
        Err(_) => return (String::new(), String::new(), false),
    };

    let mut name_buf = vec![0u16; 1024];
    let mut size = name_buf.len() as u32;
    let (name, full_path) = if unsafe {
        QueryFullProcessImageNameW(
            handle,
            PROCESS_NAME_WIN32,
            PWSTR(name_buf.as_mut_ptr()),
            &mut size,
        )
        .is_ok()
    } {
        let full = String::from_utf16_lossy(&name_buf[..size as usize]);
        let base = Path::new(&full)
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_else(|| full.clone());
        (base, full)
    } else {
        (String::new(), String::new())
    };

    let elevated = is_handle_elevated(handle);
    unsafe {
        let _ = CloseHandle(handle);
    }
    (name, full_path, elevated)
}

pub fn get_process_info(pid: u32) -> (String, bool) {
    let (name, _path, elev) = get_process_full_info(pid);
    (name, elev)
}

pub fn is_window_elevated(hwnd: HWND) -> bool {
    let mut pid = 0u32;
    unsafe {
        GetWindowThreadProcessId(hwnd, Some(&mut pid));
    }
    if pid == 0 {
        return false;
    }
    let (_, elev) = get_process_info(pid);
    elev
}

fn is_handle_elevated(proc_handle: HANDLE) -> bool {
    let mut token = HANDLE::default();
    if unsafe { OpenProcessToken(proc_handle, TOKEN_QUERY, &mut token).is_err() } {
        return false;
    }
    let mut elev = TOKEN_ELEVATION::default();
    let mut ret_len = 0u32;
    let ok = unsafe {
        GetTokenInformation(
            token,
            TokenElevation,
            Some(&mut elev as *mut _ as *mut core::ffi::c_void),
            size_of::<TOKEN_ELEVATION>() as u32,
            &mut ret_len,
        )
        .is_ok()
    };
    unsafe {
        let _ = CloseHandle(token);
    }
    ok && elev.TokenIsElevated != 0
}

struct EnumCtx {
    include_hidden: bool,
    windows: Vec<WindowInfo>,
}

unsafe extern "system" fn enum_windows_proc(hwnd: HWND, lparam: LPARAM) -> BOOL {
    let ctx = &mut *(lparam.0 as *mut EnumCtx);
    let visible = IsWindowVisible(hwnd).as_bool();
    if !ctx.include_hidden && !visible {
        return BOOL(1);
    }
    let rect = get_window_rect(hwnd);
    let w = rect[2] - rect[0];
    let h = rect[3] - rect[1];
    let minimized = IsIconic(hwnd).as_bool();
    if !ctx.include_hidden && !minimized && (w <= 0 || h <= 0) {
        return BOOL(1);
    }
    let title = get_window_title(hwnd);
    if !ctx.include_hidden && title.is_empty() {
        return BOOL(1);
    }
    let class_name = get_window_class(hwnd);
    let mut pid = 0u32;
    GetWindowThreadProcessId(hwnd, Some(&mut pid));
    let (process_name, elevated) = get_process_info(pid);
    let dpi = window_dpi(hwnd);
    ctx.windows.push(WindowInfo {
        hwnd: hwnd.0 as isize as i64,
        pid,
        title,
        class_name,
        process_name,
        rect,
        dpi,
        scale: dpi_to_scale(dpi),
        visible,
        minimized,
        elevated,
    });
    BOOL(1)
}

pub fn list_windows(include_hidden: bool) -> ListWindowsResult {
    let mut ctx = EnumCtx {
        include_hidden,
        windows: Vec::new(),
    };
    unsafe {
        let _ = EnumWindows(
            Some(enum_windows_proc),
            LPARAM(&mut ctx as *mut _ as isize),
        );
    }
    ListWindowsResult {
        windows: ctx.windows,
    }
}

fn quote_arg(arg: &str) -> String {
    if arg.is_empty() {
        return "\"\"".to_string();
    }
    if !arg.contains([' ', '\t', '"', '\n', '\r']) {
        return arg.to_string();
    }
    let mut out = String::from("\"");
    let mut backslashes = 0usize;
    for ch in arg.chars() {
        match ch {
            '\\' => backslashes += 1,
            '"' => {
                out.extend(std::iter::repeat('\\').take(backslashes * 2 + 1));
                out.push('"');
                backslashes = 0;
            }
            _ => {
                out.extend(std::iter::repeat('\\').take(backslashes));
                out.push(ch);
                backslashes = 0;
            }
        }
    }
    out.extend(std::iter::repeat('\\').take(backslashes * 2));
    out.push('"');
    out
}

fn to_wide_null(s: &str) -> Vec<u16> {
    OsStr::new(s).encode_wide().chain(std::iter::once(0)).collect()
}

fn collect_descendant_pids(root_pid: u32) -> HashSet<u32> {
    let mut pids = HashSet::new();
    pids.insert(root_pid);
    let snap = match unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) } {
        Ok(h) => h,
        Err(_) => return pids,
    };
    let mut edges: Vec<(u32, u32)> = Vec::new();
    let mut entry = PROCESSENTRY32W {
        dwSize: size_of::<PROCESSENTRY32W>() as u32,
        ..Default::default()
    };
    if unsafe { Process32FirstW(snap, &mut entry).is_ok() } {
        loop {
            edges.push((entry.th32ParentProcessID, entry.th32ProcessID));
            if unsafe { Process32NextW(snap, &mut entry).is_err() } {
                break;
            }
        }
    }
    unsafe {
        let _ = CloseHandle(snap);
    }
    let mut changed = true;
    while changed {
        changed = false;
        for &(ppid, pid) in &edges {
            if pids.contains(&ppid) && pids.insert(pid) {
                changed = true;
            }
        }
    }
    pids
}

struct FindPidCtx {
    pids: HashSet<u32>,
    found: Option<HWND>,
}

unsafe extern "system" fn find_window_by_pid_proc(hwnd: HWND, lparam: LPARAM) -> BOOL {
    let ctx = &mut *(lparam.0 as *mut FindPidCtx);
    if !IsWindowVisible(hwnd).as_bool() {
        return BOOL(1);
    }
    let mut pid = 0u32;
    GetWindowThreadProcessId(hwnd, Some(&mut pid));
    if ctx.pids.contains(&pid) {
        let rect = get_window_rect(hwnd);
        if rect[2] > rect[0] && rect[3] > rect[1] {
            ctx.found = Some(hwnd);
            return BOOL(0);
        }
    }
    BOOL(1)
}

fn position_window_no_activate(
    hwnd: HWND,
    x: Option<i32>,
    y: Option<i32>,
    width: Option<i32>,
    height: Option<i32>,
    send_to_back: bool,
) -> [i32; 4] {
    let cur = get_window_rect(hwnd);
    let target_x = x.unwrap_or(cur[0]);
    let target_y = y.unwrap_or(cur[1]);
    let target_w = width.unwrap_or(cur[2] - cur[0]);
    let target_h = height.unwrap_or(cur[3] - cur[1]);

    let mut flags = SWP_NOACTIVATE | SWP_SHOWWINDOW;
    if x.is_none() && y.is_none() {
        flags |= SWP_NOMOVE;
    }
    if width.is_none() && height.is_none() {
        flags |= SWP_NOSIZE;
    }
    let insert_after = if send_to_back {
        HWND_BOTTOM
    } else {
        HWND_NOTOPMOST
    };

    unsafe {
        let _ = SetWindowPos(
            hwnd,
            Some(insert_after),
            target_x,
            target_y,
            target_w,
            target_h,
            flags,
        );
    }
    get_window_rect(hwnd)
}

pub fn spawn_background(params: SpawnBackgroundParams) -> AppResult<SpawnBackgroundResult> {
    if params.exe.trim().is_empty() {
        return Err(AppError::new("INVALID_PARAMS", "exe must not be empty"));
    }

    let mut cmd_parts = vec![quote_arg(&params.exe)];
    for arg in &params.args {
        cmd_parts.push(quote_arg(arg));
    }
    let cmdline = cmd_parts.join(" ");
    let mut cmd_wide = to_wide_null(&cmdline);
    let cwd_wide = params.cwd.as_deref().map(to_wide_null);

    let mut si = STARTUPINFOW {
        cb: size_of::<STARTUPINFOW>() as u32,
        dwFlags: STARTF_USESHOWWINDOW,
        wShowWindow: SW_SHOWNOACTIVATE.0 as u16,
        ..Default::default()
    };
    let mut pi = PROCESS_INFORMATION::default();

    let creation_flags = PROCESS_CREATION_FLAGS(0x0800_0000 | 0x0000_0200); // CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    let created = unsafe {
        CreateProcessW(
            None,
            Some(PWSTR(cmd_wide.as_mut_ptr())),
            None,
            None,
            false,
            creation_flags,
            None,
            cwd_wide
                .as_ref()
                .map(|w| windows::core::PCWSTR(w.as_ptr()))
                .unwrap_or(windows::core::PCWSTR(null_mut())),
            &mut si,
            &mut pi,
        )
    };
    if let Err(e) = created {
        return Err(AppError::new(
            "SPAWN_FAILED",
            format!("CreateProcessW failed: {e}"),
        ));
    }

    let pid = pi.dwProcessId;
    unsafe {
        let _ = CloseHandle(pi.hThread);
        let _ = CloseHandle(pi.hProcess);
    }

    let start = Instant::now();
    let timeout = Duration::from_millis(params.timeout_ms.max(100));
    let mut found_hwnd = None;
    let mut check_descendants = false;

    while start.elapsed() < timeout {
        let pids = if check_descendants {
            collect_descendant_pids(pid)
        } else {
            let mut s = HashSet::new();
            s.insert(pid);
            s
        };
        let mut ctx = FindPidCtx { pids, found: None };
        unsafe {
            let _ = EnumWindows(
                Some(find_window_by_pid_proc),
                LPARAM(&mut ctx as *mut _ as isize),
            );
        }
        if let Some(h) = ctx.found {
            found_hwnd = Some(h);
            break;
        }
        if start.elapsed() >= Duration::from_millis(400) {
            check_descendants = true;
        }
        std::thread::sleep(Duration::from_millis(20));
    }

    let hwnd = found_hwnd.ok_or_else(|| {
        AppError::new(
            "SPAWN_TIMEOUT",
            format!(
                "process {pid} did not expose a visible top-level window within {}ms",
                params.timeout_ms
            ),
        )
    })?;

    let final_rect = position_window_no_activate(
        hwnd,
        params.x,
        params.y,
        params.width,
        params.height,
        params.send_to_back,
    );
    Ok(SpawnBackgroundResult {
        pid,
        hwnd: hwnd.0 as isize as i64,
        rect: final_rect,
    })
}

pub fn launch_app(params: SpawnBackgroundParams) -> AppResult<SpawnBackgroundResult> {
    // Diff existing visible top-level windows so Win11 AppX execution aliases (mspaint.exe, calc.exe,
    // notepad.exe) whose launcher exits/re-parents into a Packaged host are reliably discovered.
    let before_hwnds: HashSet<i64> = list_windows(false).windows.into_iter().map(|w| w.hwnd).collect();
    let exe_stem = Path::new(&params.exe)
        .file_stem()
        .map(|s| s.to_string_lossy().to_ascii_lowercase())
        .unwrap_or_default();

    let mut cmd_parts = vec![quote_arg(&params.exe)];
    for arg in &params.args {
        cmd_parts.push(quote_arg(arg));
    }
    let cmdline = cmd_parts.join(" ");
    let mut cmd_wide = to_wide_null(&cmdline);
    let cwd_wide = params.cwd.as_deref().map(to_wide_null);

    let mut si = STARTUPINFOW {
        cb: size_of::<STARTUPINFOW>() as u32,
        dwFlags: STARTF_USESHOWWINDOW,
        wShowWindow: SW_SHOWNOACTIVATE.0 as u16,
        ..Default::default()
    };
    let mut pi = PROCESS_INFORMATION::default();
    let creation_flags = PROCESS_CREATION_FLAGS(0x0800_0000 | 0x0000_0200);
    let created = unsafe {
        CreateProcessW(
            None,
            Some(PWSTR(cmd_wide.as_mut_ptr())),
            None,
            None,
            false,
            creation_flags,
            None,
            cwd_wide
                .as_ref()
                .map(|w| windows::core::PCWSTR(w.as_ptr()))
                .unwrap_or(windows::core::PCWSTR(null_mut())),
            &mut si,
            &mut pi,
        )
    };
    if let Err(e) = created {
        return Err(AppError::new(
            "SPAWN_FAILED",
            format!("CreateProcessW failed: {e}"),
        ));
    }
    let launch_pid = pi.dwProcessId;
    unsafe {
        let _ = CloseHandle(pi.hThread);
        let _ = CloseHandle(pi.hProcess);
    }

    let start = Instant::now();
    let timeout = Duration::from_millis(params.timeout_ms.max(500));
    while start.elapsed() < timeout {
        let wins = list_windows(false).windows;
        // 1. Exact PID or descendant match
        let desc = collect_descendant_pids(launch_pid);
        if let Some(w) = wins.iter().find(|w| desc.contains(&w.pid) && w.rect[2] > w.rect[0]) {
            let hwnd = hwnd_from_i64(w.hwnd)?;
            let rect = position_window_no_activate(
                hwnd,
                params.x,
                params.y,
                params.width,
                params.height,
                params.send_to_back,
            );
            return Ok(SpawnBackgroundResult {
                pid: w.pid,
                hwnd: w.hwnd,
                rect,
            });
        }
        // 2. Newly appeared window matching process stem (AppX / single-instance re-host)
        if !exe_stem.is_empty() {
            if let Some(w) = wins.iter().find(|w| {
                !before_hwnds.contains(&w.hwnd)
                    && w.rect[2] > w.rect[0]
                    && (w.process_name.to_ascii_lowercase().contains(&exe_stem)
                        || w.title.to_ascii_lowercase().contains(&exe_stem))
            }) {
                let hwnd = hwnd_from_i64(w.hwnd)?;
                let rect = position_window_no_activate(
                    hwnd,
                    params.x,
                    params.y,
                    params.width,
                    params.height,
                    params.send_to_back,
                );
                return Ok(SpawnBackgroundResult {
                    pid: w.pid,
                    hwnd: w.hwnd,
                    rect,
                });
            }
        }
        // 3. Any brand-new visible window after 350ms
        if start.elapsed() >= Duration::from_millis(350) {
            if let Some(w) = wins
                .iter()
                .find(|w| !before_hwnds.contains(&w.hwnd) && w.rect[2] > w.rect[0])
            {
                let hwnd = hwnd_from_i64(w.hwnd)?;
                let rect = position_window_no_activate(
                    hwnd,
                    params.x,
                    params.y,
                    params.width,
                    params.height,
                    params.send_to_back,
                );
                return Ok(SpawnBackgroundResult {
                    pid: w.pid,
                    hwnd: w.hwnd,
                    rect,
                });
            }
        }
        std::thread::sleep(Duration::from_millis(40));
    }

    Err(AppError::new(
        "SPAWN_TIMEOUT",
        format!(
            "launch_app '{}' (pid={launch_pid}) did not expose a visible window within {}ms",
            params.exe, params.timeout_ms
        ),
    ))
}

pub fn set_window_frame(params: SetWindowFrameParams) -> AppResult<SetWindowFrameResult> {
    let hwnd = hwnd_from_i64(params.hwnd)?;
    let cur = get_window_rect(hwnd);
    let tx = params.x.unwrap_or(cur[0]);
    let ty = params.y.unwrap_or(cur[1]);
    let tw = params.width.unwrap_or(cur[2] - cur[0]).max(1);
    let th = params.height.unwrap_or(cur[3] - cur[1]).max(1);

    let mut flags = SWP_NOACTIVATE;
    if params.x.is_none() && params.y.is_none() {
        flags |= SWP_NOMOVE;
    }
    if params.width.is_none() && params.height.is_none() {
        flags |= SWP_NOSIZE;
    }
    let _ = unsafe { SetWindowPos(hwnd, None, tx, ty, tw, th, flags) };
    let actual = get_window_rect(hwnd);
    let requested = [tx, ty, tx + tw, ty + th];
    let matched = (actual[0] - requested[0]).abs() <= 4
        && (actual[1] - requested[1]).abs() <= 4
        && ((actual[2] - actual[0]) - tw).abs() <= 16
        && ((actual[3] - actual[1]) - th).abs() <= 16;

    Ok(SetWindowFrameResult {
        hwnd: params.hwnd,
        requested,
        actual,
        matched,
    })
}

pub fn kill_app(params: KillAppParams) -> AppResult<KillAppResult> {
    let mut target_pid = params.pid.unwrap_or(0);
    if !params.force {
        if let Some(h) = params.hwnd {
            if let Ok(hwnd) = hwnd_from_i64(h) {
                if target_pid == 0 {
                    unsafe {
                        GetWindowThreadProcessId(hwnd, Some(&mut target_pid));
                    }
                }
                let _ = unsafe { PostMessageW(Some(hwnd), WM_CLOSE, WPARAM(0), LPARAM(0)) };
                return Ok(KillAppResult {
                    pid: target_pid,
                    closed: true,
                    method: "wm_close".to_string(),
                });
            }
        }
    }

    if target_pid == 0 {
        if let Some(h) = params.hwnd {
            if let Ok(hwnd) = hwnd_from_i64(h) {
                unsafe {
                    GetWindowThreadProcessId(hwnd, Some(&mut target_pid));
                }
            }
        }
    }
    if target_pid == 0 {
        return Err(AppError::new(
            "INVALID_PARAMS",
            "kill_app requires a valid pid or hwnd",
        ));
    }

    let handle = unsafe { OpenProcess(PROCESS_TERMINATE, false, target_pid) }
        .map_err(|e| AppError::new("KILL_FAILED", format!("OpenProcess({target_pid}) failed: {e}")))?;
    let res = unsafe { TerminateProcess(handle, 1) };
    unsafe {
        let _ = CloseHandle(handle);
    }
    res.map_err(|e| AppError::new("KILL_FAILED", format!("TerminateProcess failed: {e}")))?;
    Ok(KillAppResult {
        pid: target_pid,
        closed: true,
        method: "terminate_process".to_string(),
    })
}

pub fn get_screen_size() -> GetScreenSizeResult {
    let width = unsafe { GetSystemMetrics(SM_CXSCREEN) };
    let height = unsafe { GetSystemMetrics(SM_CYSCREEN) };
    let virtual_x = unsafe { GetSystemMetrics(SM_XVIRTUALSCREEN) };
    let virtual_y = unsafe { GetSystemMetrics(SM_YVIRTUALSCREEN) };
    let virtual_width = unsafe { GetSystemMetrics(SM_CXVIRTUALSCREEN) };
    let virtual_height = unsafe { GetSystemMetrics(SM_CYVIRTUALSCREEN) };
    let desktop_hwnd = unsafe { windows::Win32::UI::WindowsAndMessaging::GetDesktopWindow() };
    let dpi = window_dpi(desktop_hwnd);
    GetScreenSizeResult {
        width,
        height,
        virtual_x,
        virtual_y,
        virtual_width,
        virtual_height,
        dpi,
        scale: dpi_to_scale(dpi),
    }
}

struct EnumChildrenCtx {
    children: Vec<ChildWindowInfo>,
}

unsafe extern "system" fn enum_children_proc(hwnd: HWND, lparam: LPARAM) -> BOOL {
    let ctx = &mut *(lparam.0 as *mut EnumChildrenCtx);
    if ctx.children.len() >= 120 {
        return BOOL(0);
    }
    ctx.children.push(ChildWindowInfo {
        hwnd: hwnd.0 as isize as i64,
        class_name: get_window_class(hwnd),
        title: get_window_title(hwnd),
        rect: get_window_rect(hwnd),
        visible: IsWindowVisible(hwnd).as_bool(),
        enabled: IsWindowEnabled(hwnd).as_bool(),
    });
    BOOL(1)
}

pub fn debug_window_info(params: DebugWindowInfoParams) -> AppResult<DebugWindowInfoResult> {
    let hwnd_i64 = if let Some(h) = params.hwnd {
        h
    } else if let Some(pid) = params.pid {
        list_windows(true)
            .windows
            .into_iter()
            .find(|w| w.pid == pid && w.rect[2] > w.rect[0])
            .map(|w| w.hwnd)
            .ok_or_else(|| {
                AppError::new("WINDOW_NOT_FOUND", format!("no window found for pid {pid}"))
            })?
    } else {
        return Err(AppError::new(
            "INVALID_PARAMS",
            "debug_window_info requires hwnd or pid",
        ));
    };

    let hwnd = hwnd_from_i64(hwnd_i64)?;
    let mut pid = 0u32;
    unsafe {
        GetWindowThreadProcessId(hwnd, Some(&mut pid));
    }
    let (process_name, process_path, elevated) = get_process_full_info(pid);
    let dpi = window_dpi(hwnd);
    let rect = get_window_rect(hwnd);
    let extended_rect = get_extended_frame_rect(hwnd);

    let mut cctx = EnumChildrenCtx {
        children: Vec::new(),
    };
    unsafe {
        let _ = EnumChildWindows(
            Some(hwnd),
            Some(enum_children_proc),
            LPARAM(&mut cctx as *mut _ as isize),
        );
    }

    let bg_capability = detect_bg_capability(DetectBgCapabilityParams {
        hwnd: hwnd_i64,
        x: Some((rect[2] - rect[0]) / 2),
        y: Some(((rect[3] - rect[1]) * 3) / 5),
        coord_space: "window".to_string(),
    })?;

    Ok(DebugWindowInfoResult {
        hwnd: hwnd_i64,
        pid,
        title: get_window_title(hwnd),
        class_name: get_window_class(hwnd),
        process_name,
        process_path,
        rect,
        extended_rect,
        dpi,
        scale: dpi_to_scale(dpi),
        visible: unsafe { IsWindowVisible(hwnd).as_bool() },
        minimized: unsafe { IsIconic(hwnd).as_bool() },
        elevated,
        children: cctx.children,
        bg_capability,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_quote_arg() {
        assert_eq!(quote_arg("notepad.exe"), "notepad.exe");
        assert_eq!(quote_arg("hello world"), "\"hello world\"");
        assert_eq!(quote_arg(""), "\"\"");
        assert_eq!(quote_arg("a\"b"), "\"a\\\"b\"");
    }
}
