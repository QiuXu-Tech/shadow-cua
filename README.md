# Shadow-CUA v3.0 ("Apex")

**Zero-interference Computer Use Agent framework for Windows 11 — 56.2× faster classic Win32 tree reads (`win32_fast`), offline occluded WinRT OCR, pure-NumPy Quad-Anchor visual grounding, Shadow DOM/iframe-piercing sub-20 ms CDP, parallel multi-window + CDP orchestration, self-healing macros, 47 MCP tools, and a Skydive Dark HUD with live OCR overlay.**

Shadow-CUA observes, grounds, and operates **occluded background Win32 desktop apps**, **invisible headless Chrome/Edge tabs (direct CDP)**, **WinUI 3 apps (UIA + explicit opt-in preemption-safe escalation)**, and **WSL2 virtual desktops (Xvfb)** without touching the user's mouse cursor, foreground window focus, or clipboard by default.

---

## Architecture

```mermaid
flowchart TB
    subgraph Interfaces["Interfaces & Control Plane"]
        SDK["Python SDK (ShadowCUA / ShadowCUASync)"]
        MCP["MCP stdio Server (47 tools)"]
        CLI["CLI (shadow-cua doctor|windows|observe|act|mcp|hud|run|bench)"]
        HUD["Skydive Dark HUD (FastAPI + WS + Canvas/SoM/OCR + Parallel/Macro)"]
    end

    subgraph Core["Python Core Engine v3.0 Apex"]
        Loop["AutonomousAgent Loop\n(Dual-System + Live Steering)"]
        Orch["ParallelOrchestrator · WindowWatcher · MacroEngine\n(multi-window + CDP, {{param}}, OCR/template self-heal)"]
        Steps["StepsEngine (run_steps, invoke_menu)\n& AST-Audited ScriptRunner"]
        Snap["SnapshotStore (snapshot_id, since='latest' diff,\nui_tree_revision, capture_id, zoom)"]
        Verify["Tri-State StateVerifier\n(satisfied / unsatisfied / unknown)"]
        Safety["SafetyPolicy + InterruptController\n(read / safe_write / high_risk approval)"]
        Ground["QuadAnchorGrounder\n(ref_id / SoM / Semantic / OCR / FFT Template / Color / Coord)"]
        Rec["TrajectoryRecorder\n(JSON + PNG + redact + ffmpeg MP4)"]
        Router["4-Tier ActionRouter\n(Closed-Loop Verify + Escalation)"]
    end

    subgraph Backends["Zero-Interference Backends"]
        CDP["Direct Async CDP v3\n(Isolated --headless=new, Adaptive Settle, Shadow DOM/Iframe,\nScreencast Hot Buffer, Console/Network/Storage/PDF)"]
        Native["shadow-native.exe (Rust + Win32, 21 RPCs)\nWGC + print_window_fresh + win32_fast (2.40 ms) + WinRT OCR\n+ UIA TreeScope_Subtree + PostMessageW\n+ isolated opt-in foreground_escalate.rs & clipboard.rs"]
        WSL["WSL2 Xvfb Sandbox\n(Ubuntu / SHADOW_CUA_WSL_DISTRO)"]
    end

    Audit["PID-Tree Zero-Interference Audit\n(cursor, fg_before/after_pid, target_pid, clipboard seq)"]

    Interfaces --> Loop
    Interfaces --> Orch
    Interfaces --> Steps
    Interfaces --> Router
    Orch --> Steps
    Steps --> Snap
    Steps --> Verify
    Loop --> Safety
    Loop --> Ground
    Loop --> Router
    Router --> CDP
    Router --> Native
    Router --> WSL
    Router --> Rec
    CDP -.-> Audit
    Native -.-> Audit
```

