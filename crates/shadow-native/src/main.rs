mod audit;
mod bg_input;
mod capture;
mod clipboard;
mod dpi;
mod foreground_escalate;
mod ocr;
mod protocol;
mod uia;
mod win32_tree;
mod window_mgr;

use crate::capture::CaptureManager;
use crate::protocol::{
    AppError, AppResult, BgInputParams, CaptureDesktopParams, CaptureWindowParams,
    ClipboardReadParams, ClipboardWriteParams, DebugWindowInfoParams, DetectBgCapabilityParams,
    KillAppParams, ListWindowsParams, OcrWindowParams, PingResult, RpcError, RpcErrorBody,
    RpcRequest, RpcSuccess, SetWindowFrameParams, SpawnBackgroundParams, UiaActParams,
    UiaHitTestParams, UiaTreeParams, UiaTreeResult, WaitVisualSettleParams, ZoomRegionParams,
};
use crate::uia::UiaWorker;
use serde::de::DeserializeOwned;
use serde_json::Value;
use std::collections::HashMap;
use std::io::{self, BufRead, Write};
use std::time::Instant;
use windows::Win32::Foundation::HWND;

#[derive(Debug, Clone, PartialEq, Eq)]
struct UiaCacheKey {
    max_depth: usize,
    max_elements: usize,
    interactive_only: bool,
    include_observations: bool,
    prefer_fast_win32: bool,
    query: Option<String>,
}

impl UiaCacheKey {
    fn from_params(p: &UiaTreeParams) -> Self {
        Self {
            max_depth: p.max_depth,
            max_elements: p.max_elements,
            interactive_only: p.interactive_only,
            include_observations: p.include_observations,
            prefer_fast_win32: p.prefer_fast_win32,
            query: p.query.clone(),
        }
    }
}

struct AppState {
    dpi_aware: bool,
    capture: CaptureManager,
    uia: UiaWorker,
    uia_cache: HashMap<i64, (u64, Option<u64>, UiaCacheKey, UiaTreeResult)>,
}

fn parse_params<T: DeserializeOwned>(v: Value) -> AppResult<T> {
    let val = if v.is_null() {
        Value::Object(serde_json::Map::new())
    } else {
        v
    };
    serde_json::from_value(val)
        .map_err(|e| AppError::new("INVALID_PARAMS", format!("invalid params: {e}")))
}

fn extract_target_hwnd(params: &Value) -> Option<i64> {
    params.get("hwnd").and_then(|v| v.as_i64())
}

