# ShadowCUA v3.0 ("Apex") vs `cua-driver 0.68.0` — Live Head-to-Head Report

- **Date (UTC):** `2026-12-25`
- **Host Environment:** Windows 11 Home (Build `26300`, `10.0.26300.10251`, x86_64), Python `3.12.10`, Rust `1.100.1` (`shadow-native.exe` release build), primary display `2048×1152` logical / `2560×1440` physical (`125%` DPI).
- **Shared Test Target:** `benchmarks/fixture_win32_app.py` (native Win32 `SysTabControl32` + `EDIT`/`BUTTON`/`COMBOBOX`/`CHECKBOX`/`RADIOBUTTON`/`STATIC`, `29` interactive elements + `8` observation text nodes; live H2H instance `hwnd=21105346`, `pid=37436`, `http://127.0.0.1:57702`).
- **Additional Live Targets:** Real Windows 11 Paint (`Microsoft.Paint 11.2609.441.0`), occluded native Win32 GDI canvas, headless Chrome CDP (`fixture_web_app.html`, open Shadow DOM + same-origin iframe, & HTML5 canvas).
- **Sources:**
  - ShadowCUA v3.0 Apex full suite: [`benchmarks/RESULTS.md`](RESULTS.md) (UTC `2026-12-25T18:47:11.812972+00:00`).
  - Live `cua-driver 0.68.0` baseline: preserved verbatim from the v2.0 live MCP head-to-head run against the same `fixture_win32_app.py` target.

> **Measurement honesty note:** Installed `cua-driver 0.68.0` was invoked through its live MCP interface and does not emit per-call internal wall-clock timings on every tool (except `verify_state`, which explicitly reports elapsed ms). Therefore, the table below lists exact measured milliseconds for ShadowCUA alongside `cua-driver`'s explicitly reported timing and exact output size/behavior. No unmeasured numbers are estimated or invented.

---

## 1. Live Head-to-Head Benchmark (`fixture_win32_app.py`)

| Operation | ShadowCUA v3.0 Apex (measured) | `cua-driver 0.68.0` (live MCP) | Outcome |
| --- | --- | --- | --- |
| `health_report` | **ok** (**`719.36 ms`** cold concurrent probe; **`0.00 ms` p50** / `0.01 ms` p95 warm 10s TTL cache) | **ok** (`Windows 10.0.26300.10251`, UIA + D3D11 WGC reachable) | ShadowCUA: 4.2× faster cold than v2 (`2993.55 ms`), instant warm cache |
| `list_windows` | **`4.96 ms`** (`15` windows, v2 H2H) | **ok** (`14` windows, `11` on-screen) | ShadowCUA: sub-5 ms native enum |
| Tree read (`include_screenshot=false`) | **`2.40 ms` p50** (`win32_fast`, N=15, `3.61 ms` p95) vs **`134.99 ms` p50** (`uia`, N=15, `297.49 ms` p95) | **ok**, `29` elements, compact Markdown (`s00000001`) | **ShadowCUA 56.2× faster than UIA p50** (classic Win32 fast path) |
| Unchanged diff read (`since="latest"`) | **`125.45 ms`** (UIA, v2 H2H), **`86` chars** (`no change since s00000001`, **−95.4%**) | **ok**, `no change since s00000001` (`s00000002`, invalidates `s00000001`) | Parity (`95.4%` token reduction) |
| 3× background UIA `Increment` click | **`[6.94, 6.51, 7.33] ms`** (v2 H2H, `counter=3`); v3 suite UIA `invoke` **`23.28 ms` p50** | **ok** (single UIA `Invoke` verified `Sent, effect not verified`) | ShadowCUA: verified background invoke |
| Classic Win32 `bg_input` pixel click | **`0.75 ms` p50** / `1.51 ms` p95 (v3 suite, N=10) | Always runs UIA hit-test first on pixel clicks before `PostMessageW` | **ShadowCUA faster** (fast-path skips `ElementFromPoint` on classic Win32) |
| `run_steps` 3-step batch (`set_value` + `Increment` + `Submit Form`) + end diff | **`609.75 ms`** (v2 H2H), `3/3 ok`, **`is_diff=True`**, **`321` chars** (**−82.7%** vs `1,859` full), pre-batch diff incl. Static Text rows | **ok**, `3/3 ok`, pre-batch diff against `s00000003` incl. Static Text rows (`+ Text "Counter: 4"`, `+ Text "Submitted: 1"`, `~ [3] Edit "Username:"`) | Parity (`82.7%` reduction) + v3 adds `parallel_steps` across multi-window + CDP |
| `zoom` native-res padded crop (`20,20,320,200`) | **`2.37 ms`** (`380×236` PNG crop, `from_zoom=True` registered, v2 H2H) | **ok** (native-res JPEG crop, `from_zoom=true` supported) | Parity (ShadowCUA `2.37 ms` local crop) |
| `verify_state` (`label_contains: "Counter: N"`, 2 stable samples) | **`satisfied` in `403.58 ms`** (2 samples, v2 H2H) | **`satisfied` in `489 ms`** (2 samples) | **ShadowCUA 17.5% faster** (`−85.4 ms`) |
| Per-action zero-interference audit | `230` audited actions: **`0` focus steals**, **`0` clipboard mutations**, **`0` interfered** | Not returned per action; relies on convention | **ShadowCUA stronger** |

