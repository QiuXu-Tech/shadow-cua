use crate::bg_input::to_screen;
use crate::protocol::{
    AppError, AppResult, UiaActParams, UiaActResult, UiaElementInfo, UiaHitTestParams,
    UiaHitTestResult, UiaTreeParams, UiaTreeResult,
};
use crate::window_mgr::{get_window_rect, hwnd_from_i64};
use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};
use windows::core::BSTR;
use windows::Win32::Foundation::{HWND, POINT};
use windows::Win32::System::Com::{
    CoCreateInstance, CoInitializeEx, CoUninitialize, CLSCTX_INPROC_SERVER, COINIT_MULTITHREADED,
    SAFEARRAY,
};
use windows::Win32::System::Ole::{
    SafeArrayAccessData, SafeArrayDestroy, SafeArrayGetLBound, SafeArrayGetUBound,
    SafeArrayUnaccessData,
};
use windows::Win32::System::Variant::{VARIANT, VT_ARRAY, VT_BOOL, VT_BSTR, VT_I4};
use windows::Win32::UI::Accessibility::{
    CUIAutomation, IUIAutomation, IUIAutomationCacheRequest, IUIAutomationElement,
    IUIAutomationExpandCollapsePattern, IUIAutomationInvokePattern, IUIAutomationRangeValuePattern,
    IUIAutomationScrollPattern, IUIAutomationSelectionItemPattern, IUIAutomationTogglePattern,
    IUIAutomationTreeWalker, IUIAutomationValuePattern, ScrollAmount, ScrollAmount_LargeDecrement,
    ScrollAmount_LargeIncrement, ScrollAmount_NoAmount, ScrollAmount_SmallDecrement,
    ScrollAmount_SmallIncrement, ToggleState, ToggleState_Indeterminate, ToggleState_Off,
    ToggleState_On, TreeScope, TreeScope_Element, TreeScope_Subtree, UIA_AutomationIdPropertyId,
    UIA_BoundingRectanglePropertyId, UIA_ButtonControlTypeId, UIA_CheckBoxControlTypeId,
    UIA_ClassNamePropertyId, UIA_ComboBoxControlTypeId, UIA_ControlTypePropertyId,
    UIA_CustomControlTypeId, UIA_DataGridControlTypeId, UIA_DataItemControlTypeId,
    UIA_DocumentControlTypeId, UIA_EditControlTypeId, UIA_ExpandCollapsePatternId,
    UIA_GroupControlTypeId, UIA_HeaderControlTypeId, UIA_HeaderItemControlTypeId,
    UIA_HyperlinkControlTypeId, UIA_ImageControlTypeId, UIA_InvokePatternId,
    UIA_IsEnabledPropertyId, UIA_IsExpandCollapsePatternAvailablePropertyId,
    UIA_IsInvokePatternAvailablePropertyId, UIA_IsOffscreenPropertyId, UIA_IsPasswordPropertyId,
    UIA_IsRangeValuePatternAvailablePropertyId, UIA_IsScrollPatternAvailablePropertyId,
    UIA_IsSelectionItemPatternAvailablePropertyId, UIA_IsTextPatternAvailablePropertyId,
    UIA_IsTogglePatternAvailablePropertyId, UIA_IsValuePatternAvailablePropertyId,
    UIA_ListControlTypeId, UIA_ListItemControlTypeId, UIA_MenuBarControlTypeId,
    UIA_MenuControlTypeId, UIA_MenuItemControlTypeId, UIA_NamePropertyId, UIA_PaneControlTypeId,
    UIA_ProgressBarControlTypeId, UIA_RadioButtonControlTypeId, UIA_RangeValuePatternId,
    UIA_RuntimeIdPropertyId, UIA_ScrollBarControlTypeId, UIA_ScrollPatternId,
    UIA_SelectionItemPatternId, UIA_SeparatorControlTypeId, UIA_SliderControlTypeId,
    UIA_SpinnerControlTypeId, UIA_SplitButtonControlTypeId, UIA_StatusBarControlTypeId,
    UIA_TabControlTypeId, UIA_TabItemControlTypeId, UIA_TableControlTypeId, UIA_TextControlTypeId,
    UIA_ThumbControlTypeId, UIA_TitleBarControlTypeId, UIA_TogglePatternId,
    UIA_ToggleToggleStatePropertyId, UIA_ToolBarControlTypeId, UIA_ToolTipControlTypeId,
    UIA_TreeControlTypeId, UIA_TreeItemControlTypeId, UIA_ValuePatternId,
    UIA_ValueValuePropertyId, UIA_WindowControlTypeId, UIA_CONTROLTYPE_ID,
};
use windows::Win32::UI::WindowsAndMessaging::GetWindowThreadProcessId;

