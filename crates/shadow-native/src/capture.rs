use crate::dpi::window_dpi;
use crate::protocol::{
    AppError, AppResult, CaptureDesktopParams, CaptureDesktopResult, CaptureWindowParams,
    CaptureWindowResult, WaitVisualSettleParams, WaitVisualSettleResult, ZoomRegionParams,
    ZoomRegionResult,
};
use crate::window_mgr::hwnd_from_i64;
use base64::engine::general_purpose::STANDARD as BASE64_STD;
use base64::Engine;
use image::codecs::jpeg::JpegEncoder;
use image::codecs::png::{CompressionType, FilterType as PngFilterType, PngEncoder};
use image::{ColorType, ImageEncoder};
use std::collections::HashMap;
use std::mem::size_of;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use windows::core::{factory, Interface};
use windows::Foundation::TypedEventHandler;
use windows::Graphics::Capture::{
    Direct3D11CaptureFramePool, GraphicsCaptureItem, GraphicsCaptureSession,
};
use windows::Graphics::DirectX::Direct3D11::IDirect3DDevice;
use windows::Graphics::DirectX::DirectXPixelFormat;
use windows::Graphics::SizeInt32;
use windows::Win32::Foundation::HWND;
use windows::Win32::Graphics::Direct3D::{
    D3D_DRIVER_TYPE_HARDWARE, D3D_DRIVER_TYPE_WARP, D3D_FEATURE_LEVEL_10_0, D3D_FEATURE_LEVEL_11_0,
};
use windows::Win32::Graphics::Direct3D11::{
    D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext, ID3D11Resource, ID3D11Texture2D,
    D3D11_CPU_ACCESS_READ, D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_MAPPED_SUBRESOURCE,
    D3D11_MAP_READ, D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC, D3D11_USAGE_STAGING,
};
use windows::Win32::Graphics::Dxgi::Common::{DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_SAMPLE_DESC};
use windows::Win32::Graphics::Dxgi::IDXGIDevice;
use windows::Win32::Graphics::Gdi::{
    BitBlt, CreateCompatibleBitmap, CreateCompatibleDC, DeleteDC, DeleteObject, GetDC, GetDIBits,
    ReleaseDC, SelectObject, BITMAPINFO, BITMAPINFOHEADER, BI_RGB, DIB_RGB_COLORS, SRCCOPY,
};
use windows::Win32::Storage::Xps::{PrintWindow, PRINT_WINDOW_FLAGS};
use windows::Win32::System::WinRT::Direct3D11::{
    CreateDirect3D11DeviceFromDXGIDevice, IDirect3DDxgiInterfaceAccess,
};
use windows::Win32::System::WinRT::Graphics::Capture::IGraphicsCaptureItemInterop;
use windows::Win32::UI::WindowsAndMessaging::{
    GetSystemMetrics, GetWindowRect, PW_RENDERFULLCONTENT, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN,
    SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN,
};

#[derive(Clone)]
struct RawFrame {
    width: u32,
    height: u32,
    bgra: Vec<u8>,
    hash: u64,
    backend: &'static str,
}

struct D3dContext {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    winrt_device: IDirect3DDevice,
}

struct WgcSessionEntry {
    _item: GraphicsCaptureItem,
    frame_pool: Direct3D11CaptureFramePool,
    _session: GraphicsCaptureSession,
    token: i64,
    size: SizeInt32,
    latest: Arc<Mutex<Option<RawFrame>>>,
    arrived_seq: Arc<AtomicU64>,
    last_captured_seq: u64,
    staging: Option<(ID3D11Texture2D, u32, u32)>,
}

impl Drop for WgcSessionEntry {
    fn drop(&mut self) {
        let _ = self.frame_pool.RemoveFrameArrived(self.token);
        let _ = self._session.Close();
        let _ = self.frame_pool.Close();
    }
}

pub struct CaptureManager {
    d3d: Option<D3dContext>,
    wgc_available: bool,
    sessions: HashMap<i64, WgcSessionEntry>,
    last_hashes: HashMap<i64, u64>,
    latest_full_raw: HashMap<i64, RawFrame>,
    global_epoch: u64,
    last_action_epoch: HashMap<i64, u64>,
    last_capture_epoch: HashMap<i64, u64>,
}

unsafe impl Send for CaptureManager {}

impl CaptureManager {
    pub fn new() -> Self {
        let supported = GraphicsCaptureSession::IsSupported().unwrap_or(false);
        let d3d = if supported {
            match init_d3d11() {
                Ok(ctx) => Some(ctx),
                Err(e) => {
                    eprintln!("[shadow-native] D3D11 init failed, using PrintWindow fallback: {e}");
                    None
                }
            }
        } else {
            None
        };
        let wgc_available = supported && d3d.is_some();
        Self {
            d3d,
            wgc_available,
            sessions: HashMap::new(),
            last_hashes: HashMap::new(),
            latest_full_raw: HashMap::new(),
            global_epoch: 1,
            last_action_epoch: HashMap::new(),
            last_capture_epoch: HashMap::new(),
        }
    }

    pub fn is_wgc_available(&self) -> bool {
        self.wgc_available
    }

    /// Record that an action (uia_act / bg_input / set_window_frame) mutated `hwnd`.
    /// Used to guarantee WGC never serves a stale pre-action frame on occluded Win32 GDI windows.
    pub fn mark_window_acted(&mut self, hwnd_key: i64) {
        self.global_epoch = self.global_epoch.saturating_add(1);
        self.last_action_epoch.insert(hwnd_key, self.global_epoch);
    }