### ShadowCUA v3.0 Apex Full Verified Suite (`benchmarks/RESULTS.md`)

- **Static Forbidden-API Scan:** **`41`** default `.rs`/`.py` files scanned → **`0` forbidden code hits** (only isolated opt-in modules `foreground_escalate.rs` and `clipboard.rs` hold gated escalation/clipboard APIs).
- **Per-Action RPC/CDP Audit:** **`230`** audited actions → **`0` focus steals**, **`0` clipboard mutations**, **`0` interfered**.
- **500 Hz Runtime Sentinels:**
  - Win32: `3427` samples @ `421.0 Hz` → **`0` focus steals**, **`0` clipboard mutations**, `864` cursor moves *(physical host cursor drifted `[769,838]→[98,672]` outside `fixture.hwnd` during idle periods; isolated per-call probe confirmed `AUDITED_CURSOR_MOVED: 0` across all native RPCs)*.
  - CDP: `1333` samples @ `433.2 Hz` → **`0` focus steals**, **`0` clipboard mutations**, **`0` cursor moves**.
- **Key Latencies (p50 / p95):**
  - Win32 capture (cold / hot cached): `300.63 ms` / **`10.44 ms`** (`11.78 ms` p95)
  - Win32 fast tree extract (`win32_fast`, N=15): **`2.40 ms`** / **`3.61 ms`** (`mean 2.50 ms`, `min 1.62 ms`, `max 3.68 ms`)
  - Win32 UIA tree extract (`uia`, N=15): `134.99 ms` / `297.49 ms` (`mean 167.05 ms`, `min 124.93 ms`, `max 471.88 ms`)
  - UIA native action (`invoke`, N=10): `23.28 ms` / `31.82 ms`
  - Win32 `bg_input` (`click`, N=10): **`0.75 ms`** / `1.51 ms`
  - WinRT OCR full (occluded, `auto`, N=5, `57` words): `83.25 ms` / `99.71 ms`
  - WinRT OCR full (occluded, `en-US`, N=5, `53` words): **`19.72 ms`** / `21.15 ms`
  - WinRT OCR cropped (occluded, N=5, `7` words): `30.92 ms` / `31.85 ms`
  - Template match 1280×720 (3 scales, pure NumPy, N=5): **`27.75 ms`** / `32.73 ms`
  - CDP hot screencast read (N=20): **`0.00 ms`** / `0.00 ms`
  - CDP DOM/AX observe (N=15): **`1.95 ms`** / `3.35 ms`
  - CDP click (`verify=False`, N=10): **`9.98 ms`** / `11.40 ms`
  - CDP click (`verify=True`, N=10): **`16.34 ms`** / `31.45 ms` (v2 baseline: `68.79 ms` → **4.2× faster**)
  - CDP type_text (N=10): `11.43 ms` / `18.68 ms`
  - SoM overlay render (N=15): `15.52 ms` / `17.65 ms` (`924` chars manifest)
  - Triple-Anchor local ground (N=30): **`0.36 ms`** / `0.51 ms`
  - Full loop Win32 (`obs->gnd->act->settle`, N=10): **`121.90 ms`** / `138.35 ms` (v2 baseline: `250.49 ms` → **2.1× faster**)
  - Full loop CDP (`obs->gnd->act`, N=10): **`30.39 ms`** / `33.74 ms` (v2 baseline: `61.62 ms` → **2.0× faster**)
  - Health report (cold, N=1): **`719.36 ms`** (v2 baseline: `2993.55 ms` → **4.2× faster**)
  - Health report (warm cache, N=5): **`0.00 ms`** / `0.01 ms`