enum UiaCommand {
    Tree {
        params: UiaTreeParams,
        reply: mpsc::Sender<AppResult<UiaTreeResult>>,
    },
    Act {
        params: UiaActParams,
        reply: mpsc::Sender<AppResult<UiaActResult>>,
    },
    HitTest {
        params: UiaHitTestParams,
        reply: mpsc::Sender<AppResult<UiaHitTestResult>>,
    },
}

pub struct UiaWorker {
    tx: Option<mpsc::Sender<UiaCommand>>,
    ready: bool,
}

impl UiaWorker {
    pub fn start() -> Self {
        let (tx, rx) = mpsc::channel::<UiaCommand>();
        let (ready_tx, ready_rx) = mpsc::channel::<bool>();

        thread::Builder::new()
            .name("shadow-uia-mta".to_string())
            .spawn(move || {
                let hr = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
                if hr.is_err() {
                    eprintln!("[shadow-native] UIA CoInitializeEx failed: {hr:?}");
                    let _ = ready_tx.send(false);
                    return;
                }
                let uia: Result<IUIAutomation, _> =
                    unsafe { CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER) };
                let uia = match uia {
                    Ok(u) => u,
                    Err(e) => {
                        eprintln!("[shadow-native] CoCreateInstance(CUIAutomation) failed: {e}");
                        let _ = ready_tx.send(false);
                        unsafe { CoUninitialize() };
                        return;
                    }
                };
                // Single-pass cache request covering both element and its immediate children
                let cache_req_tree = match build_cache_request(&uia, true) {
                    Ok(c) => c,
                    Err(e) => {
                        eprintln!("[shadow-native] build_cache_request(tree) failed: {}", e.message);
                        let _ = ready_tx.send(false);
                        unsafe { CoUninitialize() };
                        return;
                    }
                };
                let cache_req_elem = match build_cache_request(&uia, false) {
                    Ok(c) => c,
                    Err(e) => {
                        eprintln!("[shadow-native] build_cache_request(elem) failed: {}", e.message);
                        let _ = ready_tx.send(false);
                        unsafe { CoUninitialize() };
                        return;
                    }
                };
                // ControlViewWalker skips 3x-5x redundant RawView wrapper nodes
                let walker = match unsafe { uia.ControlViewWalker() } {
                    Ok(w) => w,
                    Err(e) => {
                        eprintln!("[shadow-native] ControlViewWalker failed: {e}");
                        let _ = ready_tx.send(false);
                        unsafe { CoUninitialize() };
                        return;
                    }
                };

                let _ = ready_tx.send(true);
                let mut ref_cache: HashMap<String, IUIAutomationElement> = HashMap::new();
                let mut hwnd_refs: HashMap<i64, Vec<String>> = HashMap::new();
                let mut next_id: u64 = 1;

                while let Ok(cmd) = rx.recv() {
                    match cmd {
                        UiaCommand::Tree { params, reply } => {
                            let res = collect_tree(
                                &uia,
                                &cache_req_tree,
                                &walker,
                                &mut ref_cache,
                                &mut hwnd_refs,
                                &mut next_id,
                                params,
                            );
                            let _ = reply.send(res);
                        }
                        UiaCommand::Act { params, reply } => {
                            let res = perform_action(&ref_cache, params);
                            let _ = reply.send(res);
                        }
                        UiaCommand::HitTest { params, reply } => {
                            let res = hit_test(
                                &uia,
                                &cache_req_elem,
                                &mut ref_cache,
                                &mut next_id,
                                params,
                            );
                            let _ = reply.send(res);
                        }
                    }
                }

                drop(ref_cache);
                drop(walker);
                drop(cache_req_tree);
                drop(cache_req_elem);
                drop(uia);
                unsafe { CoUninitialize() };
            })
            .ok();

        let ready = ready_rx.recv().unwrap_or(false);
        Self {
            tx: if ready { Some(tx) } else { None },
            ready,
        }
    }

    pub fn is_ready(&self) -> bool {
        self.ready
    }

    pub fn uia_tree(&self, params: UiaTreeParams) -> AppResult<UiaTreeResult> {
        let tx = self
            .tx
            .as_ref()
            .ok_or_else(|| AppError::new("UIA_UNAVAILABLE", "UIA worker is not ready"))?;
        let (reply_tx, reply_rx) = mpsc::channel();
        tx.send(UiaCommand::Tree {
            params,
            reply: reply_tx,
        })
        .map_err(|_| AppError::new("UIA_CHANNEL_CLOSED", "UIA worker stopped"))?;
        reply_rx
            .recv()
            .map_err(|_| AppError::new("UIA_CHANNEL_CLOSED", "UIA worker did not reply"))?
    }

    pub fn uia_act(&self, params: UiaActParams) -> AppResult<UiaActResult> {
        let tx = self
            .tx
            .as_ref()
            .ok_or_else(|| AppError::new("UIA_UNAVAILABLE", "UIA worker is not ready"))?;
        let (reply_tx, reply_rx) = mpsc::channel();
        tx.send(UiaCommand::Act {
            params,
            reply: reply_tx,
        })
        .map_err(|_| AppError::new("UIA_CHANNEL_CLOSED", "UIA worker stopped"))?;
        reply_rx
            .recv()
            .map_err(|_| AppError::new("UIA_CHANNEL_CLOSED", "UIA worker did not reply"))?
    }

    pub fn uia_hit_test(&self, params: UiaHitTestParams) -> AppResult<UiaHitTestResult> {
        let tx = self
            .tx
            .as_ref()
            .ok_or_else(|| AppError::new("UIA_UNAVAILABLE", "UIA worker is not ready"))?;
        let (reply_tx, reply_rx) = mpsc::channel();
        tx.send(UiaCommand::HitTest {
            params,
            reply: reply_tx,
        })
        .map_err(|_| AppError::new("UIA_CHANNEL_CLOSED", "UIA worker stopped"))?;
        reply_rx
            .recv()
            .map_err(|_| AppError::new("UIA_CHANNEL_CLOSED", "UIA worker did not reply"))?
    }
}