    pub fn last_hash(&self, hwnd_key: i64) -> Option<u64> {
        self.last_hashes.get(&hwnd_key).copied()
    }

    pub fn last_action_epoch(&self, hwnd_key: i64) -> u64 {
        self.last_action_epoch.get(&hwnd_key).copied().unwrap_or(0)
    }

    /// Return the latest full-resolution BGRA frame for `hwnd_key`, capturing a fresh one
    /// via WGC / PrintWindow when uncached or when an action mutated the window since last capture.
    pub fn get_or_capture_raw(
        &mut self,
        hwnd_key: i64,
        prefer_wgc: bool,
    ) -> AppResult<(u32, u32, Vec<u8>, &'static str)> {
        let hwnd = hwnd_from_i64(hwnd_key)?;
        let acted_since_capture = self.window_has_unseen_action(hwnd_key);

        if !acted_since_capture {
            if let Some(raw) = self.latest_full_raw.get(&hwnd_key) {
                return Ok((raw.width, raw.height, raw.bgra.clone(), raw.backend));
            }
        }

        let frame = if prefer_wgc && self.wgc_available {
            match self.capture_wgc(hwnd, hwnd_key, acted_since_capture) {
                Ok(f) => f,
                Err(_) => capture_print_window(hwnd, "print_window")?,
            }
        } else {
            let backend = if acted_since_capture {
                "print_window_fresh"
            } else {
                "print_window"
            };
            capture_print_window(hwnd, backend)?
        };

        self.last_hashes.insert(hwnd_key, frame.hash);
        self.last_capture_epoch.insert(hwnd_key, self.global_epoch);
        let result = (frame.width, frame.height, frame.bgra.clone(), frame.backend);
        self.latest_full_raw.insert(hwnd_key, frame);
        Ok(result)
    }

    fn window_has_unseen_action(&self, hwnd_key: i64) -> bool {
        let act_ep = self.last_action_epoch.get(&hwnd_key).copied().unwrap_or(0);
        let cap_ep = self.last_capture_epoch.get(&hwnd_key).copied().unwrap_or(0);
        act_ep > cap_ep
    }

    pub fn capture_window(&mut self, params: CaptureWindowParams) -> AppResult<CaptureWindowResult> {
        let t0 = Instant::now();
        let hwnd = hwnd_from_i64(params.hwnd)?;
        let dpi = window_dpi(hwnd);
        let acted_since_capture = self.window_has_unseen_action(params.hwnd);

        let frame = if params.prefer_wgc && self.wgc_available {
            match self.capture_wgc(hwnd, params.hwnd, acted_since_capture) {
                Ok(f) => f,
                Err(_) => capture_print_window(hwnd, "print_window")?,
            }
        } else {
            capture_print_window(hwnd, "print_window")?
        };

        let prev_hash = self.last_hashes.insert(params.hwnd, frame.hash);
        let changed = prev_hash.map(|h| h != frame.hash).unwrap_or(true);
        let hash_hex = format!("{:016x}", frame.hash);
        self.last_capture_epoch.insert(params.hwnd, self.global_epoch);
        self.latest_full_raw.insert(params.hwnd, frame.clone());

        let orig_w = frame.width;
        let orig_h = frame.height;
        let (out_w, out_h, rgb) = if params.max_width > 0 && orig_w > params.max_width {
            let new_w = params.max_width;
            let new_h = ((orig_h as f64) * (new_w as f64) / (orig_w as f64))
                .round()
                .max(1.0) as u32;
            (
                new_w,
                new_h,
                resize_bgra_to_rgb(&frame.bgra, orig_w, orig_h, new_w, new_h),
            )
        } else {
            (orig_w, orig_h, bgra_to_rgb(&frame.bgra))
        };

        let scale_x = (orig_w as f64) / (out_w.max(1) as f64);
        let scale_y = (orig_h as f64) / (out_h.max(1) as f64);

        let encoded = match params.format.to_ascii_lowercase().as_str() {
            "jpeg" | "jpg" => encode_jpeg_rgb(&rgb, out_w, out_h, params.quality.clamp(10, 100))?,
            _ => encode_png_rgb(&rgb, out_w, out_h)?,
        };
        let image_b64 = BASE64_STD.encode(&encoded);
        let capture_ms = t0.elapsed().as_secs_f64() * 1000.0;

        Ok(CaptureWindowResult {
            hwnd: params.hwnd,
            width: out_w,
            height: out_h,
            orig_width: orig_w,
            orig_height: orig_h,
            scale_x,
            scale_y,
            dpi,
            backend: frame.backend.to_string(),
            frame_hash: hash_hex,
            changed,
            image_b64,
            capture_ms,
        })
    }

    pub fn capture_desktop(&mut self, params: CaptureDesktopParams) -> AppResult<CaptureDesktopResult> {
        let t0 = Instant::now();
        let frame = capture_desktop_gdi()?;
        let orig_w = frame.width;
        let orig_h = frame.height;
        let (out_w, out_h, rgb) = if params.max_width > 0 && orig_w > params.max_width {
            let new_w = params.max_width;
            let new_h = ((orig_h as f64) * (new_w as f64) / (orig_w as f64))
                .round()
                .max(1.0) as u32;
            (
                new_w,
                new_h,
                resize_bgra_to_rgb(&frame.bgra, orig_w, orig_h, new_w, new_h),
            )
        } else {
            (orig_w, orig_h, bgra_to_rgb(&frame.bgra))
        };
        let scale_x = (orig_w as f64) / (out_w.max(1) as f64);
        let scale_y = (orig_h as f64) / (out_h.max(1) as f64);
        let encoded = match params.format.to_ascii_lowercase().as_str() {
            "jpeg" | "jpg" => encode_jpeg_rgb(&rgb, out_w, out_h, params.quality.clamp(10, 100))?,
            _ => encode_png_rgb(&rgb, out_w, out_h)?,
        };
        Ok(CaptureDesktopResult {
            width: out_w,
            height: out_h,
            orig_width: orig_w,
            orig_height: orig_h,
            scale_x,
            scale_y,
            frame_hash: format!("{:016x}", frame.hash),
            image_b64: BASE64_STD.encode(&encoded),
            capture_ms: t0.elapsed().as_secs_f64() * 1000.0,
        })
    }