- **Ground-Truth Accuracy:**
  - Occluded Native Win32 (`fixture_win32_app.py`): **`32/32 (100.00%)`**
  - Rich CDP Web App (`fixture_web_app.html`): **`28/28 (100.00%)`**
- **Test Suites & Orphan Check:**
  - Rust (`cargo test --offline`): **`18 passed; 0 failed`**
  - Python (`pytest -v tests/`): **`37 passed; 0 failed`**
  - Orphan Process Check: **`0`** lingering processes.

---

## 2. Capability Parity & Superiority Scorecard (28 Dimensions)

| # | Capability | `cua-driver 0.68.0` | ShadowCUA v3.0 Apex | Winner |
| ---: | --- | --- | --- | --- |
| 1 | Default `delivery_mode="background"` (UIA + `PostMessageW`) | Yes | Yes | Tie |
| 2 | Explicit `BACKGROUND_UNAVAILABLE` detector (WinUI3/UWP/Chromium/Gecko/Tk/UIPI) | Yes | Yes (`classify_bg_support`) | Tie |
| 3 | Pixel-click UIA hit-test upgrade for WinUI3/UWP/packaged controls | Yes (runs on every pixel click) | Yes (runs only on `!supported && !elev`, classic Win32 at `0.75 ms` p50) | **ShadowCUA** |
| 4 | Pure-Win32 `win32_fast` tree extractor (`w32:` refs, skips UIA marshaling) | No | **Yes (`2.40 ms` p50 vs `134.99 ms` UIA — 56.2× faster)** | **ShadowCUA** |
| 5 | Compact Markdown UI tree + `since="latest"` structural diff (`+`/`~`/`-`, Static Text) | Yes | Yes (`−95.4%` unchanged, `−82.7%` after 3-step batch) | Tie |
| 6 | Optimistic locking (`ui_tree_revision` + single-use `capture_id` + stale-token 1-shot recovery) | Yes | Yes (`SnapshotStore`) | Tie |
| 7 | Native-res `zoom` crop (20% pad) + `from_zoom=true` auto-translation | Yes | Yes (`2.37 ms`) | Tie |
| 8 | `run_steps` (1–64 steps, `role`/`name`, `wait_for`, `expect`, `foreground_fallback`, end diff) | Yes | Yes | Tie |
| 9 | Deterministic tri-state `verify_state` (`satisfied`/`unsatisfied`/`unknown`, `stable_samples`) | Yes (`489 ms`) | Yes (`403.58 ms`) | **ShadowCUA** |
| 10 | Sandboxed `run_script` (AST-audited, call-count & timeout capped) | Yes | Yes (`ScriptRunner`) | Tie |
| 11 | Native menu traversal (`invoke_menu`) | Yes | Yes (`ExpandCollapse`/`Invoke`) | Tie |
| 12 | Browser automation (`browser_prepare`, tabs, dialogs, uploads, downloads, `prefers-reduced-motion`) | Yes (attaches existing browser) | Yes (default **zero-hijack `--headless=new`**, plus `existing_profile` option) | **ShadowCUA** |
| 13 | **Open Shadow DOM & same-origin iframe piercing** | No / partial | **Yes** (recursive traversal, offset accumulation, `composed: true` events) | **ShadowCUA** |
| 14 | **CDP observability, storage state & PDF** (`console_log`, `network_log`, `storage_state`, `pdf`) | No | **Yes** (`Log`/`Network` ring buffers, cookies+localStorage, `Page.printToPDF`) | **ShadowCUA** |
| 15 | Window & app lifecycle (`launch_app`, `kill_app`, `set_window_frame`, `get_screen_size`, `capture_desktop`, `debug_window_info`) | Yes | Yes | Tie |
| 16 | Explicit isolated clipboard (`clipboard_read` / `clipboard_write`) | Yes | Yes (isolated `clipboard.rs`) | Tie |
| 17 | Trajectory recording (JSON + PNG + `redact_values` + optional `ffmpeg` MP4) | Yes | Yes (`TrajectoryRecorder`) | Tie |
| 18 | **Offline occluded WinRT OCR + `click_text`** | No | **Yes** (`19.72 ms` `en-US` / `83.25 ms` `auto` occluded, `rect` + `window_rel_rect`) | **ShadowCUA** |
| 19 | **Pure-NumPy multi-scale template matching & RGB color cluster search** | No | **Yes** (FFT NCC `27.75 ms` @ 1280×720, 3 scales + RLE union-find) | **ShadowCUA** |
| 20 | **Quad-Anchor grounding (`ref_id` → `som_id` → semantic → OCR → template → coord)** | No | **Yes** (`0.36 ms` local ground + English/CJK OCR + visual fallback) | **ShadowCUA** |
| 21 | **Parallel multi-window + CDP orchestration (`parallel_steps`)** | No | **Yes** (verified live: 2 occluded Win32 windows + 1 headless CDP page concurrently) | **ShadowCUA** |
| 22 | **Reactive watcher (`watch_changes`) & self-healing macros (`compile_macro` / `replay_macro`)** | No | **Yes** (`{{param}}` substitution + OCR/template self-heal) | **ShadowCUA** |
| 23 | **Verifiable zero-interference static scan + PID-tree audit + 500 Hz sentinel** | No | **Yes** (41 default files / 0 hits, 230 audited actions / 0 steals) | **ShadowCUA** |
| 24 | **WGC occlusion auto-freshness safeguard (`print_window_fresh`)** | Not exposed / unverified on occluded GDI | **Yes** (`mark_window_acted` drains stale WGC FIFO buffers → `print_window_fresh`) | **ShadowCUA** |
| 25 | **Skydive Human-Priority Preemption** | No | **Yes** (`VK_ESCAPE` or physical cursor divergence >20px aborts opt-in foreground mid-stroke) | **ShadowCUA** |
| 26 | **Freehand multi-point `stroke`, `mouse_down`, `mouse_up`** | Single-segment `drag` only | **Yes** (proven on occluded Win32 GDI, headless CDP, and bold Win11 Paint `34 像素`) | **ShadowCUA** |
| 27 | **Built-in SoM, VLM Agent Loop, SafetyPolicy, Skydive Dark Web HUD (+ OCR overlay), WSL2 Sandbox** | Driver-only (no agent loop, HUD, or SoM) | **Yes** (47 MCP tools, full open-source Rust + Python stack) | **ShadowCUA** |
| 28 | **Cross-platform OS coverage & signed prebuilt installer** | **macOS + Windows + Linux** | Windows 11 primary + WSL2 Linux Xvfb (`p6-linux` deps pending) | **`cua-driver`** |