fn build_cache_request(
    uia: &IUIAutomation,
    include_children: bool,
) -> AppResult<IUIAutomationCacheRequest> {
    let req = unsafe { uia.CreateCacheRequest() }
        .map_err(|e| AppError::new("UIA_CACHE_FAILED", format!("{e}")))?;
    unsafe {
        let scope = if include_children {
            TreeScope(TreeScope_Element.0 | TreeScope_Subtree.0)
        } else {
            TreeScope_Element
        };
        let _ = req.SetTreeScope(scope);
        if include_children {
            if let Ok(cond) = uia.ControlViewCondition() {
                let _ = req.SetTreeFilter(&cond);
            }
        }
        for prop in [
            UIA_NamePropertyId,
            UIA_AutomationIdPropertyId,
            UIA_ControlTypePropertyId,
            UIA_ClassNamePropertyId,
            UIA_BoundingRectanglePropertyId,
            UIA_IsEnabledPropertyId,
            UIA_IsOffscreenPropertyId,
            UIA_IsPasswordPropertyId,
            UIA_RuntimeIdPropertyId,
            UIA_ValueValuePropertyId,
            UIA_ToggleToggleStatePropertyId,
            UIA_IsInvokePatternAvailablePropertyId,
            UIA_IsValuePatternAvailablePropertyId,
            UIA_IsTogglePatternAvailablePropertyId,
            UIA_IsSelectionItemPatternAvailablePropertyId,
            UIA_IsExpandCollapsePatternAvailablePropertyId,
            UIA_IsScrollPatternAvailablePropertyId,
            UIA_IsRangeValuePatternAvailablePropertyId,
            UIA_IsTextPatternAvailablePropertyId,
        ] {
            let _ = req.AddProperty(prop);
        }
    }
    Ok(req)
}

fn variant_bool(v: &VARIANT) -> bool {
    unsafe {
        let inner = &v.Anonymous.Anonymous;
        if inner.vt == VT_BOOL {
            inner.Anonymous.boolVal.as_bool()
        } else {
            false
        }
    }
}

fn variant_string(v: &VARIANT) -> Option<String> {
    unsafe {
        let inner = &v.Anonymous.Anonymous;
        if inner.vt == VT_BSTR {
            Some(inner.Anonymous.bstrVal.to_string())
        } else {
            None
        }
    }
}

fn variant_i32(v: &VARIANT) -> Option<i32> {
    unsafe {
        let inner = &v.Anonymous.Anonymous;
        if inner.vt == VT_I4 {
            Some(inner.Anonymous.lVal)
        } else {
            None
        }
    }
}

fn variant_i32_array(v: &VARIANT) -> Vec<i32> {
    let mut out = Vec::new();
    unsafe {
        let inner = &v.Anonymous.Anonymous;
        if (inner.vt.0 & (VT_ARRAY.0 | VT_I4.0)) == (VT_ARRAY.0 | VT_I4.0) {
            let sa: *mut SAFEARRAY = inner.Anonymous.parray;
            if !sa.is_null() {
                if let (Ok(lb), Ok(ub)) = (SafeArrayGetLBound(sa, 1), SafeArrayGetUBound(sa, 1)) {
                    if ub >= lb {
                        let mut data_ptr: *mut core::ffi::c_void = std::ptr::null_mut();
                        if SafeArrayAccessData(sa, &mut data_ptr).is_ok() && !data_ptr.is_null() {
                            let count = (ub - lb + 1) as usize;
                            let slice = std::slice::from_raw_parts(data_ptr as *const i32, count);
                            out.extend_from_slice(slice);
                            let _ = SafeArrayUnaccessData(sa);
                        }
                    }
                }
            }
        }
    }
    out
}

fn toggle_state_str(state: i32) -> &'static str {
    if state == ToggleState_On.0 {
        "on"
    } else if state == ToggleState_Off.0 {
        "off"
    } else if state == ToggleState_Indeterminate.0 {
        "indeterminate"
    } else {
        "unknown"
    }
}