    pub fn zoom_region(&mut self, params: ZoomRegionParams) -> AppResult<ZoomRegionResult> {
        let t0 = Instant::now();
        let hwnd = hwnd_from_i64(params.hwnd)?;
        if !self.latest_full_raw.contains_key(&params.hwnd) || self.window_has_unseen_action(params.hwnd) {
            let fresh = if self.wgc_available {
                self.capture_wgc(hwnd, params.hwnd, true)
                    .or_else(|_| capture_print_window(hwnd, "print_window"))?
            } else {
                capture_print_window(hwnd, "print_window")?
            };
            self.last_capture_epoch.insert(params.hwnd, self.global_epoch);
            self.latest_full_raw.insert(params.hwnd, fresh);
        }

        let raw = self
            .latest_full_raw
            .get(&params.hwnd)
            .ok_or_else(|| AppError::new("ZOOM_FAILED", "no source frame available"))?;
        let orig_w = raw.width as i32;
        let orig_h = raw.height as i32;

        let mut x1 = params.x1.min(params.x2).clamp(0, orig_w.saturating_sub(1));
        let mut x2 = params.x1.max(params.x2).clamp(x1 + 1, orig_w);
        let mut y1 = params.y1.min(params.y2).clamp(0, orig_h.saturating_sub(1));
        let mut y2 = params.y1.max(params.y2).clamp(y1 + 1, orig_h);

        let pad = params.padding.clamp(0.0, 1.0);
        let rw = (x2 - x1) as f64;
        let rh = (y2 - y1) as f64;
        x1 = (x1 as f64 - rw * pad).floor().max(0.0) as i32;
        y1 = (y1 as f64 - rh * pad).floor().max(0.0) as i32;
        x2 = (x2 as f64 + rw * pad).ceil().min(orig_w as f64) as i32;
        y2 = (y2 as f64 + rh * pad).ceil().min(orig_h as f64) as i32;

        let cw = (x2 - x1).max(1) as u32;
        let ch = (y2 - y1).max(1) as u32;
        let mut rgb = Vec::with_capacity((cw * ch * 3) as usize);
        let stride = (raw.width as usize) * 4;
        for y in (y1 as usize)..(y2 as usize) {
            let row = &raw.bgra[y * stride..];
            for x in (x1 as usize)..(x2 as usize) {
                let off = x * 4;
                rgb.push(row[off + 2]);
                rgb.push(row[off + 1]);
                rgb.push(row[off]);
            }
        }

        let encoded = match params.format.to_ascii_lowercase().as_str() {
            "jpeg" | "jpg" => encode_jpeg_rgb(&rgb, cw, ch, params.quality.clamp(10, 100))?,
            _ => encode_png_rgb(&rgb, cw, ch)?,
        };
        Ok(ZoomRegionResult {
            hwnd: params.hwnd,
            crop_rect_orig: [x1, y1, x2, y2],
            width: cw,
            height: ch,
            orig_width: raw.width,
            orig_height: raw.height,
            image_b64: BASE64_STD.encode(&encoded),
            capture_ms: t0.elapsed().as_secs_f64() * 1000.0,
        })
    }

    pub fn wait_visual_settle(
        &mut self,
        params: WaitVisualSettleParams,
    ) -> AppResult<WaitVisualSettleResult> {
        let hwnd = hwnd_from_i64(params.hwnd)?;
        let t0 = Instant::now();
        let timeout = Duration::from_millis(params.timeout_ms.max(50));
        let settle = Duration::from_millis(params.settle_ms);
        let poll = Duration::from_millis(params.poll_ms.max(5));

        let baseline = params
            .prev_hash
            .as_deref()
            .and_then(|s| u64::from_str_radix(s, 16).ok())
            .or_else(|| self.last_hashes.get(&params.hwnd).copied());

        let mut changed = false;
        let mut last_hash = self.fast_hash(hwnd, params.hwnd)?;
        if let Some(b) = baseline {
            if last_hash != b {
                changed = true;
            }
        }
        let mut stable_since = Instant::now();

        while t0.elapsed() < timeout {
            std::thread::sleep(poll);
            let h = self.fast_hash(hwnd, params.hwnd)?;
            if h != last_hash {
                last_hash = h;
                stable_since = Instant::now();
                if let Some(b) = baseline {
                    if h != b {
                        changed = true;
                    }
                } else {
                    changed = true;
                }
            } else if let Some(b) = baseline {
                if h != b {
                    changed = true;
                }
            }

            let enough_wait = if baseline.is_some() {
                changed && stable_since.elapsed() >= settle
            } else {
                stable_since.elapsed() >= settle
            };
            if enough_wait {
                self.last_hashes.insert(params.hwnd, last_hash);
                return Ok(WaitVisualSettleResult {
                    settled: true,
                    changed,
                    frame_hash: format!("{:016x}", last_hash),
                    elapsed_ms: t0.elapsed().as_secs_f64() * 1000.0,
                });
            }
        }

        self.last_hashes.insert(params.hwnd, last_hash);
        Ok(WaitVisualSettleResult {
            settled: false,
            changed,
            frame_hash: format!("{:016x}", last_hash),
            elapsed_ms: t0.elapsed().as_secs_f64() * 1000.0,
        })
    }

