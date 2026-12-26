use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Debug, Deserialize)]
pub struct RpcRequest {
    pub id: Value,
    pub method: String,
    #[serde(default)]
    pub params: Value,
}

#[derive(Debug, Serialize)]
pub struct RpcSuccess<T: Serialize> {
    pub id: Value,
    pub ok: bool,
    pub result: T,
    pub latency_ms: f64,
    pub audit: AuditRecord,
}

#[derive(Debug, Serialize)]
pub struct RpcError {
    pub id: Value,
    pub ok: bool,
    pub error: RpcErrorBody,
    pub latency_ms: f64,
    pub audit: AuditRecord,
}

#[derive(Debug, Serialize)]
pub struct RpcErrorBody {
    pub code: String,
    pub message: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct AuditRecord {
    pub cursor_before: [i32; 2],
    pub cursor_after: [i32; 2],
    pub fg_before: i64,
    pub fg_after: i64,
    pub fg_before_pid: u32,
    pub fg_after_pid: u32,
    pub target_pid: u32,
    pub clipboard_seq_before: u32,
    pub clipboard_seq_after: u32,
    pub agent_stole_focus: bool,
    pub clipboard_mutated: bool,
    pub interfered: bool,
}

#[derive(Debug)]
pub struct AppError {
    pub code: &'static str,
    pub message: String,
}

impl AppError {
    pub fn new(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }
}

impl std::fmt::Display for AppError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}

pub type AppResult<T> = Result<T, AppError>;

// 1. ping
#[derive(Debug, Serialize)]
pub struct PingResult {
    pub version: &'static str,
    pub dpi_aware: bool,
    pub wgc_available: bool,
    pub uia_ready: bool,
}

// 2. audit_state
#[derive(Debug, Serialize)]
pub struct AuditStateResult {
    pub cursor: [i32; 2],
    pub foreground_hwnd: i64,
    pub clipboard_seq: u32,
}