### What's New in v3.0 Apex
- **`win32_fast` Classic Tree (`2.40 ms` p50 vs `134.99 ms` UIA — 56.2× faster):** Pure-Win32 HWND tree walker (`win32_tree.rs`) skips cross-process UIA marshaling on classic Win32 windows while issuing `w32:` refs (`Win32CommandInvoke`, `Win32Toggle`, `Win32RadioSelect`, `Win32SetText`). Modern bridges (`DesktopChildSiteBridge`, `CoreWindow`, `Chrome_RenderWidgetHostHWND`, etc.) automatically fall back to UIA, and `uia_tree` supports `use_cache=True`.
- **Offline Occluded WinRT OCR (`ocr_window` & `click_text`):** Pure-WinRT `Media.Ocr.OcrEngine` reads directly from WGC/`PrintWindow` BGRA frames with zero focus steals (`19.72 ms` p50 `en-US`, `83.25 ms` p50 `auto` on `zh-Hans-CN`, `30.92 ms` p50 cropped) and feeds `QuadAnchorGrounder.rank_ocr` for English + CJK `click_text`.
- **Pure-NumPy Visual Grounding (`find_template` & `find_color_region`):** Coarse-to-fine multi-scale 2D RFFT NCC template matching (`27.75 ms` p50 @ 1280×720, 3 scales) plus vectorized RLE 8-connected RGB color region clustering — zero OpenCV or native extras.
- **CDP v3 Turbo + Shadow DOM & Same-Origin Iframe Piercing:** Adaptive quiet-window settle drops `click(verify=True)` from `68.79 ms` to **`16.34 ms` p50 (4.2× faster)** and `click(verify=False)` to **`9.98 ms` p50**. Pierces open `shadowRoot` and same-origin `iframe.contentDocument`, and adds `browser_console_log`, `browser_network_log`, `browser_storage_state`, and `browser_pdf`.
- **Parallel Multi-Window + CDP Orchestration (`parallel_steps`), Watcher (`watch_changes`), & Self-Healing Macros (`compile_macro` / `replay_macro`):** Verified concurrently driving 2 occluded Win32 windows + 1 headless CDP page in one call (`0` focus steals, `0` clipboard mutations), reactive visual/text watching, and `{{param}}` macros with OCR/template self-healing.
- **Concurrent `health_report` with 10s TTL Cache:** Cold probe dropped from `2993.55 ms` to **`719.36 ms` (4.2× faster)**; warm cache returns in **`0.00 ms` p50** (`0.01 ms` p95).
- **Skydive Dark HUD v3:** Added live cyan OCR overlay toggle with word hover tooltips, window-switcher auto-observe, `TREE · OCR · 0I` telemetry badge, and tabbed Quick Steps / Parallel / Macro JSON runner panel (`/api/ocr`, `/api/parallel_steps`, `/api/macro/replay`).
- **Safe `restore_focus_if_stolen` Option:** Opt-in flag on `ActionSpec` / `uia_act` restores prior foreground via `foreground_escalate::restore_foreground` if an underlying UIA call unexpectedly shifts focus.

### Core Zero-Interference Guarantees
- **Strict Default Zero-Interference:** **0** calls to `SendInput`, `SetCursorPos`, `mouse_event`, `keybd_event`, `SetForegroundWindow`, `BringWindowToTop`, `SetActiveWindow`, `SwitchToThisWindow`, `OpenClipboard`, `SetClipboardData`, or UIA `SetFocus()` across all **41** default `.rs`/`.py` source files. Opt-in foreground escalation and explicit clipboard RPCs live strictly inside two isolated modules: [`foreground_escalate.rs`](crates/shadow-native/src/foreground_escalate.rs) and [`clipboard.rs`](crates/shadow-native/src/clipboard.rs).
- **PID-Tree Per-Action Audit:** Every native RPC and CDP action records `cursor_before/after`, `fg_before/after`, `fg_before_pid`/`fg_after_pid`/`target_pid`, and `clipboard_seq_before/after`.
- **WGC Occlusion Auto-Freshness (`print_window_fresh`):** Tracks `mark_window_acted(hwnd)` epochs so occluded Win32 GDI windows drain stale WGC FIFO frames and return a guaranteed post-action `PrintWindow(PW_RENDERFULLCONTENT)` frame.
- **Skydive Human-Priority Preemption:** Opt-in foreground escalation restores cursor + foreground via RAII `ForegroundRestoreGuard` and aborts mid-stroke when the human presses `Escape` or moves the mouse `>20px`.
- **Native Rust Engine:** `crates/shadow-native/target/release/shadow-native.exe` (`--stdio`, Per-Monitor DPI v2, **21** unique NDJSON JSON-RPC methods, logs strictly to `stderr`).