fn read_cached_runtime_id(elem: &IUIAutomationElement) -> Vec<i32> {
    if let Ok(v) = unsafe { elem.GetCachedPropertyValue(UIA_RuntimeIdPropertyId) } {
        let arr = variant_i32_array(&v);
        if !arr.is_empty() {
            return arr;
        }
    }
    let sa: *mut SAFEARRAY = match unsafe { elem.GetRuntimeId() } {
        Ok(p) if !p.is_null() => p,
        _ => return Vec::new(),
    };
    let mut out = Vec::new();
    unsafe {
        if let (Ok(lb), Ok(ub)) = (SafeArrayGetLBound(sa, 1), SafeArrayGetUBound(sa, 1)) {
            if ub >= lb {
                let mut data_ptr: *mut core::ffi::c_void = std::ptr::null_mut();
                if SafeArrayAccessData(sa, &mut data_ptr).is_ok() && !data_ptr.is_null() {
                    let count = (ub - lb + 1) as usize;
                    let slice = std::slice::from_raw_parts(data_ptr as *const i32, count);
                    out.extend_from_slice(slice);
                    let _ = SafeArrayUnaccessData(sa);
                }
            }
        }
        let _ = SafeArrayDestroy(sa);
    }
    out
}

#[allow(non_upper_case_globals)]
fn control_type_name(ct: UIA_CONTROLTYPE_ID) -> &'static str {
    match ct {
        UIA_ButtonControlTypeId => "Button",
        UIA_CheckBoxControlTypeId => "CheckBox",
        UIA_ComboBoxControlTypeId => "ComboBox",
        UIA_CustomControlTypeId => "Custom",
        UIA_DataGridControlTypeId => "DataGrid",
        UIA_DataItemControlTypeId => "DataItem",
        UIA_DocumentControlTypeId => "Document",
        UIA_EditControlTypeId => "Edit",
        UIA_GroupControlTypeId => "Group",
        UIA_HeaderControlTypeId => "Header",
        UIA_HeaderItemControlTypeId => "HeaderItem",
        UIA_HyperlinkControlTypeId => "Hyperlink",
        UIA_ImageControlTypeId => "Image",
        UIA_ListControlTypeId => "List",
        UIA_ListItemControlTypeId => "ListItem",
        UIA_MenuBarControlTypeId => "MenuBar",
        UIA_MenuControlTypeId => "Menu",
        UIA_MenuItemControlTypeId => "MenuItem",
        UIA_PaneControlTypeId => "Pane",
        UIA_ProgressBarControlTypeId => "ProgressBar",
        UIA_RadioButtonControlTypeId => "RadioButton",
        UIA_ScrollBarControlTypeId => "ScrollBar",
        UIA_SeparatorControlTypeId => "Separator",
        UIA_SliderControlTypeId => "Slider",
        UIA_SpinnerControlTypeId => "Spinner",
        UIA_SplitButtonControlTypeId => "SplitButton",
        UIA_StatusBarControlTypeId => "StatusBar",
        UIA_TabControlTypeId => "Tab",
        UIA_TabItemControlTypeId => "TabItem",
        UIA_TableControlTypeId => "Table",
        UIA_TextControlTypeId => "Text",
        UIA_ThumbControlTypeId => "Thumb",
        UIA_TitleBarControlTypeId => "TitleBar",
        UIA_ToolBarControlTypeId => "ToolBar",
        UIA_ToolTipControlTypeId => "ToolTip",
        UIA_TreeControlTypeId => "Tree",
        UIA_TreeItemControlTypeId => "TreeItem",
        UIA_WindowControlTypeId => "Window",
        _ => "Unknown",
    }
}

#[allow(non_upper_case_globals)]
fn is_interactive_control_type(ct: UIA_CONTROLTYPE_ID) -> bool {
    matches!(
        ct,
        UIA_ButtonControlTypeId
            | UIA_CheckBoxControlTypeId
            | UIA_ComboBoxControlTypeId
            | UIA_DataItemControlTypeId
            | UIA_DocumentControlTypeId
            | UIA_EditControlTypeId
            | UIA_HyperlinkControlTypeId
            | UIA_ListItemControlTypeId
            | UIA_MenuItemControlTypeId
            | UIA_RadioButtonControlTypeId
            | UIA_ScrollBarControlTypeId
            | UIA_SliderControlTypeId
            | UIA_SpinnerControlTypeId
            | UIA_SplitButtonControlTypeId
            | UIA_TabItemControlTypeId
            | UIA_TreeItemControlTypeId
    )
}

#[allow(non_upper_case_globals)]
fn is_observation_control_type(ct: UIA_CONTROLTYPE_ID) -> bool {
    matches!(
        ct,
        UIA_TextControlTypeId | UIA_StatusBarControlTypeId | UIA_TitleBarControlTypeId
    )
}