// 3. list_windows
#[derive(Debug, Default, Deserialize)]
pub struct ListWindowsParams {
    #[serde(default)]
    pub include_hidden: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct WindowInfo {
    pub hwnd: i64,
    pub pid: u32,
    pub title: String,
    pub class_name: String,
    pub process_name: String,
    pub rect: [i32; 4],
    pub dpi: u32,
    pub scale: f64,
    pub visible: bool,
    pub minimized: bool,
    pub elevated: bool,
}

#[derive(Debug, Serialize)]
pub struct ListWindowsResult {
    pub windows: Vec<WindowInfo>,
}

// 4. spawn_background / launch_app
fn default_spawn_timeout() -> u64 {
    5000
}
fn default_true() -> bool {
    true
}

#[derive(Debug, Deserialize)]
pub struct SpawnBackgroundParams {
    pub exe: String,
    #[serde(default)]
    pub args: Vec<String>,
    #[serde(default)]
    pub cwd: Option<String>,
    #[serde(default = "default_spawn_timeout")]
    pub timeout_ms: u64,
    #[serde(default)]
    pub x: Option<i32>,
    #[serde(default)]
    pub y: Option<i32>,
    #[serde(default)]
    pub width: Option<i32>,
    #[serde(default)]
    pub height: Option<i32>,
    #[serde(default = "default_true")]
    pub send_to_back: bool,
}

#[derive(Debug, Serialize)]
pub struct SpawnBackgroundResult {
    pub pid: u32,
    pub hwnd: i64,
    pub rect: [i32; 4],
}

// 5. capture_window
fn default_format() -> String {
    "png".to_string()
}
fn default_quality() -> u8 {
    80
}
fn default_max_width() -> u32 {
    1280
}

#[derive(Debug, Deserialize)]
pub struct CaptureWindowParams {
    pub hwnd: i64,
    #[serde(default = "default_format")]
    pub format: String,
    #[serde(default = "default_quality")]
    pub quality: u8,
    #[serde(default = "default_max_width")]
    pub max_width: u32,
    #[serde(default = "default_true")]
    pub prefer_wgc: bool,
}

#[derive(Debug, Serialize)]
pub struct CaptureWindowResult {
    pub hwnd: i64,
    pub width: u32,
    pub height: u32,
    pub orig_width: u32,
    pub orig_height: u32,
    pub scale_x: f64,
    pub scale_y: f64,
    pub dpi: u32,
    pub backend: String,
    pub frame_hash: String,
    pub changed: bool,
    pub image_b64: String,
    pub capture_ms: f64,
}

// 6. uia_tree
fn default_max_depth() -> usize {
    8
}
fn default_max_elements() -> usize {
    300
}
fn default_uia_timeout_ms() -> u64 {
    1000
}

#[derive(Debug, Deserialize)]
pub struct UiaTreeParams {
    pub hwnd: i64,
    #[serde(default = "default_max_depth")]
    pub max_depth: usize,
    #[serde(default = "default_max_elements")]
    pub max_elements: usize,
    #[serde(default = "default_true")]
    pub interactive_only: bool,
    #[serde(default = "default_uia_timeout_ms")]
    pub timeout_ms: u64,
    #[serde(default)]
    pub query: Option<String>,
    #[serde(default = "default_true")]
    pub include_observations: bool,
    #[serde(default = "default_true")]
    pub prefer_fast_win32: bool,
    #[serde(default)]
    pub use_cache: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct UiaElementInfo {
    pub ref_id: String,
    pub runtime_id: Vec<i32>,
    pub name: String,
    pub automation_id: String,
    pub control_type: String,
    pub class_name: String,
    pub rect: [i32; 4],
    pub window_rel_rect: [i32; 4],
    pub enabled: bool,
    pub offscreen: bool,
    pub value: Option<String>,
    pub toggle_state: Option<String>,
    pub patterns: Vec<String>,
    pub depth: usize,
    pub index: usize,
    pub parent_index: Option<usize>,
    pub is_password: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct UiaTreeResult {
    pub hwnd: i64,
    pub elements: Vec<UiaElementInfo>,
    pub observations: Vec<UiaElementInfo>,
    pub truncated: bool,
    pub truncation_reason: Option<String>,
    pub elements_complete: bool,
    pub total_element_count: usize,
    pub returned_element_count: usize,
    pub nodes_visited: usize,
    pub tree_ms: f64,
    pub tree_source: String,
}

// 7. uia_act
fn default_scroll_axis() -> String {
    "vertical".to_string()
}

#[derive(Debug, Deserialize)]
pub struct UiaActParams {
    #[allow(dead_code)]
    pub hwnd: i64,
    pub ref_id: String,
    pub action: String,
    #[serde(default)]
    pub value: Option<String>,
    #[serde(default)]
    pub scroll_amount: Option<String>,
    #[serde(default = "default_scroll_axis")]
    pub scroll_axis: String,
    #[allow(dead_code)]
    #[serde(default)]
    pub restore_focus_if_stolen: bool,
}

#[derive(Debug, Serialize)]
pub struct UiaActResult {
    pub acted: bool,
    pub pattern_used: String,
    pub new_value: Option<String>,
    pub new_toggle_state: Option<String>,
}

// 8. bg_input
fn default_coord_space() -> String {
    "window".to_string()
}
fn default_delivery_mode() -> String {
    "background".to_string()
}

#[derive(Debug, Deserialize)]
pub struct BgInputParams {
    pub hwnd: i64,
    pub action: String,
    #[serde(default)]
    pub x: Option<i32>,
    #[serde(default)]
    pub y: Option<i32>,
    #[serde(default)]
    pub to_x: Option<i32>,
    #[serde(default)]
    pub to_y: Option<i32>,
    #[serde(default)]
    pub steps: Option<u32>,
    #[serde(default)]
    pub step_delay_ms: Option<u64>,
    #[serde(default)]
    pub points: Option<Vec<[i32; 2]>>,
    #[serde(default)]
    pub target_class: Option<String>,
    #[serde(default)]
    pub text: Option<String>,
    #[serde(default)]
    pub key: Option<String>,
    #[serde(default)]
    pub modifiers: Vec<String>,
    #[serde(default)]
    pub delta: Option<i32>,
    #[serde(default = "default_coord_space")]
    pub coord_space: String,
    #[serde(default = "default_delivery_mode")]
    pub delivery_mode: String,
    #[serde(default)]
    pub allow_foreground: bool,
    #[serde(default = "default_true")]
    pub uia_hit_test: bool,
    #[serde(default)]
    pub force_post_message: bool,
}

#[derive(Debug, Serialize)]
pub struct BgInputResult {
    pub target_hwnd: i64,
    pub client_xy: [i32; 2],
    pub messages_sent: u32,
    pub delivery_used: String,
    pub pattern_used: Option<String>,
    pub human_preempted: bool,
}

// 9. wait_visual_settle
fn default_settle_timeout() -> u64 {
    1500
}
fn default_settle_ms() -> u64 {
    120
}
fn default_poll_ms() -> u64 {
    25
}

#[derive(Debug, Deserialize)]
pub struct WaitVisualSettleParams {
    pub hwnd: i64,
    #[serde(default)]
    pub prev_hash: Option<String>,
    #[serde(default = "default_settle_timeout")]
    pub timeout_ms: u64,
    #[serde(default = "default_settle_ms")]
    pub settle_ms: u64,
    #[serde(default = "default_poll_ms")]
    pub poll_ms: u64,
}

#[derive(Debug, Serialize)]
pub struct WaitVisualSettleResult {
    pub settled: bool,
    pub changed: bool,
    pub frame_hash: String,
    pub elapsed_ms: f64,
}

// 10. uia_hit_test
#[derive(Debug, Deserialize)]
pub struct UiaHitTestParams {
    pub hwnd: i64,
    pub x: i32,
    pub y: i32,
    #[serde(default = "default_coord_space")]
    pub coord_space: String,
    #[serde(default)]
    pub invoke_if_supported: bool,
}

#[derive(Debug, Serialize)]
pub struct UiaHitTestResult {
    pub found: bool,
    pub invoked: bool,
    pub pattern_used: Option<String>,
    pub element: Option<UiaElementInfo>,
}

// 11. detect_bg_capability
#[derive(Debug, Deserialize)]
pub struct DetectBgCapabilityParams {
    pub hwnd: i64,
    #[serde(default)]
    pub x: Option<i32>,
    #[serde(default)]
    pub y: Option<i32>,
    #[serde(default = "default_coord_space")]
    pub coord_space: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct DetectBgCapabilityResult {
    pub hwnd: i64,
    pub child_hwnd: i64,
    pub root_class: String,
    pub child_class: String,
    pub elevated: bool,
    pub background_supported: bool,
    pub reason: String,
    pub recommended_route: String,
}

// 12. set_window_frame
#[derive(Debug, Deserialize)]
pub struct SetWindowFrameParams {
    pub hwnd: i64,
    #[serde(default)]
    pub x: Option<i32>,
    #[serde(default)]
    pub y: Option<i32>,
    #[serde(default)]
    pub width: Option<i32>,
    #[serde(default)]
    pub height: Option<i32>,
}

#[derive(Debug, Serialize)]
pub struct SetWindowFrameResult {
    pub hwnd: i64,
    pub requested: [i32; 4],
    pub actual: [i32; 4],
    pub matched: bool,
}

// 13. kill_app
#[derive(Debug, Deserialize)]
pub struct KillAppParams {
    #[serde(default)]
    pub pid: Option<u32>,
    #[serde(default)]
    pub hwnd: Option<i64>,
    #[serde(default)]
    pub force: bool,
}

#[derive(Debug, Serialize)]
pub struct KillAppResult {
    pub pid: u32,
    pub closed: bool,
    pub method: String,
}

// 14. get_screen_size
#[derive(Debug, Serialize)]
pub struct GetScreenSizeResult {
    pub width: i32,
    pub height: i32,
    pub virtual_x: i32,
    pub virtual_y: i32,
    pub virtual_width: i32,
    pub virtual_height: i32,
    pub dpi: u32,
    pub scale: f64,
}

// 15. capture_desktop
fn default_desktop_max_width() -> u32 {
    1920
}

#[derive(Debug, Deserialize)]
pub struct CaptureDesktopParams {
    #[serde(default = "default_format")]
    pub format: String,
    #[serde(default = "default_quality")]
    pub quality: u8,
    #[serde(default = "default_desktop_max_width")]
    pub max_width: u32,
}

#[derive(Debug, Serialize)]
pub struct CaptureDesktopResult {
    pub width: u32,
    pub height: u32,
    pub orig_width: u32,
    pub orig_height: u32,
    pub scale_x: f64,
    pub scale_y: f64,
    pub frame_hash: String,
    pub image_b64: String,
    pub capture_ms: f64,
}

// 16. zoom_region
fn default_zoom_padding() -> f64 {
    0.20
}

#[derive(Debug, Deserialize)]
pub struct ZoomRegionParams {
    pub hwnd: i64,
    pub x1: i32,
    pub y1: i32,
    pub x2: i32,
    pub y2: i32,
    #[serde(default = "default_zoom_padding")]
    pub padding: f64,
    #[serde(default = "default_format")]
    pub format: String,
    #[serde(default = "default_quality")]
    pub quality: u8,
}

#[derive(Debug, Serialize)]
pub struct ZoomRegionResult {
    pub hwnd: i64,
    pub crop_rect_orig: [i32; 4],
    pub width: u32,
    pub height: u32,
    pub orig_width: u32,
    pub orig_height: u32,
    pub image_b64: String,
    pub capture_ms: f64,
}

// 17. debug_window_info
#[derive(Debug, Default, Deserialize)]
pub struct DebugWindowInfoParams {
    #[serde(default)]
    pub hwnd: Option<i64>,
    #[serde(default)]
    pub pid: Option<u32>,
}

#[derive(Debug, Serialize)]
pub struct ChildWindowInfo {
    pub hwnd: i64,
    pub class_name: String,
    pub title: String,
    pub rect: [i32; 4],
    pub visible: bool,
    pub enabled: bool,
}

#[derive(Debug, Serialize)]
pub struct DebugWindowInfoResult {
    pub hwnd: i64,
    pub pid: u32,
    pub title: String,
    pub class_name: String,
    pub process_name: String,
    pub process_path: String,
    pub rect: [i32; 4],
    pub extended_rect: [i32; 4],
    pub dpi: u32,
    pub scale: f64,
    pub visible: bool,
    pub minimized: bool,
    pub elevated: bool,
    pub children: Vec<ChildWindowInfo>,
    pub bg_capability: DetectBgCapabilityResult,
}

// 18. clipboard_read / clipboard_write (explicit user-requested tools only)
#[derive(Debug, Default, Deserialize)]
pub struct ClipboardReadParams {
    #[serde(default)]
    pub include_text: bool,
}

#[derive(Debug, Serialize)]
pub struct ClipboardReadResult {
    pub sequence: u32,
    pub formats: Vec<String>,
    pub has_text: bool,
    pub text: Option<String>,
}

#[derive(Debug, Deserialize)]
pub struct ClipboardWriteParams {
    pub text: String,
}

#[derive(Debug, Serialize)]
pub struct ClipboardWriteResult {
    pub written: bool,
    pub sequence: u32,
    pub length: usize,
}

// 19. ocr_window (Windows 11 WinRT OCR)
fn default_ocr_lang() -> String {
    "auto".to_string()
}

#[derive(Debug, Deserialize)]
pub struct OcrWindowParams {
    pub hwnd: i64,
    #[serde(default)]
    pub region: Option<[i32; 4]>,
    #[serde(default = "default_ocr_lang")]
    pub lang: String,
    #[serde(default = "default_true")]
    pub prefer_wgc: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct OcrWord {
    pub text: String,
    pub rect: [i32; 4],
    pub window_rel_rect: [i32; 4],
}

#[derive(Debug, Clone, Serialize)]
pub struct OcrLine {
    pub text: String,
    pub rect: [i32; 4],
    pub window_rel_rect: [i32; 4],
    pub words: Vec<OcrWord>,
}

#[derive(Debug, Serialize)]
pub struct OcrWindowResult {
    pub hwnd: i64,
    pub language: String,
    pub text: String,
    pub lines: Vec<OcrLine>,
    pub word_count: usize,
    pub capture_backend: String,
    pub ocr_ms: f64,
}