---

## Head-to-Head vs `cua-driver 0.68.0`

Full live report with side-by-side numbers and 28-dimension scorecard: **[`benchmarks/VS_CUA_DRIVER.md`](benchmarks/VS_CUA_DRIVER.md)**.

| Metric / Capability | `cua-driver 0.68.0` | ShadowCUA v3.0 Apex |
| --- | --- | --- |
| Default zero-interference scan + PID-tree audit | Convention only | **41 files / 0 hits, 230 audited / 0 steals** |
| Classic Win32 tree read (`win32_fast`) | UIA walk | **`2.40 ms` p50 (`56.2×` faster than `134.99 ms` UIA)** |
| Classic Win32 pixel click latency | Always pays UIA hit-test first | **`0.75 ms` p50** (`bg_input`) |
| Offline occluded WinRT OCR (`en-US` / `auto`) | No | **`19.72 ms` / `83.25 ms` p50 + `click_text`** |
| Pure-NumPy template match (1280×720, 3 scales) | No | **`27.75 ms` p50 + RGB color clusters** |
| CDP click (`verify=True` / `verify=False`) | Standard CDP | **`16.34 ms` / `9.98 ms` p50 + Shadow DOM/iframe piercing** |
| Parallel multi-window + CDP orchestration | No | **Built-in (`parallel_steps`) + self-healing macros** |
| `verify_state` (2 stable samples, `label_contains`) | `489 ms` | **`403.58 ms` (−17.5%, v2 H2H)** |
| `run_steps` 3-step batch + pre-batch diff | `ok` (incl. Static Text diff) | **`609.75 ms`, `321` chars (−82.7% vs `1,859` full, v2 H2H)** |
| `since="latest"` unchanged diff | `no change since s00000001` | **`86` chars (−95.4%, v2 H2H)** |
| `zoom` native-res crop (`from_zoom=true`) | Supported | **`2.37 ms` (v2 H2H)** |
| Built-in Grounder / SoM / VLM Loop / Safety / HUD / WSL2 | Driver only | **Complete open-source stack (47 MCP tools)** |
| Cross-platform OS coverage | macOS + Windows + Linux | Windows 11 native + WSL2 `Xvfb` |

---

## Live Claude Logo E2E Proofs

| Target | Screenshot | Script | Key Result |
| --- | --- | --- | --- |
| Real Windows 11 Paint (`Microsoft.Paint 11.2609.441.0`) — **v3.0 Bold** | [`examples/claude_logo_win11_paint.png`](examples/claude_logo_win11_paint.png) | [`examples/draw_claude_win11_paint.py`](examples/draw_claude_win11_paint.py) | Default bg refused (`BACKGROUND_UNAVAILABLE`), UIA Orange `InvokePattern` + **`RangeValuePattern` brush `3 像素` → `34 像素`**, `15` bold strokes (`501.03 ms`, `p50 29.86 ms`), `fg_restored_end_to_end: true`, cursor `[1102,1022]→[1102,1022]` |
| Occluded Win32 GDI Canvas (`HWND_BOTTOM`, `prefer_wgc=True`) | [`examples/claude_logo_win32_canvas.png`](examples/claude_logo_win32_canvas.png) | [`examples/draw_claude_win32_canvas.py`](examples/draw_claude_win32_canvas.py) | `67` bold `#D97757` strokes, `print_window_fresh` (`23.45 ms`), `0` steals |
| Headless Chrome HTML5 CDP Canvas (`--headless=new`) | [`examples/claude_logo_cdp_canvas.png`](examples/claude_logo_cdp_canvas.png) | [`examples/draw_claude_cdp_canvas.py`](examples/draw_claude_cdp_canvas.py) | `67` bold `#D97757` strokes, `10,797 ms`, `0` host steals |
| Win11 Paint UIA Color Switch Only | [`examples/paint_uia_orange.png`](examples/paint_uia_orange.png) | — | Color 1 switched to orange via UIA `InvokePattern` |