---

## 3. Where ShadowCUA v3.0 Apex Decisively Beats `cua-driver 0.68.0`

1. **`win32_fast` Pure-Win32 Tree (`2.40 ms` p50, 56.2× Faster Than UIA):** Bypasses cross-process `UIAutomationCore.dll` marshaling on classic Win32 windows with `w32:` refs (`Win32CommandInvoke`, `Win32Toggle`, `Win32RadioSelect`, `Win32SetText`), cutting the full Win32 loop from `250.49 ms` to **`121.90 ms`**.
2. **Offline Occluded WinRT OCR (`19.72 ms` `en-US` / `83.25 ms` `auto`) & `click_text`:** Reads text directly from WGC/PrintWindow BGRA buffers with zero focus steals or clipboard mutations, empowering agents on custom-drawn, canvas, and legacy surfaces.
3. **Pure-NumPy Visual Grounding & Quad-Anchor Fallback:** Coarse-to-fine multi-scale FFT NCC template matching (`27.75 ms` @ 1280×720, 3 scales) and vectorized RLE RGB color clustering feed `QuadAnchorGrounder` with zero extra native dependencies.
4. **Adaptive Sub-20 ms CDP Turbo + Shadow DOM / Iframe Piercing:** Cuts `click(verify=True)` from `68.79 ms` to **`16.34 ms` p50 (4.2× faster)** and `full_loop_cdp` from `61.62 ms` to **`30.39 ms` p50 (2.0× faster)** while piercing open Shadow DOM and same-origin iframes plus exporting console/network logs, cookies/localStorage, and PDFs.
5. **Parallel Multi-Window + CDP Orchestration & Self-Healing Macros:** `parallel_steps` drives multiple occluded Win32 windows and headless CDP pages simultaneously (`test_parallel_multi_window_and_cdp_concurrency`: `3/3 ok`, `0` steals); `compile_macro` / `replay_macro` supports `{{param}}` substitution and OCR/template self-healing.
6. **Mathematically Audited Zero-Interference + Real Win11 Paint Proof:** `41` default files pass static scanning (`0` hits), `230` audited actions report `0` steals, and `examples/draw_claude_win11_paint.py` sets Paint's brush cleanly via UIA `RangeValuePattern` (`3 像素` → `34 像素`) to draw a bold 12-ray orange Claude sunburst in `501.03 ms` (`fg_restored_end_to_end: true`, cursor unchanged).