fn read_element_info(
    elem: &IUIAutomationElement,
    hwnd_key: i64,
    win_rect: [i32; 4],
    next_id: &mut u64,
    depth: usize,
    index: usize,
    parent_index: Option<usize>,
    patterns: Vec<String>,
    ct: UIA_CONTROLTYPE_ID,
) -> UiaElementInfo {
    let name = unsafe { elem.CachedName() }
        .map(|b| b.to_string())
        .unwrap_or_default();
    let automation_id = unsafe { elem.CachedAutomationId() }
        .map(|b| b.to_string())
        .unwrap_or_default();
    let class_name = unsafe { elem.CachedClassName() }
        .map(|b| b.to_string())
        .unwrap_or_default();
    let enabled = unsafe { elem.CachedIsEnabled() }
        .map(|b| b.as_bool())
        .unwrap_or(true);
    let offscreen = unsafe { elem.CachedIsOffscreen() }
        .map(|b| b.as_bool())
        .unwrap_or(false);
    let is_password = unsafe { elem.GetCachedPropertyValue(UIA_IsPasswordPropertyId) }
        .map(|v| variant_bool(&v))
        .unwrap_or(false);
    let rc = unsafe { elem.CachedBoundingRectangle() }.unwrap_or_default();
    let rect = [rc.left, rc.top, rc.right, rc.bottom];
    let window_rel_rect = [
        rc.left - win_rect[0],
        rc.top - win_rect[1],
        (rc.right - rc.left).max(0),
        (rc.bottom - rc.top).max(0),
    ];

    let value = if patterns.iter().any(|p| p == "value") {
        unsafe { elem.GetCachedPropertyValue(UIA_ValueValuePropertyId) }
            .ok()
            .and_then(|v| variant_string(&v))
    } else {
        None
    };
    let toggle_state = if patterns.iter().any(|p| p == "toggle") {
        unsafe { elem.GetCachedPropertyValue(UIA_ToggleToggleStatePropertyId) }
            .ok()
            .and_then(|v| variant_i32(&v))
            .map(|s| toggle_state_str(s).to_string())
    } else {
        None
    };

    let runtime_id = read_cached_runtime_id(elem);
    let ref_id = format!("uia:{hwnd_key:x}:{}", *next_id);
    *next_id += 1;

    UiaElementInfo {
        ref_id,
        runtime_id,
        name,
        automation_id,
        control_type: control_type_name(ct).to_string(),
        class_name,
        rect,
        window_rel_rect,
        enabled,
        offscreen,
        value,
        toggle_state,
        patterns,
        depth,
        index,
        parent_index,
        is_password,
    }
}

fn read_patterns(elem: &IUIAutomationElement) -> Vec<String> {
    let mut patterns = Vec::with_capacity(4);
    for (prop, label) in [
        (UIA_IsInvokePatternAvailablePropertyId, "invoke"),
        (UIA_IsValuePatternAvailablePropertyId, "value"),
        (UIA_IsTogglePatternAvailablePropertyId, "toggle"),
        (UIA_IsSelectionItemPatternAvailablePropertyId, "select"),
        (UIA_IsExpandCollapsePatternAvailablePropertyId, "expand_collapse"),
        (UIA_IsScrollPatternAvailablePropertyId, "scroll"),
        (UIA_IsRangeValuePatternAvailablePropertyId, "range"),
        (UIA_IsTextPatternAvailablePropertyId, "text"),
    ] {
        if let Ok(v) = unsafe { elem.GetCachedPropertyValue(prop) } {
            if variant_bool(&v) {
                patterns.push(label.to_string());
            }
        }
    }
    patterns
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

    let by_index: HashMap<usize, Option<usize>> =
        elements.iter().map(|e| (e.index, e.parent_index)).collect();
    let mut keep: HashSet<usize> = HashSet::new();

    for el in &elements {
        let hay = format!(
            "{} {} {} {}",
            el.name,
            el.control_type,
            el.automation_id,
            el.value.as_deref().unwrap_or("")
        )
        .to_ascii_lowercase();
        if terms.iter().any(|t| hay.contains(t)) {
            keep.insert(el.index);
            // Include ancestor chain for hierarchy context
            let mut cur = el.parent_index;
            while let Some(pidx) = cur {
                if !keep.insert(pidx) {
                    break;
                }
                cur = by_index.get(&pidx).copied().flatten();
            }
        }
    }

    elements
        .into_iter()
        .filter(|e| keep.contains(&e.index))
        .collect()
}