    fn fast_hash(&mut self, hwnd: HWND, hwnd_key: i64) -> AppResult<u64> {
        if self.wgc_available && self.sessions.contains_key(&hwnd_key) {
            if let Some(d3d) = self.d3d.as_ref() {
                let entry = self.sessions.get_mut(&hwnd_key).unwrap();
                let mut newest_frame = None;
                while let Ok(frame) = entry.frame_pool.TryGetNextFrame() {
                    newest_frame = Some(frame);
                }
                if let Some(frame) = newest_frame {
                    if let Ok(content_size) = frame.ContentSize() {
                        if content_size.Width != entry.size.Width
                            || content_size.Height != entry.size.Height
                        {
                            if content_size.Width > 0 && content_size.Height > 0 {
                                entry.size = content_size;
                                let _ = entry.frame_pool.Recreate(
                                    &d3d.winrt_device,
                                    DirectXPixelFormat::B8G8R8A8UIntNormalized,
                                    2,
                                    content_size,
                                );
                            }
                        }
                    }
                    if let Ok(surface) = frame.Surface() {
                        if let Ok(raw) = readback_surface(d3d, &mut entry.staging, &surface) {
                            let h = raw.hash;
                            entry.last_captured_seq = entry.arrived_seq.load(Ordering::Acquire);
                            if let Ok(mut guard) = entry.latest.lock() {
                                *guard = Some(raw);
                            }
                            return Ok(h);
                        }
                    }
                }
                // Keep returning the active WGC session's latest frame hash when static
                // so static wait_visual_settle never flips hashes across capture backends.
                if let Ok(guard) = entry.latest.lock() {
                    if let Some(f) = guard.as_ref() {
                        return Ok(f.hash);
                    }
                }
            }
        }
        let frame = capture_print_window(hwnd, "print_window")?;
        Ok(frame.hash)
    }

    fn capture_wgc(
        &mut self,
        hwnd: HWND,
        hwnd_key: i64,
        acted_since_capture: bool,
    ) -> AppResult<RawFrame> {
        let d3d = self
            .d3d
            .as_ref()
            .ok_or_else(|| AppError::new("WGC_UNAVAILABLE", "D3D11 device unavailable"))?;

        let need_create = !self.sessions.contains_key(&hwnd_key);
        if need_create {
            let entry = create_wgc_session(d3d, hwnd)?;
            self.sessions.insert(hwnd_key, entry);
        }

        let entry = self.sessions.get_mut(&hwnd_key).unwrap();
        // Occluded Win32 GDI freshness guarantee:
        // WGC's 2-buffer FIFO pool can lag dozens of frames behind rapid GDI repaints
        // (e.g. returning stroke #2 when the window is already at stroke #67).
        // Whenever an action mutated `hwnd` since the last capture, probe
        // PrintWindow(PW_RENDERFULLCONTENT) directly so we ALWAYS return the current surface.
        if !need_create && acted_since_capture {
            // Drain any stale queued WGC frames so the next idle read starts clean
            while entry.frame_pool.TryGetNextFrame().is_ok() {}
            if let Ok(pw_frame) = capture_print_window(hwnd, "print_window_fresh") {
                if let Ok(mut guard) = entry.latest.lock() {
                    *guard = Some(pw_frame.clone());
                }
                return Ok(pw_frame);
            }
        }

        let wait_ms = if need_create { 120 } else { 0 };
        let deadline = Instant::now() + Duration::from_millis(wait_ms);

        loop {
            let mut newest_frame = None;
            while let Ok(frame) = entry.frame_pool.TryGetNextFrame() {
                newest_frame = Some(frame);
            }
            if let Some(frame) = newest_frame {
                if let Ok(content_size) = frame.ContentSize() {
                    if content_size.Width != entry.size.Width
                        || content_size.Height != entry.size.Height
                    {
                        if content_size.Width > 0 && content_size.Height > 0 {
                            entry.size = content_size;
                            let _ = entry.frame_pool.Recreate(
                                &d3d.winrt_device,
                                DirectXPixelFormat::B8G8R8A8UIntNormalized,
                                2,
                                content_size,
                            );
                        }
                    }
                }
                if let Ok(surface) = frame.Surface() {
                    if let Ok(raw) = readback_surface(d3d, &mut entry.staging, &surface) {
                        entry.last_captured_seq = entry.arrived_seq.load(Ordering::Acquire);
                        if let Ok(mut guard) = entry.latest.lock() {
                            *guard = Some(raw.clone());
                        }
                        return Ok(raw);
                    }
                }
            }

            // Static hot read path (no action occurred since last capture)
            if !need_create && !acted_since_capture {
                if let Ok(guard) = entry.latest.lock() {
                    if let Some(cached) = guard.as_ref() {
                        return Ok(cached.clone());
                    }
                }
            }

            if Instant::now() >= deadline {
                break;
            }
            std::thread::sleep(Duration::from_millis(3));
        }

        // Occluded Win32 GDI freshness safeguard:
        // If an action mutated `hwnd` and WGC delivered no new frame within 25ms, probe
        // PrintWindow(PW_RENDERFULLCONTENT) directly so we NEVER return a stale pre-action frame.
        if !need_create && acted_since_capture {
            if let Ok(pw_frame) = capture_print_window(hwnd, "print_window_fresh") {
                if let Ok(mut guard) = entry.latest.lock() {
                    *guard = Some(pw_frame.clone());
                }
                return Ok(pw_frame);
            }
            if let Ok(guard) = entry.latest.lock() {
                if let Some(cached) = guard.as_ref() {
                    return Ok(cached.clone());
                }
            }
        }

        if need_create {
            self.sessions.remove(&hwnd_key);
        }
        Err(AppError::new(
            "WGC_TIMEOUT",
            "WGC frame did not arrive within timeout",
        ))
    }
}