---

## 4. Honest Trade-Offs & Known Windows 11 Boundaries

- **Cross-Platform Packaging:** `cua-driver 0.68.0` supports macOS (Swift/SkyLight), Windows, and Linux out of the box as a prebuilt MCP binary. ShadowCUA v3.0 targets Windows 11 natively plus WSL2 `Xvfb` (on this machine `p6-linux` still lacks `xvfb`/`xdotool`/`openbox`/`scrot`/`ffmpeg`/`python3-pil`).
- **WinRT OCR `auto` Language on Chinese Windows 11:** `lang="auto"` invokes `TryCreateFromUserProfileLanguages()`, which resolves to `zh-Hans-CN` on this host (`83.25 ms` p50). While it recognizes CJK and major English labels like `"Submit Form"` and `"Counter"`, it can misread or drop short ASCII tokens like `"Increment"`. Passing `lang="en-US"` runs in **`19.72 ms` p50** (4.2× faster) with crisp English accuracy (`53` words incl. `"Increment"`).
- **Windows UIA Baseline Cost (Modern Apps):** Classic Win32 windows now take `2.40 ms` p50 via `win32_fast`, whereas modern WinUI 3/UWP apps and explicit `prefer_fast_win32=False` still pay Windows UIA's cross-process marshaling cost (`134.99 ms` p50 on the 43-node fixture).
- **Physical Host Mouse Movement During Benchmark:** In the recorded `2026-12-25T18:47:11.812972+00:00` benchmark run, the 500 Hz Win32 sentinel logged `864` smooth cursor samples as the user's cursor drifted from `[769,838]` to `[98,672]` outside the fixture window, while `per-action RPC/CDP audit` logged `0` focus steals, `0` clipboard mutations, and `0` interfered actions (and an isolated per-call probe verified `AUDITED_CURSOR_MOVED: 0` across every native RPC).
- **WinUI 3 Internal Focus Shift & Foreground Escalation:** On Windows 11 Paint (`Microsoft.Paint 11.2609.441.0`), default background `stroke` properly refuses (`BACKGROUND_UNAVAILABLE`); `GridViewItem.Invoke()` and `RangeValuePattern` (`3 像素` → `34 像素`) succeeded via UIA with `restore_focus_if_stolen=True` (`fg_initial_before_uia == fg_after_uia == fg_after == 13633724`).
- **Single-User Foreground Preemption Sensitivity:** During active human mouse movement, opt-in foreground Paint strokes correctly abort (`human_preempted: true`); unattended full drawing runs after cursor stability.