fn collect_tree(
    uia: &IUIAutomation,
    cache_req: &IUIAutomationCacheRequest,
    walker: &IUIAutomationTreeWalker,
    ref_cache: &mut HashMap<String, IUIAutomationElement>,
    hwnd_refs: &mut HashMap<i64, Vec<String>>,
    next_id: &mut u64,
    params: UiaTreeParams,
) -> AppResult<UiaTreeResult> {
    let t0 = Instant::now();
    let budget = Duration::from_millis(params.timeout_ms.clamp(100, 120_000));
    let hwnd: HWND = hwnd_from_i64(params.hwnd)?;
    let win_rect = get_window_rect(hwnd);

    if let Some(old_keys) = hwnd_refs.remove(&params.hwnd) {
        for k in old_keys {
            ref_cache.remove(&k);
        }
    }

    let root = unsafe { uia.ElementFromHandleBuildCache(hwnd, cache_req) }
        .map_err(|e| AppError::new("UIA_ROOT_FAILED", format!("ElementFromHandle failed: {e}")))?;

    let mut elements = Vec::new();
    let mut observations = Vec::new();
    let mut created_keys = Vec::new();
    let mut queue: VecDeque<(IUIAutomationElement, usize, Option<usize>)> = VecDeque::new();
    queue.push_back((root, 0, None));

    let max_depth = params.max_depth;
    let max_elements = params.max_elements.max(1);
    let mut truncated = false;
    let mut truncation_reason: Option<String> = None;
    let mut nodes_visited = 0usize;

    while let Some((elem, depth, parent_idx)) = queue.pop_front() {
        if nodes_visited > 0 && t0.elapsed() >= budget {
            truncated = true;
            truncation_reason = Some("timeout".to_string());
            break;
        }
        nodes_visited += 1;

        let ct = unsafe { elem.CachedControlType() }.unwrap_or(UIA_CONTROLTYPE_ID(0));
        let patterns = read_patterns(&elem);
        let include = if params.interactive_only {
            !patterns.is_empty() || is_interactive_control_type(ct)
        } else {
            true
        };

        let mut current_parent_for_children = parent_idx;
        if include {
            if elements.len() >= max_elements {
                truncated = true;
                truncation_reason = Some("max_elements".to_string());
                break;
            }
            let idx = elements.len() + 1;
            let info = read_element_info(
                &elem,
                params.hwnd,
                win_rect,
                next_id,
                depth,
                idx,
                parent_idx,
                patterns,
                ct,
            );
            ref_cache.insert(info.ref_id.clone(), elem.clone());
            created_keys.push(info.ref_id.clone());
            current_parent_for_children = Some(idx);
            elements.push(info);
        } else if params.include_observations && is_observation_control_type(ct) {
            let obs_info = read_element_info(
                &elem,
                params.hwnd,
                win_rect,
                next_id,
                depth,
                0,
                parent_idx,
                patterns,
                ct,
            );
            if !obs_info.name.trim().is_empty()
                || obs_info.value.as_deref().map(|v| !v.trim().is_empty()).unwrap_or(false)
            {
                if observations.len() < 120 {
                    observations.push(obs_info);
                }
            }
        }

        if depth < max_depth {
            // Fast path: TreeScope_Subtree already prefetched the entire control-view subtree
            // in one COM call, so GetCachedChildren() walks purely in local memory.
            let mut got_children = false;
            if let Ok(children) = unsafe { elem.GetCachedChildren() } {
                if let Ok(len) = unsafe { children.Length() } {
                    got_children = true;
                    for i in 0..len {
                        if let Ok(child) = unsafe { children.GetElement(i) } {
                            queue.push_back((child, depth + 1, current_parent_for_children));
                        }
                    }
                }
            }
            if !got_children {
                let mut child_opt =
                    unsafe { walker.GetFirstChildElementBuildCache(&elem, cache_req) }.ok();
                while let Some(child) = child_opt {
                    let next_opt =
                        unsafe { walker.GetNextSiblingElementBuildCache(&child, cache_req) }.ok();
                    queue.push_back((child, depth + 1, current_parent_for_children));
                    child_opt = next_opt;
                }
            }
        }
    }

    let total_element_count = elements.len();
    let final_elements = match params.query.as_deref() {
        Some(q) if !q.trim().is_empty() => filter_by_query(elements, q),
        _ => elements,
    };
    let returned_element_count = final_elements.len();
    let elements_complete = !truncated;

    hwnd_refs.insert(params.hwnd, created_keys);
    let tree_ms = t0.elapsed().as_secs_f64() * 1000.0;
    Ok(UiaTreeResult {
        hwnd: params.hwnd,
        elements: final_elements,
        observations,
        truncated,
        truncation_reason,
        elements_complete,
        total_element_count,
        returned_element_count,
        nodes_visited,
        tree_ms,
        tree_source: "uia".to_string(),
    })
}

fn try_invoke_default(elem: &IUIAutomationElement) -> Option<&'static str> {
    if let Ok(inv) = unsafe { elem.GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId) } {
        if unsafe { inv.Invoke() }.is_ok() {
            return Some("InvokePattern");
        }
    }
    if let Ok(tog) = unsafe { elem.GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId) } {
        if unsafe { tog.Toggle() }.is_ok() {
            return Some("TogglePattern");
        }
    }
    if let Ok(sel) = unsafe { elem.GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(UIA_SelectionItemPatternId) } {
        if unsafe { sel.Select() }.is_ok() {
            return Some("SelectionItemPattern");
        }
    }
    if let Ok(exp) = unsafe { elem.GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(UIA_ExpandCollapsePatternId) } {
        if unsafe { exp.Expand() }.is_ok() {
            return Some("ExpandCollapsePattern");
        }
    }
    None
}