fn init_d3d11() -> AppResult<D3dContext> {
    let feature_levels = [D3D_FEATURE_LEVEL_11_0, D3D_FEATURE_LEVEL_10_0];
    let mut device: Option<ID3D11Device> = None;
    let mut context: Option<ID3D11DeviceContext> = None;

    let hr = unsafe {
        D3D11CreateDevice(
            None,
            D3D_DRIVER_TYPE_HARDWARE,
            windows::Win32::Foundation::HMODULE::default(),
            D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            Some(&feature_levels),
            D3D11_SDK_VERSION,
            Some(&mut device),
            None,
            Some(&mut context),
        )
    };
    if hr.is_err() {
        unsafe {
            D3D11CreateDevice(
                None,
                D3D_DRIVER_TYPE_WARP,
                windows::Win32::Foundation::HMODULE::default(),
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                Some(&feature_levels),
                D3D11_SDK_VERSION,
                Some(&mut device),
                None,
                Some(&mut context),
            )
        }
        .map_err(|e| AppError::new("D3D11_INIT_FAILED", format!("D3D11CreateDevice failed: {e}")))?;
    }

    let device = device.ok_or_else(|| AppError::new("D3D11_INIT_FAILED", "null D3D11 device"))?;
    let context =
        context.ok_or_else(|| AppError::new("D3D11_INIT_FAILED", "null D3D11 context"))?;
    let dxgi_device: IDXGIDevice = device
        .cast()
        .map_err(|e| AppError::new("D3D11_INIT_FAILED", format!("DXGI cast failed: {e}")))?;
    let inspectable = unsafe { CreateDirect3D11DeviceFromDXGIDevice(&dxgi_device) }
        .map_err(|e| AppError::new("D3D11_INIT_FAILED", format!("WinRT D3D wrap failed: {e}")))?;
    let winrt_device: IDirect3DDevice = inspectable
        .cast()
        .map_err(|e| AppError::new("D3D11_INIT_FAILED", format!("IDirect3DDevice cast failed: {e}")))?;

    Ok(D3dContext {
        device,
        context,
        winrt_device,
    })
}

fn create_wgc_session(d3d: &D3dContext, hwnd: HWND) -> AppResult<WgcSessionEntry> {
    let interop = factory::<GraphicsCaptureItem, IGraphicsCaptureItemInterop>()
        .map_err(|e| AppError::new("WGC_INIT_FAILED", format!("WGC interop factory failed: {e}")))?;
    let item: GraphicsCaptureItem = unsafe { interop.CreateForWindow(hwnd) }
        .map_err(|e| AppError::new("WGC_ITEM_FAILED", format!("CreateForWindow failed: {e}")))?;
    let size = item
        .Size()
        .map_err(|e| AppError::new("WGC_ITEM_FAILED", format!("item.Size failed: {e}")))?;
    if size.Width <= 0 || size.Height <= 0 {
        return Err(AppError::new("WGC_EMPTY_SIZE", "window capture size is empty"));
    }

    let frame_pool = Direct3D11CaptureFramePool::CreateFreeThreaded(
        &d3d.winrt_device,
        DirectXPixelFormat::B8G8R8A8UIntNormalized,
        2,
        size,
    )
    .map_err(|e| AppError::new("WGC_POOL_FAILED", format!("CreateFreeThreaded failed: {e}")))?;

    let latest = Arc::new(Mutex::new(None));
    let arrived_seq = Arc::new(AtomicU64::new(0));
    let seq_cb = arrived_seq.clone();
    let token = frame_pool
        .FrameArrived(&TypedEventHandler::<
            Direct3D11CaptureFramePool,
            windows::core::IInspectable,
        >::new(move |_, _| {
            seq_cb.fetch_add(1, Ordering::Release);
            Ok(())
        }))
        .unwrap_or(0);

    let session = frame_pool
        .CreateCaptureSession(&item)
        .map_err(|e| AppError::new("WGC_SESSION_FAILED", format!("CreateCaptureSession failed: {e}")))?;
    let _ = session.SetIsBorderRequired(false);
    let _ = session.SetIsCursorCaptureEnabled(false);
    session
        .StartCapture()
        .map_err(|e| AppError::new("WGC_START_FAILED", format!("StartCapture failed: {e}")))?;

    Ok(WgcSessionEntry {
        _item: item,
        frame_pool,
        _session: session,
        token,
        size,
        latest,
        arrived_seq,
        last_captured_seq: 0,
        staging: None,
    })
}

