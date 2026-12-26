// Explicit user-requested clipboard RPC module ONLY.
// Never called by typing, UIA, capture, or background input paths.

use crate::protocol::{
    AppError, AppResult, ClipboardReadParams, ClipboardReadResult, ClipboardWriteParams,
    ClipboardWriteResult,
};
use std::ffi::OsStr;
use std::os::windows::ffi::OsStrExt;
use windows::Win32::Foundation::{HANDLE, HGLOBAL};
use windows::Win32::System::DataExchange::{
    CloseClipboard, EmptyClipboard, EnumClipboardFormats, GetClipboardData,
    GetClipboardSequenceNumber, IsClipboardFormatAvailable, OpenClipboard, SetClipboardData,
};

const CF_TEXT: u32 = 1;
const CF_BITMAP: u32 = 2;
const CF_UNICODETEXT: u32 = 13;
const CF_HDROP: u32 = 15;
const GMEM_MOVEABLE: u32 = 0x0002;

extern "system" {
    fn GlobalAlloc(flags: u32, bytes: usize) -> isize;
    fn GlobalLock(mem: isize) -> *mut core::ffi::c_void;
    fn GlobalUnlock(mem: isize) -> i32;
    fn GlobalFree(mem: isize) -> isize;
    fn GlobalSize(mem: isize) -> usize;
}

fn format_name(fmt: u32) -> String {
    match fmt {
        CF_TEXT => "CF_TEXT".to_string(),
        CF_BITMAP => "CF_BITMAP".to_string(),
        CF_UNICODETEXT => "CF_UNICODETEXT".to_string(),
        CF_HDROP => "CF_HDROP".to_string(),
        other => format!("CF_{other}"),
    }
}

pub fn clipboard_read(params: ClipboardReadParams) -> AppResult<ClipboardReadResult> {
    let opened = unsafe { OpenClipboard(None) };
    if opened.is_err() {
        return Err(AppError::new("CLIPBOARD_BUSY", "OpenClipboard failed"));
    }

    let mut formats = Vec::new();
    let mut fmt = 0u32;
    loop {
        fmt = unsafe { EnumClipboardFormats(fmt) };
        if fmt == 0 {
            break;
        }
        formats.push(format_name(fmt));
        if formats.len() >= 32 {
            break;
        }
    }

    let has_text = unsafe { IsClipboardFormatAvailable(CF_UNICODETEXT).is_ok() };
    let mut text = None;
    if params.include_text && has_text {
        if let Ok(handle) = unsafe { GetClipboardData(CF_UNICODETEXT) } {
            let mem = handle.0 as isize;
            if mem != 0 {
                let sz = unsafe { GlobalSize(mem) };
                let ptr = unsafe { GlobalLock(mem) } as *const u16;
                if !ptr.is_null() && sz >= 2 {
                    let max_u16 = sz / 2;
                    let slice = unsafe { std::slice::from_raw_parts(ptr, max_u16) };
                    let end = slice.iter().position(|&c| c == 0).unwrap_or(max_u16);
                    text = Some(String::from_utf16_lossy(&slice[..end]));
                    unsafe {
                        GlobalUnlock(mem);
                    }
                }
            }
        }
    }

    unsafe {
        let _ = CloseClipboard();
    }
    let sequence = unsafe { GetClipboardSequenceNumber() };
    Ok(ClipboardReadResult {
        sequence,
        formats,
        has_text,
        text,
    })
}

pub fn clipboard_write(params: ClipboardWriteParams) -> AppResult<ClipboardWriteResult> {
    let wide: Vec<u16> = OsStr::new(&params.text)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    let byte_len = wide.len() * std::mem::size_of::<u16>();

    let opened = unsafe { OpenClipboard(None) };
    if opened.is_err() {
        return Err(AppError::new("CLIPBOARD_BUSY", "OpenClipboard failed"));
    }

    if unsafe { EmptyClipboard().is_err() } {
        unsafe {
            let _ = CloseClipboard();
        }
        return Err(AppError::new("CLIPBOARD_ERROR", "EmptyClipboard failed"));
    }

    let mem = unsafe { GlobalAlloc(GMEM_MOVEABLE, byte_len) };
    if mem == 0 {
        unsafe {
            let _ = CloseClipboard();
        }
        return Err(AppError::new("CLIPBOARD_ERROR", "GlobalAlloc failed"));
    }

    let ptr = unsafe { GlobalLock(mem) } as *mut u16;
    if ptr.is_null() {
        unsafe {
            GlobalFree(mem);
            let _ = CloseClipboard();
        }
        return Err(AppError::new("CLIPBOARD_ERROR", "GlobalLock failed"));
    }
    unsafe {
        std::ptr::copy_nonoverlapping(wide.as_ptr(), ptr, wide.len());
        GlobalUnlock(mem);
    }

    let hg = HGLOBAL(mem as *mut core::ffi::c_void);
    let res = unsafe { SetClipboardData(CF_UNICODETEXT, Some(HANDLE(hg.0))) };
    unsafe {
        let _ = CloseClipboard();
    }
    if res.is_err() {
        unsafe {
            GlobalFree(mem);
        }
        return Err(AppError::new("CLIPBOARD_ERROR", "SetClipboardData failed"));
    }

    let sequence = unsafe { GetClipboardSequenceNumber() };
    Ok(ClipboardWriteResult {
        written: true,
        sequence,
        length: params.text.chars().count(),
    })
}