fn hit_test(
    uia: &IUIAutomation,
    cache_req: &IUIAutomationCacheRequest,
    ref_cache: &mut HashMap<String, IUIAutomationElement>,
    next_id: &mut u64,
    params: UiaHitTestParams,
) -> AppResult<UiaHitTestResult> {
    let root = hwnd_from_i64(params.hwnd)?;
    let (sx, sy) = to_screen(root, params.x, params.y, &params.coord_space);
    let win_rect = get_window_rect(root);
    let mut target_pid = 0u32;
    unsafe {
        GetWindowThreadProcessId(root, Some(&mut target_pid));
    }

    let elem = match unsafe { uia.ElementFromPointBuildCache(POINT { x: sx, y: sy }, cache_req) } {
        Ok(e) => e,
        Err(_) => {
            return Ok(UiaHitTestResult {
                found: false,
                invoked: false,
                pattern_used: None,
                element: None,
            });
        }
    };

    // Ensure the hit element belongs to the requested target window's PID
    let elem_pid = unsafe { elem.CurrentProcessId() }.unwrap_or(0) as u32;
    if target_pid != 0 && elem_pid != 0 && elem_pid != target_pid {
        return Ok(UiaHitTestResult {
            found: false,
            invoked: false,
            pattern_used: None,
            element: None,
        });
    }

    let ct = unsafe { elem.CachedControlType() }.unwrap_or(UIA_CONTROLTYPE_ID(0));
    let patterns = read_patterns(&elem);
    let info = read_element_info(&elem, params.hwnd, win_rect, next_id, 0, 1, None, patterns, ct);
    ref_cache.insert(info.ref_id.clone(), elem.clone());

    let pattern_used = if params.invoke_if_supported && !info.patterns.is_empty() {
        try_invoke_default(&elem).map(str::to_string)
    } else {
        None
    };

    Ok(UiaHitTestResult {
        found: true,
        invoked: pattern_used.is_some(),
        pattern_used,
        element: Some(info),
    })
}

fn read_current_value(elem: &IUIAutomationElement) -> Option<String> {
    let vp: IUIAutomationValuePattern = unsafe { elem.GetCurrentPatternAs(UIA_ValuePatternId) }.ok()?;
    unsafe { vp.CurrentValue() }.ok().map(|b| b.to_string())
}

fn read_current_toggle_state(elem: &IUIAutomationElement) -> Option<String> {
    let tp: IUIAutomationTogglePattern =
        unsafe { elem.GetCurrentPatternAs(UIA_TogglePatternId) }.ok()?;
    let state: ToggleState = unsafe { tp.CurrentToggleState() }.ok()?;
    Some(toggle_state_str(state.0).to_string())
}

fn parse_scroll_amount(s: Option<&str>) -> ScrollAmount {
    match s.unwrap_or("small_increment").to_ascii_lowercase().as_str() {
        "large_decrement" | "page_up" | "page_left" => ScrollAmount_LargeDecrement,
        "small_decrement" | "up" | "left" => ScrollAmount_SmallDecrement,
        "large_increment" | "page_down" | "page_right" => ScrollAmount_LargeIncrement,
        "none" | "no_amount" => ScrollAmount_NoAmount,
        _ => ScrollAmount_SmallIncrement,
    }
}