---

## Verified Benchmark Results (v3.0 Apex)

All numbers below are copied verbatim from [`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) measured on Windows (`win32`, Python `3.12.10`, UTC `2026-12-25T18:47:11.812972+00:00`) using `crates/shadow-native/target/release/shadow-native.exe` (`capture_backends: {'wgc': 21}`):

### Zero-Interference Proof

| Check | Result | Detail |
| --- | --- | --- |
| Static Forbidden-API Scan | **PASS** | 41 `.rs`/`.py` files scanned, **0** forbidden code hits |
| Per-Action RPC/CDP Audit | **PASS** | 230 audited actions: 0 focus steals, 0 clipboard mutations |
| Win32 500 Hz Sentinel | **PASS** | 3427 samples @ 421.0 Hz: 0 focus steals, 0 clipboard mutations, 864 cursor moves* |
| CDP 500 Hz Sentinel | **PASS** | 1333 samples @ 433.2 Hz: 0 focus steals, 0 clipboard mutations, 0 cursor moves |
| Orphan Process Check | **PASS** | 0 lingering processes |

*\*Physical host cursor drifted `[769,838]→[98,672]` outside the fixture window during idle periods; an isolated per-call check confirmed `AUDITED_CURSOR_MOVED: 0` across every native RPC (`capture`, `win32_fast`, `uia_tree`, `ocr_auto`, `ocr_en`, `ocr_crop`, `uia_act`, `bg_input`).*

### Latency Benchmarks (ms)

| Operation | N | p50 | p95 | mean | min | max |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Win32 capture (cold) | 1 | 300.63 | 300.63 | 300.63 | 300.63 | 300.63 |
| Win32 capture (hot cached) | 20 | 10.44 | 11.78 | 10.60 | 8.90 | 11.80 |
| Win32 fast tree extract (`win32_fast`) | 15 | 2.40 | 3.61 | 2.50 | 1.62 | 3.68 |
| Win32 UIA tree extract (`uia`) | 15 | 134.99 | 297.49 | 167.05 | 124.93 | 471.88 |
| UIA native action (`invoke`) | 10 | 23.28 | 31.82 | 24.52 | 18.04 | 33.03 |
| Win32 `bg_input` (`click`) | 10 | 0.75 | 1.51 | 0.87 | 0.30 | 1.58 |
| WinRT OCR full (occluded, `auto`) | 5 | 83.25 | 99.71 | 86.79 | 79.78 | 102.74 |
| WinRT OCR full (occluded, `en-US`) | 5 | 19.72 | 21.15 | 19.89 | 18.73 | 21.28 |
| WinRT OCR cropped (occluded) | 5 | 30.92 | 31.85 | 31.06 | 30.08 | 31.90 |
| Template match 1280x720 (3 scales, NumPy) | 5 | 27.75 | 32.73 | 28.84 | 26.64 | 33.71 |
| CDP hot screencast read | 20 | 0.00 | 0.00 | 0.00 | 0.00 | 0.01 |
| CDP DOM/AX observe | 15 | 1.95 | 3.35 | 2.16 | 1.56 | 5.41 |
| CDP click (`verify=False`) | 10 | 9.98 | 11.40 | 9.86 | 7.36 | 12.04 |
| CDP click (`verify=True`) | 10 | 16.34 | 31.45 | 20.81 | 14.08 | 32.08 |
| CDP type_text | 10 | 11.43 | 18.68 | 12.42 | 6.90 | 19.18 |
| SoM overlay render | 15 | 15.52 | 17.65 | 15.41 | 12.67 | 17.65 |
| Triple-Anchor local ground | 30 | 0.36 | 0.51 | 0.33 | 0.00 | 0.52 |
| Full loop Win32 (`obs->gnd->act->settle`) | 10 | 121.90 | 138.35 | 124.33 | 115.32 | 141.35 |
| Full loop CDP (`obs->gnd->act`) | 10 | 30.39 | 33.74 | 28.88 | 20.94 | 34.76 |
| Health report (cold) | 1 | 719.36 | 719.36 | 719.36 | 719.36 | 719.36 |
| Health report (warm cache) | 5 | 0.00 | 0.01 | 0.00 | 0.00 | 0.01 |

- **SoM manifest size:** `924` chars
- **OCR word count:** `57` full (`auto`) / `53` full (`en-US`) / `7` cropped

### Ground-Truth Accuracy Benchmarks

| Suite | Passed | Total | Accuracy | Status |
| --- | ---: | ---: | ---: | --- |
| Occluded Native Win32 (`benchmarks/fixture_win32_app.py`) | 32 | 32 | **100.00%** | PASS |
| Rich CDP Web App (`benchmarks/fixture_web_app.html`) | 28 | 28 | **100.00%** | PASS |

### Test Suite Verification
- Rust (`cargo test --offline` in `crates/shadow-native`): **18 passed; 0 failed**
- Python (`.venv\Scripts\python.exe -m pytest -v tests/`): **37 passed; 0 failed** (including live `tests/test_v3_e2e.py` covering occluded WinRT OCR + `click_text`, `win32_fast` `<15 ms` + `w32:` mutations, simultaneous 2-Win32 + 1-CDP `parallel_steps`, warm `health_report` cache, and `restore_focus_if_stolen=True`)

---

## Quickstart

### 1. Environment Check
```powershell
.venv\Scripts\shadow-cua.exe doctor --json
```

### 2. Run the Tests & Benchmarks
```powershell
.venv\Scripts\python.exe -m pytest -v tests/
.venv\Scripts\python.exe benchmarks\run_benchmarks.py
```

### 3. Rebuild Native Engine (if modifying Rust)
```powershell
cmd /c "call ""C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat"" && cd /d ""crates\shadow-native"" && cargo build --release --offline && cargo test --offline"
```

### 4. Python SDK Example (v3.0 Apex)
```python
import asyncio
from shadow_cua.sdk import ShadowCUA

async def main() -> None:
    async with ShadowCUA() as cua:
        health = await cua.health_report()
        windows = await cua.list_windows()
        print(f"Apex={health['apex_version']} | cold_or_cached={health['cached']} | {len(windows)} windows")

        # Fast classic Win32 observe (win32_fast) + occluded WinRT OCR
        # obs = await cua.observe(hwnd, prefer_fast_win32=True)
        # ocr = await cua.ocr_window(hwnd, lang="en-US")
        # await cua.click_text("Increment", hwnd=hwnd, lang="en-US")

        await cua.browser_prepare(strategy="isolated", url="https://example.com")
        obs = await cua.browser_observe(include_image=False, include_som=False)
        print(obs.tree_markdown)
        print("Console logs:", await cua.browser_console_log(limit=10))
        print("Interference:", cua.interference_summary())

asyncio.run(main())
```

### 5. Launch Skydive Dark Control HUD
```powershell
.venv\Scripts\shadow-cua.exe hud --host 127.0.0.1 --port 8765
```
Open `http://127.0.0.1:8765` for live Canvas preview, toggleable SoM + cyan WinRT OCR overlays with word tooltips, `TREE · OCR · 0I` telemetry badge, Zero-Interference Sentinel status, latency waterfall, live steering input, pause/abort controls, High-Risk Approval drawer, tabbed Quick Steps / Parallel / Macro JSON runner, `/api/health_report`, `/api/ocr`, `/api/parallel_steps`, `/api/macro/replay`, and `/api/recording/{start,stop}`.

---

## MCP Configuration (47 Tools)

Add Shadow-CUA to your MCP client (Claude Desktop, Cursor, Antigravity, etc.):

```json
{
  "mcpServers": {
    "shadow-cua": {
      "command": "<path-to-shadow-cua>\\.venv\\Scripts\\python.exe",
      "args": ["-m", "shadow_cua.mcp_server"]
    }
  }
}
```

| Category | Tools (47 total) |
| --- | --- |
| Observation & Grounding | `list_windows`, `observe_window`, `ground_target`, `zoom`, `capture_desktop`, `debug_window_info`, `detect_bg_capability`, `get_screen_size` |
| OCR & Visual Grounding (v3) | `ocr_window`, `click_text`, `find_template`, `find_color_region` |
| Actions & Orchestration | `act`, `batch_act`, `run_steps`, `parallel_steps`, `watch_changes`, `compile_macro`, `replay_macro`, `verify_state`, `invoke_menu`, `run_script`, `run_task` |
| App & Window Lifecycle | `launch_app`, `kill_app`, `set_window_frame` |
| Browser (Direct CDP v3) | `browser_prepare`, `browser_open`, `browser_observe`, `browser_act`, `browser_tabs`, `browser_dialog`, `browser_set_input_files`, `browser_download`, `browser_motion_policy`, `browser_console_log`, `browser_network_log`, `browser_storage_state`, `browser_pdf` |
| Clipboard (Isolated Opt-In) | `clipboard_read`, `clipboard_write` |
| Recording, Audit & Diagnostics | `start_recording`, `stop_recording`, `get_recording_state`, `health_report`, `interference_report`, `sandbox_doctor` |

---

## WSL2 Sandbox Setup

By default Shadow-CUA targets the `Ubuntu` WSL2 distro (override with the `SHADOW_CUA_WSL_DISTRO` environment variable or `--distro`). Install the optional Linux GUI sandbox dependencies inside your distro with:

```powershell
wsl -d Ubuntu -- bash -lc "sudo apt-get update && sudo apt-get install -y xvfb xdotool openbox scrot ffmpeg python3-pil"
```

---

## Honest Windows 11 Home Limitations

- **No built-in Hyper-V / Windows Sandbox:** Full OS-level desktop isolation uses WSL2 (`Xvfb`) instead.
- **UIPI / Elevated Windows:** A non-elevated `shadow-native.exe` cannot inject `PostMessageW` into elevated (Administrator) processes; `detect_bg_capability` reports `target_elevated_uipi`.
- **WinRT OCR `auto` Language on Chinese Windows 11:** `lang="auto"` selects the OS user profile language (`zh-Hans-CN`, `83.25 ms` p50), which can drop or misread short English button text such as `"Increment"`; specify `lang="en-US"` (`19.72 ms` p50) for English UIs.
- **WinUI 3 / DirectComposition Canvases:** Apps like Windows 11 Paint (`Microsoft.Paint 11.2609.441.0`) drop background `PostMessageW` mouse strokes (`BACKGROUND_UNAVAILABLE`); ribbon buttons and the brush-size `Slider` (`RangeValuePattern`: `3 像素` → `34 像素`) work via UIA, while canvas strokes use opt-in `delivery_mode="foreground", allow_foreground=true` with Human-Priority Preemption.
- **UIA Cross-Process Baseline Cost (Modern Apps):** Classic Win32 windows now bypass UIA via `win32_fast` (`2.40 ms` p50), while WinUI 3/UWP or `prefer_fast_win32=False` still pay `UIAutomationCore.dll` cross-process marshaling (`134.99 ms` p50 on the 43-node fixture).
- **Cold `health_report` & WGC Session Startup:** Initial D3D11/WGC capture took `300.63 ms` cold (`10.44 ms` p50 hot); cold `health_report` took `719.36 ms` (concurrent probes; `0.00 ms` p50 warm cache).
- **System HTTP Proxy:** Local clients bypass proxies for `127.0.0.1` (`httpx.AsyncClient(trust_env=False)`, `websockets.connect(..., proxy=None)`).
- **No Cloud VLM API Keys Configured:** Out-of-the-box autonomous runs use `LocalDeterministicProvider`; configure `OPENAI_API_KEY`, `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, or an OpenAI-compatible local endpoint for open-ended VLM tasks.

---

## License

Released under the [MIT License](LICENSE) © 2026 QiuXu-Tech.
Repository: <https://github.com/QiuXu-Tech/shadow-cua>