fn dispatch(state: &mut AppState, method: &str, params: Value) -> AppResult<Value> {
    match method {
        "ping" => {
            let res = PingResult {
                version: env!("CARGO_PKG_VERSION"),
                dpi_aware: state.dpi_aware,
                wgc_available: state.capture.is_wgc_available(),
                uia_ready: state.uia.is_ready(),
            };
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "audit_state" => {
            let res = audit::state();
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "list_windows" => {
            let p: ListWindowsParams = parse_params(params)?;
            let res = window_mgr::list_windows(p.include_hidden);
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "spawn_background" => {
            let p: SpawnBackgroundParams = parse_params(params)?;
            let res = window_mgr::spawn_background(p)?;
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "launch_app" => {
            let p: SpawnBackgroundParams = parse_params(params)?;
            let res = window_mgr::launch_app(p)?;
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "capture_window" => {
            let p: CaptureWindowParams = parse_params(params)?;
            let res = state.capture.capture_window(p)?;
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "capture_desktop" => {
            let p: CaptureDesktopParams = parse_params(params)?;
            let res = state.capture.capture_desktop(p)?;
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "zoom_region" => {
            let p: ZoomRegionParams = parse_params(params)?;
            let res = state.capture.zoom_region(p)?;
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "uia_tree" => {
            let p: UiaTreeParams = parse_params(params)?;
            let hwnd = p.hwnd;
            let epoch = state.capture.last_action_epoch(hwnd);
            let frame_hash = state.capture.last_hash(hwnd);
            let key = UiaCacheKey::from_params(&p);

            if p.use_cache {
                if let Some((c_ep, c_hash, c_key, c_res)) = state.uia_cache.get(&hwnd) {
                    if *c_ep == epoch && *c_hash == frame_hash && *c_key == key {
                        let mut cached = c_res.clone();
                        cached.tree_source = "uia_cached".to_string();
                        cached.tree_ms = 0.0;
                        return serde_json::to_value(cached)
                            .map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()));
                    }
                }
            }

            let res = if p.prefer_fast_win32 {
                match win32_tree::try_collect_fast_tree(&p) {
                    Some(fast_res) => fast_res?,
                    None => state.uia.uia_tree(p)?,
                }
            } else {
                state.uia.uia_tree(p)?
            };
            state.uia_cache.insert(hwnd, (epoch, frame_hash, key, res.clone()));
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "uia_act" => {
            let p: UiaActParams = parse_params(params)?;
            let hwnd = p.hwnd;
            let res = if p.ref_id.starts_with("w32:") {
                win32_tree::perform_action(&p)?
            } else {
                state.uia.uia_act(p)?
            };
            state.capture.mark_window_acted(hwnd);
            state.uia_cache.remove(&hwnd);
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "ocr_window" => {
            let p: OcrWindowParams = parse_params(params)?;
            let res = ocr::ocr_window(&mut state.capture, p)?;
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "uia_hit_test" => {
            let p: UiaHitTestParams = parse_params(params)?;
            let hwnd = p.hwnd;
            let res = state.uia.uia_hit_test(p)?;
            if res.invoked {
                state.capture.mark_window_acted(hwnd);
                state.uia_cache.remove(&hwnd);
            }
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "detect_bg_capability" => {
            let p: DetectBgCapabilityParams = parse_params(params)?;
            let res = bg_input::detect_bg_capability(p)?;
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "bg_input" => {
            let p: BgInputParams = parse_params(params)?;
            let hwnd = p.hwnd;
            let res = bg_input::bg_input(p, Some(&state.uia))?;
            state.capture.mark_window_acted(hwnd);
            state.uia_cache.remove(&hwnd);
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "wait_visual_settle" => {
            let p: WaitVisualSettleParams = parse_params(params)?;
            let res = state.capture.wait_visual_settle(p)?;
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "set_window_frame" => {
            let p: SetWindowFrameParams = parse_params(params)?;
            let hwnd = p.hwnd;
            let res = window_mgr::set_window_frame(p)?;
            state.capture.mark_window_acted(hwnd);
            state.uia_cache.remove(&hwnd);
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "kill_app" => {
            let p: KillAppParams = parse_params(params)?;
            let res = window_mgr::kill_app(p)?;
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "get_screen_size" => {
            let res = window_mgr::get_screen_size();
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "debug_window_info" => {
            let p: DebugWindowInfoParams = parse_params(params)?;
            let res = window_mgr::debug_window_info(p)?;
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "clipboard_read" => {
            let p: ClipboardReadParams = parse_params(params)?;
            let res = clipboard::clipboard_read(p)?;
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        "clipboard_write" => {
            let p: ClipboardWriteParams = parse_params(params)?;
            let res = clipboard::clipboard_write(p)?;
            serde_json::to_value(res).map_err(|e| AppError::new("SERIALIZE_ERROR", e.to_string()))
        }
        other => Err(AppError::new(
            "METHOD_NOT_FOUND",
            format!("unknown method: {other}"),
        )),
    }
}

fn write_line<T: serde::Serialize>(out: &mut impl Write, value: &T) {
    if let Ok(line) = serde_json::to_string(value) {
        let _ = writeln!(out, "{line}");
        let _ = out.flush();
    }
}

fn main() {
    let dpi_aware = dpi::init_dpi_awareness();
    let _ = unsafe {
        windows::Win32::System::Com::CoInitializeEx(
            None,
            windows::Win32::System::Com::COINIT_MULTITHREADED,
        )
    };
    let capture = CaptureManager::new();
    let uia = UiaWorker::start();
    eprintln!(
        "[shadow-native] v{} started (dpi_aware={}, wgc_available={}, uia_ready={})",
        env!("CARGO_PKG_VERSION"),
        dpi_aware,
        capture.is_wgc_available(),
        uia.is_ready()
    );

    let mut state = AppState {
        dpi_aware,
        capture,
        uia,
        uia_cache: HashMap::new(),
    };

    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut out = io::BufWriter::new(stdout.lock());

    for line_res in stdin.lock().lines() {
        let line = match line_res {
            Ok(l) => l,
            Err(e) => {
                eprintln!("[shadow-native] stdin read error: {e}");
                break;
            }
        };
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }

        let t0 = Instant::now();
        let before = audit::snapshot();
        let req: RpcRequest = match serde_json::from_str(trimmed) {
            Ok(r) => r,
            Err(e) => {
                let after = audit::snapshot();
                let resp = RpcError {
                    id: Value::Null,
                    ok: false,
                    error: RpcErrorBody {
                        code: "PARSE_ERROR".to_string(),
                        message: format!("invalid JSON request: {e}"),
                    },
                    latency_ms: t0.elapsed().as_secs_f64() * 1000.0,
                    audit: audit::build_record(before, after, None),
                };
                write_line(&mut out, &resp);
                continue;
            }
        };

        let target_hwnd = extract_target_hwnd(&req.params);
        let restore_focus_if_stolen = req.method == "uia_act"
            && req
                .params
                .get("restore_focus_if_stolen")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
        let result = dispatch(&mut state, &req.method, req.params);
        let mut after = audit::snapshot();

        let target_for_audit = match &result {
            Ok(val) if req.method == "spawn_background" || req.method == "launch_app" => {
                val.get("hwnd").and_then(|v| v.as_i64()).or(target_hwnd)
            }
            _ => target_hwnd,
        };
        let mut audit_rec = audit::build_record(before, after, target_for_audit);
        if restore_focus_if_stolen && audit_rec.agent_stole_focus && before.foreground_hwnd != 0 {
            let stolen_fg = audit_rec.fg_after;
            let orig_hwnd = HWND(before.foreground_hwnd as isize as *mut core::ffi::c_void);
            let restored = foreground_escalate::restore_foreground(orig_hwnd);
            eprintln!(
                "[shadow-native] focus-guard: restored fg=0x{:x} after steal to 0x{:x} (ok={})",
                before.foreground_hwnd, stolen_fg, restored
            );
            after = audit::snapshot();
            audit_rec = audit::build_record(before, after, target_for_audit);
        }
        let latency_ms = t0.elapsed().as_secs_f64() * 1000.0;

        match result {
            Ok(val) => {
                let resp = RpcSuccess {
                    id: req.id,
                    ok: true,
                    result: val,
                    latency_ms,
                    audit: audit_rec,
                };
                write_line(&mut out, &resp);
            }
            Err(err) => {
                let resp = RpcError {
                    id: req.id,
                    ok: false,
                    error: RpcErrorBody {
                        code: err.code.to_string(),
                        message: err.message,
                    },
                    latency_ms,
                    audit: audit_rec,
                };
                write_line(&mut out, &resp);
            }
        }
    }
}