fn perform_action(
    ref_cache: &HashMap<String, IUIAutomationElement>,
    params: UiaActParams,
) -> AppResult<UiaActResult> {
    let elem = ref_cache.get(&params.ref_id).ok_or_else(|| {
        AppError::new(
            "REF_NOT_FOUND",
            format!(
                "ref_id '{}' not found in UIA cache (re-run uia_tree)",
                params.ref_id
            ),
        )
    })?;

    let pattern_used = match params.action.as_str() {
        "invoke" => {
            if let Ok(inv) = unsafe { elem.GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId) } {
                unsafe { inv.Invoke() }
                    .map_err(|e| AppError::new("UIA_ACT_FAILED", format!("Invoke failed: {e}")))?;
                "InvokePattern"
            } else if let Ok(tog) = unsafe { elem.GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId) } {
                unsafe { tog.Toggle() }
                    .map_err(|e| AppError::new("UIA_ACT_FAILED", format!("Toggle failed: {e}")))?;
                "TogglePattern"
            } else if let Ok(sel) = unsafe { elem.GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(UIA_SelectionItemPatternId) } {
                unsafe { sel.Select() }
                    .map_err(|e| AppError::new("UIA_ACT_FAILED", format!("Select failed: {e}")))?;
                "SelectionItemPattern"
            } else {
                return Err(AppError::new(
                    "PATTERN_UNSUPPORTED",
                    "element does not support Invoke/Toggle/SelectionItem pattern",
                ));
            }
        }
        "set_value" => {
            let val = params
                .value
                .as_deref()
                .ok_or_else(|| AppError::new("INVALID_PARAMS", "value is required for set_value"))?;
            let vp: IUIAutomationValuePattern = unsafe { elem.GetCurrentPatternAs(UIA_ValuePatternId) }
                .map_err(|_| AppError::new("PATTERN_UNSUPPORTED", "ValuePattern not supported"))?;
            unsafe { vp.SetValue(&BSTR::from(val)) }
                .map_err(|e| AppError::new("UIA_ACT_FAILED", format!("SetValue failed: {e}")))?;
            "ValuePattern"
        }
        "toggle" => {
            let tp: IUIAutomationTogglePattern = unsafe { elem.GetCurrentPatternAs(UIA_TogglePatternId) }
                .map_err(|_| AppError::new("PATTERN_UNSUPPORTED", "TogglePattern not supported"))?;
            unsafe { tp.Toggle() }
                .map_err(|e| AppError::new("UIA_ACT_FAILED", format!("Toggle failed: {e}")))?;
            "TogglePattern"
        }
        "select" => {
            let sp: IUIAutomationSelectionItemPattern =
                unsafe { elem.GetCurrentPatternAs(UIA_SelectionItemPatternId) }.map_err(|_| {
                    AppError::new("PATTERN_UNSUPPORTED", "SelectionItemPattern not supported")
                })?;
            unsafe { sp.Select() }
                .map_err(|e| AppError::new("UIA_ACT_FAILED", format!("Select failed: {e}")))?;
            "SelectionItemPattern"
        }
        "expand" => {
            let ep: IUIAutomationExpandCollapsePattern =
                unsafe { elem.GetCurrentPatternAs(UIA_ExpandCollapsePatternId) }.map_err(|_| {
                    AppError::new("PATTERN_UNSUPPORTED", "ExpandCollapsePattern not supported")
                })?;
            unsafe { ep.Expand() }
                .map_err(|e| AppError::new("UIA_ACT_FAILED", format!("Expand failed: {e}")))?;
            "ExpandCollapsePattern"
        }
        "collapse" => {
            let ep: IUIAutomationExpandCollapsePattern =
                unsafe { elem.GetCurrentPatternAs(UIA_ExpandCollapsePatternId) }.map_err(|_| {
                    AppError::new("PATTERN_UNSUPPORTED", "ExpandCollapsePattern not supported")
                })?;
            unsafe { ep.Collapse() }
                .map_err(|e| AppError::new("UIA_ACT_FAILED", format!("Collapse failed: {e}")))?;
            "ExpandCollapsePattern"
        }
        "scroll" => {
            let sp: IUIAutomationScrollPattern = unsafe { elem.GetCurrentPatternAs(UIA_ScrollPatternId) }
                .map_err(|_| AppError::new("PATTERN_UNSUPPORTED", "ScrollPattern not supported"))?;
            let amt = parse_scroll_amount(params.scroll_amount.as_deref());
            let (h_amt, v_amt) = if params.scroll_axis.eq_ignore_ascii_case("horizontal") {
                (amt, ScrollAmount_NoAmount)
            } else {
                (ScrollAmount_NoAmount, amt)
            };
            unsafe { sp.Scroll(h_amt, v_amt) }
                .map_err(|e| AppError::new("UIA_ACT_FAILED", format!("Scroll failed: {e}")))?;
            "ScrollPattern"
        }
        "range_set" => {
            let val_str = params
                .value
                .as_deref()
                .ok_or_else(|| AppError::new("INVALID_PARAMS", "value is required for range_set"))?;
            let num: f64 = val_str.parse().map_err(|_| {
                AppError::new("INVALID_PARAMS", format!("invalid numeric value: {val_str}"))
            })?;
            let rp: IUIAutomationRangeValuePattern =
                unsafe { elem.GetCurrentPatternAs(UIA_RangeValuePatternId) }.map_err(|_| {
                    AppError::new("PATTERN_UNSUPPORTED", "RangeValuePattern not supported")
                })?;
            unsafe { rp.SetValue(num) }
                .map_err(|e| AppError::new("UIA_ACT_FAILED", format!("RangeValue SetValue failed: {e}")))?;
            "RangeValuePattern"
        }
        other => {
            return Err(AppError::new(
                "INVALID_ACTION",
                format!("unsupported uia_act action: {other}"),
            ));
        }
    };

    let new_value = read_current_value(elem);
    let new_toggle_state = read_current_toggle_state(elem);
    Ok(UiaActResult {
        acted: true,
        pattern_used: pattern_used.to_string(),
        new_value,
        new_toggle_state,
    })
}