fn readback_surface(
    d3d: &D3dContext,
    staging_slot: &mut Option<(ID3D11Texture2D, u32, u32)>,
    surface: &windows::Graphics::DirectX::Direct3D11::IDirect3DSurface,
) -> AppResult<RawFrame> {
    let access: IDirect3DDxgiInterfaceAccess = surface
        .cast()
        .map_err(|e| AppError::new("WGC_SURFACE_FAILED", format!("DXGI access cast failed: {e}")))?;
    let src_tex: ID3D11Texture2D = unsafe { access.GetInterface() }
        .map_err(|e| AppError::new("WGC_SURFACE_FAILED", format!("GetInterface failed: {e}")))?;

    let mut desc = D3D11_TEXTURE2D_DESC::default();
    unsafe { src_tex.GetDesc(&mut desc) };
    let w = desc.Width;
    let h = desc.Height;
    if w == 0 || h == 0 {
        return Err(AppError::new("WGC_EMPTY_FRAME", "captured texture has zero size"));
    }

    let recreate_staging = match staging_slot {
        Some((_, sw, sh)) => *sw != w || *sh != h,
        None => true,
    };
    if recreate_staging {
        let staging_desc = D3D11_TEXTURE2D_DESC {
            Width: w,
            Height: h,
            MipLevels: 1,
            ArraySize: 1,
            Format: DXGI_FORMAT_B8G8R8A8_UNORM,
            SampleDesc: DXGI_SAMPLE_DESC {
                Count: 1,
                Quality: 0,
            },
            Usage: D3D11_USAGE_STAGING,
            BindFlags: 0,
            CPUAccessFlags: D3D11_CPU_ACCESS_READ.0 as u32,
            MiscFlags: 0,
        };
        let mut tex: Option<ID3D11Texture2D> = None;
        unsafe { d3d.device.CreateTexture2D(&staging_desc, None, Some(&mut tex)) }
            .map_err(|e| AppError::new("WGC_STAGING_FAILED", format!("CreateTexture2D failed: {e}")))?;
        let tex = tex.ok_or_else(|| AppError::new("WGC_STAGING_FAILED", "null staging texture"))?;
        *staging_slot = Some((tex, w, h));
    }

    let staging_tex = &staging_slot.as_ref().unwrap().0;
    let src_res: ID3D11Resource = src_tex
        .cast()
        .map_err(|e| AppError::new("WGC_READBACK_FAILED", format!("{e}")))?;
    let dst_res: ID3D11Resource = staging_tex
        .cast()
        .map_err(|e| AppError::new("WGC_READBACK_FAILED", format!("{e}")))?;

    unsafe {
        d3d.context.CopyResource(&dst_res, &src_res);
    }

    let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
    unsafe { d3d.context.Map(&dst_res, 0, D3D11_MAP_READ, 0, Some(&mut mapped)) }
        .map_err(|e| AppError::new("WGC_MAP_FAILED", format!("Map staging failed: {e}")))?;

    let row_bytes = (w as usize) * 4;
    let mut bgra = vec![0u8; row_bytes * (h as usize)];
    let pitch = mapped.RowPitch as usize;
    let src_ptr = mapped.pData as *const u8;
    for y in 0..(h as usize) {
        unsafe {
            let src_row = std::slice::from_raw_parts(src_ptr.add(y * pitch), row_bytes);
            let dst_row = &mut bgra[y * row_bytes..(y + 1) * row_bytes];
            dst_row.copy_from_slice(src_row);
        }
    }
    unsafe {
        d3d.context.Unmap(&dst_res, 0);
    }

    let hash = hash_frame_64(&bgra, w, h);
    Ok(RawFrame {
        width: w,
        height: h,
        bgra,
        hash,
        backend: "wgc",
    })
}

fn capture_print_window(hwnd: HWND, backend_name: &'static str) -> AppResult<RawFrame> {
    let mut rect = windows::Win32::Foundation::RECT::default();
    unsafe { GetWindowRect(hwnd, &mut rect) }
        .map_err(|e| AppError::new("CAPTURE_FAILED", format!("GetWindowRect failed: {e}")))?;
    let w = (rect.right - rect.left).max(0) as u32;
    let h = (rect.bottom - rect.top).max(0) as u32;
    if w == 0 || h == 0 {
        return Err(AppError::new(
            "WINDOW_EMPTY",
            "cannot capture a window with zero width or height",
        ));
    }

    let screen_dc = unsafe { GetDC(None) };
    if screen_dc.0.is_null() {
        return Err(AppError::new("CAPTURE_FAILED", "GetDC failed"));
    }
    let mem_dc = unsafe { CreateCompatibleDC(Some(screen_dc)) };
    if mem_dc.0.is_null() {
        unsafe {
            ReleaseDC(None, screen_dc);
        }
        return Err(AppError::new("CAPTURE_FAILED", "CreateCompatibleDC failed"));
    }
    let bmp = unsafe { CreateCompatibleBitmap(screen_dc, w as i32, h as i32) };
    if bmp.0.is_null() {
        unsafe {
            let _ = DeleteDC(mem_dc);
            ReleaseDC(None, screen_dc);
        }
        return Err(AppError::new("CAPTURE_FAILED", "CreateCompatibleBitmap failed"));
    }

    let old_obj = unsafe { SelectObject(mem_dc, bmp.into()) };
    let mut ok =
        unsafe { PrintWindow(hwnd, mem_dc, PRINT_WINDOW_FLAGS(PW_RENDERFULLCONTENT)).as_bool() };
    if !ok {
        ok = unsafe { PrintWindow(hwnd, mem_dc, PRINT_WINDOW_FLAGS(0)).as_bool() };
    }

    let mut bmi = BITMAPINFO {
        bmiHeader: BITMAPINFOHEADER {
            biSize: size_of::<BITMAPINFOHEADER>() as u32,
            biWidth: w as i32,
            biHeight: -(h as i32),
            biPlanes: 1,
            biBitCount: 32,
            biCompression: BI_RGB.0,
            ..Default::default()
        },
        ..Default::default()
    };
    let mut bgra = vec![0u8; (w as usize) * (h as usize) * 4];
    let lines = unsafe {
        GetDIBits(
            mem_dc,
            bmp,
            0,
            h,
            Some(bgra.as_mut_ptr() as *mut core::ffi::c_void),
            &mut bmi,
            DIB_RGB_COLORS,
        )
    };

    unsafe {
        SelectObject(mem_dc, old_obj);
        let _ = DeleteObject(bmp.into());
        let _ = DeleteDC(mem_dc);
        ReleaseDC(None, screen_dc);
    }

    if !ok && lines == 0 {
        return Err(AppError::new("CAPTURE_FAILED", "PrintWindow failed"));
    }

    for px in bgra.chunks_exact_mut(4) {
        px[3] = 255;
    }

    let hash = hash_frame_64(&bgra, w, h);
    Ok(RawFrame {
        width: w,
        height: h,
        bgra,
        hash,
        backend: backend_name,
    })
}

fn capture_desktop_gdi() -> AppResult<RawFrame> {
    let vx = unsafe { GetSystemMetrics(SM_XVIRTUALSCREEN) };
    let vy = unsafe { GetSystemMetrics(SM_YVIRTUALSCREEN) };
    let w = unsafe { GetSystemMetrics(SM_CXVIRTUALSCREEN) }.max(1) as u32;
    let h = unsafe { GetSystemMetrics(SM_CYVIRTUALSCREEN) }.max(1) as u32;

    let screen_dc = unsafe { GetDC(None) };
    if screen_dc.0.is_null() {
        return Err(AppError::new("CAPTURE_FAILED", "GetDC failed"));
    }
    let mem_dc = unsafe { CreateCompatibleDC(Some(screen_dc)) };
    if mem_dc.0.is_null() {
        unsafe {
            ReleaseDC(None, screen_dc);
        }
        return Err(AppError::new("CAPTURE_FAILED", "CreateCompatibleDC failed"));
    }
    let bmp = unsafe { CreateCompatibleBitmap(screen_dc, w as i32, h as i32) };
    if bmp.0.is_null() {
        unsafe {
            let _ = DeleteDC(mem_dc);
            ReleaseDC(None, screen_dc);
        }
        return Err(AppError::new("CAPTURE_FAILED", "CreateCompatibleBitmap failed"));
    }
    let old_obj = unsafe { SelectObject(mem_dc, bmp.into()) };
    let ok = unsafe { BitBlt(mem_dc, 0, 0, w as i32, h as i32, Some(screen_dc), vx, vy, SRCCOPY) };

    let mut bmi = BITMAPINFO {
        bmiHeader: BITMAPINFOHEADER {
            biSize: size_of::<BITMAPINFOHEADER>() as u32,
            biWidth: w as i32,
            biHeight: -(h as i32),
            biPlanes: 1,
            biBitCount: 32,
            biCompression: BI_RGB.0,
            ..Default::default()
        },
        ..Default::default()
    };
    let mut bgra = vec![0u8; (w as usize) * (h as usize) * 4];
    let lines = unsafe {
        GetDIBits(
            mem_dc,
            bmp,
            0,
            h,
            Some(bgra.as_mut_ptr() as *mut core::ffi::c_void),
            &mut bmi,
            DIB_RGB_COLORS,
        )
    };
    unsafe {
        SelectObject(mem_dc, old_obj);
        let _ = DeleteObject(bmp.into());
        let _ = DeleteDC(mem_dc);
        ReleaseDC(None, screen_dc);
    }
    if ok.is_err() && lines == 0 {
        return Err(AppError::new("CAPTURE_FAILED", "desktop BitBlt failed"));
    }
    for px in bgra.chunks_exact_mut(4) {
        px[3] = 255;
    }
    let hash = hash_frame_64(&bgra, w, h);
    Ok(RawFrame {
        width: w,
        height: h,
        bgra,
        hash,
        backend: "desktop_gdi",
    })
}

fn hash_frame_64(bytes: &[u8], w: u32, h: u32) -> u64 {
    let mut hash: u64 = 0xcbf29ce484222325 ^ ((w as u64) << 32) ^ (h as u64);
    const PRIME: u64 = 0x100000001b3;
    let mut chunks = bytes.chunks_exact(8);
    for chunk in &mut chunks {
        let v = u64::from_le_bytes(chunk.try_into().unwrap());
        hash ^= v;
        hash = hash.wrapping_mul(PRIME);
    }
    for &b in chunks.remainder() {
        hash ^= b as u64;
        hash = hash.wrapping_mul(PRIME);
    }
    hash ^= hash >> 33;
    hash = hash.wrapping_mul(0xff51afd7ed558ccd);
    hash ^= hash >> 33;
    hash
}

fn bgra_to_rgb(bgra: &[u8]) -> Vec<u8> {
    let mut rgb = Vec::with_capacity((bgra.len() / 4) * 3);
    for px in bgra.chunks_exact(4) {
        rgb.push(px[2]);
        rgb.push(px[1]);
        rgb.push(px[0]);
    }
    rgb
}

fn resize_bgra_to_rgb(src: &[u8], sw: u32, sh: u32, dw: u32, dh: u32) -> Vec<u8> {
    let sw_u = sw as usize;
    let sh_u = sh as usize;
    let dw_u = dw as usize;
    let dh_u = dh as usize;
    let mut rgb = vec![0u8; dw_u * dh_u * 3];

    if sw_u == dw_u * 2 && sh_u == dh_u * 2 {
        let stride = sw_u * 4;
        for y in 0..dh_u {
            let row0 = &src[(y * 2) * stride..];
            let row1 = &src[(y * 2 + 1) * stride..];
            let dst_row = &mut rgb[y * dw_u * 3..(y + 1) * dw_u * 3];
            for x in 0..dw_u {
                let s = x * 8;
                let d = x * 3;
                let r = (row0[s + 2] as u32
                    + row0[s + 6] as u32
                    + row1[s + 2] as u32
                    + row1[s + 6] as u32)
                    >> 2;
                let g = (row0[s + 1] as u32
                    + row0[s + 5] as u32
                    + row1[s + 1] as u32
                    + row1[s + 5] as u32)
                    >> 2;
                let b = (row0[s] as u32
                    + row0[s + 4] as u32
                    + row1[s] as u32
                    + row1[s + 4] as u32)
                    >> 2;
                dst_row[d] = r as u8;
                dst_row[d + 1] = g as u8;
                dst_row[d + 2] = b as u8;
            }
        }
        return rgb;
    }

    let x_step = (((sw_u as u64) << 8) / (dw_u as u64)).max(1);
    let y_step = (((sh_u as u64) << 8) / (dh_u as u64)).max(1);
    let sw_max = sw_u.saturating_sub(1);
    let sh_max = sh_u.saturating_sub(1);

    let x_coords: Vec<(usize, usize, u32)> = (0..dw_u)
        .map(|x| {
            let gx = (x as u64) * x_step;
            let x0 = ((gx >> 8) as usize).min(sw_max);
            let x1 = (x0 + 1).min(sw_max);
            let fx = (gx & 0xff) as u32;
            (x0 * 4, x1 * 4, fx)
        })
        .collect();

    for y in 0..dh_u {
        let gy = (y as u64) * y_step;
        let y0 = ((gy >> 8) as usize).min(sh_max);
        let y1 = (y0 + 1).min(sh_max);
        let fy = (gy & 0xff) as u32;
        let ify = 256 - fy;
        let row0 = &src[y0 * sw_u * 4..];
        let row1 = &src[y1 * sw_u * 4..];
        let dst_row = &mut rgb[y * dw_u * 3..(y + 1) * dw_u * 3];

        for (x, &(x0_off, x1_off, fx)) in x_coords.iter().enumerate() {
            let ifx = 256 - fx;
            let d = x * 3;
            let r_top = row0[x0_off + 2] as u32 * ifx + row0[x1_off + 2] as u32 * fx;
            let r_bot = row1[x0_off + 2] as u32 * ifx + row1[x1_off + 2] as u32 * fx;
            let g_top = row0[x0_off + 1] as u32 * ifx + row0[x1_off + 1] as u32 * fx;
            let g_bot = row1[x0_off + 1] as u32 * ifx + row1[x1_off + 1] as u32 * fx;
            let b_top = row0[x0_off] as u32 * ifx + row0[x1_off] as u32 * fx;
            let b_bot = row1[x0_off] as u32 * ifx + row1[x1_off] as u32 * fx;
            dst_row[d] = ((r_top * ify + r_bot * fy) >> 16) as u8;
            dst_row[d + 1] = ((g_top * ify + g_bot * fy) >> 16) as u8;
            dst_row[d + 2] = ((b_top * ify + b_bot * fy) >> 16) as u8;
        }
    }
    rgb
}

fn encode_png_rgb(rgb: &[u8], w: u32, h: u32) -> AppResult<Vec<u8>> {
    let mut out = Vec::with_capacity(rgb.len() / 3);
    let encoder = PngEncoder::new_with_quality(
        &mut out,
        CompressionType::Fast,
        PngFilterType::NoFilter,
    );
    encoder
        .write_image(rgb, w, h, ColorType::Rgb8.into())
        .map_err(|e| AppError::new("ENCODE_FAILED", format!("PNG encode failed: {e}")))?;
    Ok(out)
}

fn encode_jpeg_rgb(rgb: &[u8], w: u32, h: u32, quality: u8) -> AppResult<Vec<u8>> {
    let mut out = Vec::with_capacity(rgb.len() / 8);
    let encoder = JpegEncoder::new_with_quality(&mut out, quality);
    encoder
        .write_image(rgb, w, h, ColorType::Rgb8.into())
        .map_err(|e| AppError::new("ENCODE_FAILED", format!("JPEG encode failed: {e}")))?;
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_hash_sensitivity() {
        let mut buf = vec![42u8; 64 * 64 * 4];
        let h1 = hash_frame_64(&buf, 64, 64);
        buf[1234] ^= 1;
        let h2 = hash_frame_64(&buf, 64, 64);
        assert_ne!(h1, h2);
    }

    #[test]
    fn test_resize_and_encode() {
        let buf = vec![128u8; 80 * 40 * 4];
        let rgb2x = resize_bgra_to_rgb(&buf, 80, 40, 40, 20);
        assert_eq!(rgb2x.len(), 40 * 20 * 3);
        let rgb_gen = resize_bgra_to_rgb(&buf, 80, 40, 50, 25);
        assert_eq!(rgb_gen.len(), 50 * 25 * 3);
        let png = encode_png_rgb(&rgb2x, 40, 20).unwrap();
        assert!(png.starts_with(b"\x89PNG"));
        let jpg = encode_jpeg_rgb(&rgb2x, 40, 20, 80).unwrap();
        assert!(jpg.starts_with(&[0xff, 0xd8]));
    }
}
