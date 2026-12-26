"""Official MCP stdio server exposing the Shadow-CUA universal toolset.

Compatible with both `mcp` 2.x (`MCPServer`) and 1.x (`FastMCP`).
All diagnostic logging goes strictly to stderr so stdout remains reserved for
clean MCP JSON-RPC frames.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
from collections.abc import AsyncIterator
from typing import Any

# Configure logging strictly to stderr before importing other modules.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [shadow-cua-mcp] %(levelname)s: %(message)s",
    stream=sys.stderr,
    force=True,
)
logger = logging.getLogger("shadow_cua.mcp")

try:
    from mcp.server.mcpserver import MCPServer as _MCPServerCls  # mcp >= 2.0
except ImportError:
    from mcp.server.fastmcp import FastMCP as _MCPServerCls  # type: ignore[assignment]  # mcp < 2.0

from shadow_cua.backends.wsl_sandbox.manager import DEFAULT_DISTRO  # noqa: E402
from shadow_cua.sdk import ShadowCUA  # noqa: E402

_cua_instance: ShadowCUA | None = None
_cua_lock = asyncio.Lock()


@contextlib.asynccontextmanager
async def _lifespan(_server: Any) -> AsyncIterator[None]:
    try:
        yield
    finally:
        await _shutdown_cua()


mcp = _MCPServerCls("shadow-cua", lifespan=_lifespan)


async def _get_cua() -> ShadowCUA:
    global _cua_instance
    async with _cua_lock:
        if _cua_instance is None:
            _cua_instance = ShadowCUA()
            await _cua_instance.start()
        return _cua_instance


async def _shutdown_cua() -> None:
    global _cua_instance
    async with _cua_lock:
        if _cua_instance is not None:
            try:
                await _cua_instance.close()
            finally:
                _cua_instance = None


def _dumps(obj: Any) -> str:
    if hasattr(obj, "model_dump"):
        obj = obj.model_dump()
    return json.dumps(obj, ensure_ascii=False, default=str)


def _compact_observation(obs: Any, *, include_image: bool) -> dict[str, Any]:
    data = obs.model_dump() if hasattr(obs, "model_dump") else dict(obs)
    if not include_image:
        data.pop("image_b64", None)
        data.pop("som_image_b64", None)
    data["element_count"] = len(data.get("elements") or [])
    return data


def _build_action_payload(
    action: str,
    *,
    backend: str = "auto",
    hwnd: int | None = None,
    ref_id: str | None = None,
    element_token: str | None = None,
    som_id: int | None = None,
    target: str | None = None,
    text: str | None = None,
    value: str | None = None,
    key: str | None = None,
    modifiers: list[str] | None = None,
    x: int | None = None,
    y: int | None = None,
    to_x: int | None = None,
    to_y: int | None = None,
    steps: int | None = None,
    step_delay_ms: int | None = None,
    points: list[list[int]] | None = None,
    delta: int | None = None,
    url: str | None = None,
    delivery_mode: str = "background",
    allow_foreground: bool = False,
    ui_tree_revision: int | None = None,
    capture_id: str | None = None,
    from_zoom: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": action,
        "backend": backend,
        "delivery_mode": delivery_mode,
        "allow_foreground": allow_foreground,
        "from_zoom": from_zoom,
    }
    for k, v in (
        ("hwnd", hwnd),
        ("ref_id", ref_id),
        ("element_token", element_token),
        ("som_id", som_id),
        ("target", target),
        ("text", text),
        ("value", value),
        ("key", key),
        ("modifiers", modifiers),
        ("x", x),
        ("y", y),
        ("to_x", to_x),
        ("to_y", to_y),
        ("steps", steps),
        ("step_delay_ms", step_delay_ms),
        ("points", points),
        ("delta", delta),
        ("url", url),
        ("ui_tree_revision", ui_tree_revision),
        ("capture_id", capture_id),
    ):
        if v is not None:
            payload[k] = v
    return payload


@mcp.tool()
async def list_windows(include_hidden: bool = False) -> str:
    """List top-level Windows desktop windows without altering focus."""
    cua = await _get_cua()
    windows = await cua.list_windows(include_hidden=include_hidden)
    return _dumps({"windows": [w.model_dump() for w in windows], "count": len(windows)})


@mcp.tool()
async def observe_window(
    hwnd: int,
    include_som: bool = True,
    include_image: bool = False,
    interactive_only: bool = True,
    max_elements: int = 250,
    timeout_ms: int = 1000,
    query: str | None = None,
    since: str | None = None,
    tree_format: str = "markdown",
    prefer_fast_win32: bool = True,
    use_cache: bool = False,
) -> str:
    """Capture a background window with compact Markdown, `since` diff, `query` projection, and revision lock."""
    cua = await _get_cua()
    obs = await cua.observe(
        hwnd=hwnd,
        include_som=include_som,
        include_image=include_image,
        interactive_only=interactive_only,
        max_elements=max_elements,
        timeout_ms=timeout_ms,
        query=query,
        since=since,
        tree_format=tree_format,
        prefer_fast_win32=prefer_fast_win32,
        use_cache=use_cache,
    )
    return _dumps(_compact_observation(obs, include_image=include_image))


@mcp.tool()
async def ground_target(
    target: str,
    hwnd: int | None = None,
    use_browser: bool = False,
    som_id: int | None = None,
) -> str:
    """Resolve a natural-language UI target via Triple-Anchor grounding."""
    cua = await _get_cua()
    candidates = await cua.ground(
        target=target,
        hwnd=hwnd,
        use_browser=use_browser,
        som_id=som_id,
    )
    return _dumps(
        {
            "target": target,
            "candidates": [c.model_dump() for c in candidates],
            "count": len(candidates),
        }
    )


@mcp.tool()
async def act(
    action: str,
    hwnd: int | None = None,
    backend: str = "auto",
    ref_id: str | None = None,
    element_token: str | None = None,
    som_id: int | None = None,
    target: str | None = None,
    text: str | None = None,
    value: str | None = None,
    key: str | None = None,
    modifiers: list[str] | None = None,
    x: int | None = None,
    y: int | None = None,
    to_x: int | None = None,
    to_y: int | None = None,
    steps: int | None = None,
    points: list[list[int]] | None = None,
    delta: int | None = None,
    url: str | None = None,
    delivery_mode: str = "background",
    allow_foreground: bool = False,
    ui_tree_revision: int | None = None,
    capture_id: str | None = None,
    from_zoom: bool = False,
) -> str:
    """Execute a single action across CDP/UIA/bg_input/WSL with optional revision/capture locks."""
    cua = await _get_cua()
    payload = _build_action_payload(
        action,
        backend=backend,
        hwnd=hwnd,
        ref_id=ref_id,
        element_token=element_token,
        som_id=som_id,
        target=target,
        text=text,
        value=value,
        key=key,
        modifiers=modifiers,
        x=x,
        y=y,
        to_x=to_x,
        to_y=to_y,
        steps=steps,
        points=points,
        delta=delta,
        url=url,
        delivery_mode=delivery_mode,
        allow_foreground=allow_foreground,
        ui_tree_revision=ui_tree_revision,
        capture_id=capture_id,
        from_zoom=from_zoom,
    )
    result = await cua.act(payload, hwnd=hwnd)
    return _dumps(result)


@mcp.tool()
async def batch_act(
    actions: list[dict[str, Any]],
    hwnd: int | None = None,
    stop_on_error: bool = True,
) -> str:
    """Execute a macro sequence of zero-interference actions."""
    cua = await _get_cua()
    res = await cua.batch_act(actions, hwnd=hwnd, stop_on_error=stop_on_error)
    sub = res.batch_results or []
    return _dumps(
        {
            "ok": res.ok,
            "results": [r.model_dump() for r in sub],
            "count": len(sub),
            "all_ok": all(r.ok for r in sub) if sub else res.ok,
            "error": res.error,
        }
    )


@mcp.tool()
async def browser_open(
    url: str = "about:blank",
    headless: bool = True,
    width: int = 1280,
    height: int = 800,
) -> str:
    """Launch an isolated headless Chrome/Edge CDP session and navigate to URL."""
    cua = await _get_cua()
    res = await cua.browser_open(url=url, headless=headless, width=width, height=height)
    return _dumps(res)


@mcp.tool()
async def browser_observe(
    include_som: bool = True,
    include_image: bool = False,
    since: str | None = None,
    query: str | None = None,
    tree_format: str = "markdown",
) -> str:
    """Observe the active isolated CDP browser page with Markdown tree, `since` diff, and `query`."""
    cua = await _get_cua()
    obs = await cua.browser_observe(
        include_som=include_som,
        include_image=include_image,
        since=since,
        query=query,
        tree_format=tree_format,
    )
    return _dumps(_compact_observation(obs, include_image=include_image))


@mcp.tool()
async def browser_act(
    action: str,
    ref_id: str | None = None,
    element_token: str | None = None,
    som_id: int | None = None,
    target: str | None = None,
    text: str | None = None,
    value: str | None = None,
    key: str | None = None,
    modifiers: list[str] | None = None,
    x: int | None = None,
    y: int | None = None,
    to_x: int | None = None,
    to_y: int | None = None,
    points: list[list[int]] | None = None,
    delta: int | None = None,
    url: str | None = None,
) -> str:
    """Execute a zero-interference action in the isolated CDP browser."""
    cua = await _get_cua()
    payload = _build_action_payload(
        action,
        backend="cdp",
        ref_id=ref_id,
        element_token=element_token,
        som_id=som_id,
        target=target,
        text=text,
        value=value,
        key=key,
        modifiers=modifiers,
        x=x,
        y=y,
        to_x=to_x,
        to_y=to_y,
        points=points,
        delta=delta,
        url=url,
    )
    res = await cua.browser_act(payload)
    return _dumps(res)


@mcp.tool()
async def sandbox_doctor(distro: str = DEFAULT_DISTRO) -> str:
    """Check WSL2 isolated desktop sandbox readiness and setup instructions."""
    cua = await _get_cua()
    res = await cua.sandbox_doctor(distro=distro)
    return _dumps(res)


@mcp.tool()
async def run_task(
    goal: str,
    hwnd: int | None = None,
    backend: str = "auto",
    max_steps: int = 15,
) -> str:
    """Run an autonomous dual-system task loop to achieve a goal."""
    cua = await _get_cua()
    res = await cua.run_task(goal=goal, hwnd=hwnd, backend=backend, max_steps=max_steps)
    return _dumps(res)


@mcp.tool()
async def interference_report() -> str:
    """Return the Zero-Interference Sentinel audit summary."""
    cua = await _get_cua()
    return _dumps(cua.interference_summary())


# --- v2 Tools (full parity + superiority over cua-driver) ---


@mcp.tool()
async def health_report() -> str:
    """Single-call end-to-end Shadow-CUA diagnostics (Rust, WGC, UIA, DPI, CDP, WSL2, ffmpeg)."""
    cua = await _get_cua()
    return _dumps(await cua.health_report())


@mcp.tool()
async def launch_app(
    exe: str,
    args: list[str] | None = None,
    cwd: str | None = None,
    timeout_ms: int = 8000,
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
    send_to_back: bool = True,
) -> str:
    """Launch a desktop or Win11 AppX app in the background with SW_SHOWNOACTIVATE."""
    cua = await _get_cua()
    return _dumps(
        await cua.launch_app(
            exe,
            args=args,
            cwd=cwd,
            timeout_ms=timeout_ms,
            x=x,
            y=y,
            width=width,
            height=height,
            send_to_back=send_to_back,
        )
    )


@mcp.tool()
async def kill_app(pid: int | None = None, hwnd: int | None = None, force: bool = False) -> str:
    """Close a window politely via WM_CLOSE or force-terminate by pid."""
    cua = await _get_cua()
    return _dumps(await cua.kill_app(pid=pid, hwnd=hwnd, force=force))


@mcp.tool()
async def set_window_frame(
    hwnd: int,
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
) -> str:
    """Move/resize a top-level window without activation and verify actual geometry."""
    cua = await _get_cua()
    return _dumps(await cua.set_window_frame(hwnd, x=x, y=y, width=width, height=height))


@mcp.tool()
async def get_screen_size() -> str:
    """Return physical display dimensions, virtual desktop bounds, and DPI scale."""
    cua = await _get_cua()
    return _dumps(await cua.get_screen_size())


@mcp.tool()
async def capture_desktop(format: str = "jpeg", quality: int = 80, max_width: int = 1920) -> str:
    """Capture the full desktop in read-only mode."""
    cua = await _get_cua()
    return _dumps(await cua.capture_desktop(format=format, quality=quality, max_width=max_width))


@mcp.tool()
async def debug_window_info(hwnd: int | None = None, pid: int | None = None) -> str:
    """Dump window class, exe path, elevation, child HWNDs, and background-input capability."""
    cua = await _get_cua()
    return _dumps(await cua.debug_window_info(hwnd=hwnd, pid=pid))


@mcp.tool()
async def detect_bg_capability(
    hwnd: int,
    x: int | None = None,
    y: int | None = None,
    coord_space: str = "window",
) -> str:
    """Classify whether a window/surface supports zero-interference background input."""
    cua = await _get_cua()
    return _dumps(await cua.detect_bg_capability(hwnd, x=x, y=y, coord_space=coord_space))


@mcp.tool()
async def zoom(
    hwnd: int,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    padding: float = 0.20,
) -> str:
    """Crop a native-resolution region of a window with padding and store zoom context for `from_zoom=True`."""
    cua = await _get_cua()
    return _dumps(await cua.zoom(hwnd, x1, y1, x2, y2, padding=padding))


@mcp.tool()
async def run_steps(
    steps: list[dict[str, Any]],
    hwnd: int | None = None,
    app: str | None = None,
    window: str | None = None,
    backend: str = "auto",
    delay_ms: int = 0,
    delivery_mode: str = "background",
    foreground_fallback: bool = False,
    observe: dict[str, Any] | None = None,
) -> str:
    """Execute up to 64 actions in one call with role/name addressing, wait_for, expect, stale retry, and diff observe."""
    cua = await _get_cua()
    return _dumps(
        await cua.run_steps(
            steps,
            hwnd=hwnd,
            app=app,
            window=window,
            backend=backend,
            delay_ms=delay_ms,
            delivery_mode=delivery_mode,
            foreground_fallback=foreground_fallback,
            observe=observe,
        )
    )


@mcp.tool()
async def verify_state(
    expect: list[dict[str, Any]],
    hwnd: int | None = None,
    backend: str = "auto",
    timeout_ms: int = 5000,
    stable_samples: int = 2,
    include_screenshot: bool = False,
) -> str:
    """Deterministically evaluate tri-state predicates (satisfied/unsatisfied/unknown) with stability sampling."""
    cua = await _get_cua()
    rep = await cua.verify_state(
        hwnd,
        expect,
        backend=backend,  # type: ignore[arg-type]
        timeout_ms=timeout_ms,
        stable_samples=stable_samples,
        include_screenshot=include_screenshot,
    )
    return _dumps(rep.model_dump(exclude={"final_observation"}))


@mcp.tool()
async def invoke_menu(hwnd: int, path: list[str]) -> str:
    """Traverse and invoke a native application menu path via UIA without stealing focus."""
    cua = await _get_cua()
    return _dumps(await cua.invoke_menu(hwnd, path))


@mcp.tool()
async def run_script(script: str, max_calls: int = 40, timeout_ms: int = 30000) -> str:
    """Execute an AST-audited sandboxed async Python script against `cua` in one call."""
    cua = await _get_cua()
    return _dumps(await cua.run_script(script, max_calls=max_calls, timeout_ms=timeout_ms))


@mcp.tool()
async def clipboard_read(include_text: bool = False) -> str:
    """Explicitly inspect clipboard formats (and optional plain text)."""
    cua = await _get_cua()
    return _dumps(await cua.clipboard_read(include_text=include_text))


@mcp.tool()
async def clipboard_write(text: str) -> str:
    """Explicitly write plain text to the system clipboard."""
    cua = await _get_cua()
    return _dumps(await cua.clipboard_write(text))


@mcp.tool()
async def start_recording(
    output_dir: str,
    redact_values: bool = True,
    record_video: bool = False,
) -> str:
    """Start session trajectory recording (JSON + PNG + optional ffmpeg MP4)."""
    cua = await _get_cua()
    return _dumps(cua.start_recording(output_dir, redact_values=redact_values, record_video=record_video))


@mcp.tool()
async def stop_recording() -> str:
    """Stop session trajectory recording and finalize optional MP4."""
    cua = await _get_cua()
    return _dumps(cua.stop_recording())


@mcp.tool()
async def get_recording_state() -> str:
    """Read current trajectory recorder status."""
    cua = await _get_cua()
    return _dumps(cua.get_recording_state())


@mcp.tool()
async def browser_prepare(
    strategy: str = "isolated",
    cdp_url: str | None = None,
    url: str | None = None,
    headless: bool = True,
) -> str:
    """Launch isolated headless Chrome/Edge or attach to an existing CDP browser endpoint."""
    cua = await _get_cua()
    return _dumps(await cua.browser_prepare(strategy=strategy, cdp_url=cdp_url, url=url, headless=headless))


@mcp.tool()
async def browser_tabs(
    action: str = "list",
    url: str = "about:blank",
    tab_id: str | None = None,
) -> str:
    """List, open, switch, or close tabs in the connected CDP browser."""
    cua = await _get_cua()
    return _dumps(await cua.browser_tabs(action=action, url=url, tab_id=tab_id))


@mcp.tool()
async def browser_dialog(action: str = "inspect", prompt_text: str | None = None) -> str:
    """Inspect, accept, or dismiss an open JavaScript alert/confirm/prompt dialog."""
    cua = await _get_cua()
    return _dumps(await cua.browser_dialog(action=action, prompt_text=prompt_text))


@mcp.tool()
async def browser_set_input_files(ref_id: str, files: list[str]) -> str:
    """Assign explicit absolute local regular files (symlinks rejected) to <input type=file> via CDP."""
    cua = await _get_cua()
    return _dumps(await cua.browser_set_input_files(ref_id, files))


@mcp.tool()
async def browser_download(ref_id: str, destination_root: str, timeout_s: float = 15.0) -> str:
    """Trigger one download via ref_id and save it into destination_root."""
    cua = await _get_cua()
    return _dumps(await cua.browser_download(ref_id, destination_root, timeout_s=timeout_s))


@mcp.tool()
async def browser_motion_policy(mode: str = "reduce") -> str:
    """Emulate prefers-reduced-motion (`reduce`, `no-preference`, or `clear`) in CDP browser."""
    cua = await _get_cua()
    return _dumps(await cua.browser_motion_policy(mode))


# --- v3 Apex Tools (OCR, visual grounding, orchestration, CDP observability) ---


@mcp.tool()
async def ocr_window(
    hwnd: int | None = None,
    region: list[int] | None = None,
    lang: str = "auto",
    prefer_wgc: bool = True,
) -> str:
    """Run local zero-interference WinRT OCR on a background window or cropped [x, y, w, h] region."""
    cua = await _get_cua()
    return _dumps(await cua.ocr_window(hwnd, region=region, lang=lang, prefer_wgc=prefer_wgc))


@mcp.tool()
async def click_text(
    text: str,
    hwnd: int | None = None,
    backend: str = "auto",
    lang: str = "auto",
    region: list[int] | None = None,
    delivery_mode: str = "background",
    allow_foreground: bool = False,
    min_score: float = 0.55,
) -> str:
    """Find text via WinRT OCR (or CDP DOM) with QuadAnchor ranking and click its center in the background."""
    cua = await _get_cua()
    return _dumps(
        await cua.click_text(
            text,
            hwnd=hwnd,
            backend=backend,  # type: ignore[arg-type]
            lang=lang,
            region=region,
            delivery_mode=delivery_mode,
            allow_foreground=allow_foreground,
            min_score=min_score,
        )
    )


@mcp.tool()
async def find_template(
    template_b64: str,
    hwnd: int | None = None,
    backend: str = "auto",
    threshold: float = 0.80,
    scales: list[float] | None = None,
    max_matches: int = 5,
) -> str:
    """Locate a base64 image template inside a background window or CDP frame via multi-scale FFT NCC."""
    cua = await _get_cua()
    return _dumps(
        await cua.find_template(
            template_b64,
            hwnd=hwnd,
            backend=backend,  # type: ignore[arg-type]
            threshold=threshold,
            scales=scales if scales is not None else (1.0, 0.85, 1.15),
            max_matches=max_matches,
        )
    )


@mcp.tool()
async def find_color_region(
    rgb: list[int],
    hwnd: int | None = None,
    backend: str = "auto",
    tolerance: int = 20,
    min_pixels: int = 25,
    max_regions: int = 10,
) -> str:
    """Find connected RGB color clusters inside a background window or CDP frame."""
    cua = await _get_cua()
    return _dumps(
        await cua.find_color_region(
            rgb,
            hwnd=hwnd,
            backend=backend,  # type: ignore[arg-type]
            tolerance=tolerance,
            min_pixels=min_pixels,
            max_regions=max_regions,
        )
    )


@mcp.tool()
async def parallel_steps(
    jobs: list[dict[str, Any]],
    max_concurrency: int = 6,
) -> str:
    """Run multiple independent run_steps jobs concurrently with bounded concurrency and error isolation."""
    cua = await _get_cua()
    return _dumps(await cua.parallel_steps(jobs, max_concurrency=max_concurrency))


@mcp.tool()
async def watch_changes(
    hwnd: int | None = None,
    backend: str = "auto",
    watch_visual: bool = True,
    watch_text: str | None = None,
    watch_gone: bool = False,
    timeout_ms: int = 5000,
    poll_ms: int = 25,
) -> str:
    """Wait reactively for visual frame hash changes or text appearance/disappearance on a window or CDP page."""
    cua = await _get_cua()
    return _dumps(
        await cua.watch_changes(
            hwnd=hwnd,
            backend=backend,  # type: ignore[arg-type]
            watch_visual=watch_visual,
            watch_text=watch_text,
            watch_gone=watch_gone,
            timeout_ms=timeout_ms,
            poll_ms=poll_ms,
        )
    )


@mcp.tool()
async def compile_macro(
    name: str,
    steps_or_recording: list[dict[str, Any]] | dict[str, Any],
    params: list[str] | None = None,
) -> str:
    """Compile a run_steps list or recording dict into a parameterized portable macro."""
    cua = await _get_cua()
    return _dumps(cua.compile_macro(name, steps_or_recording, params=params))


@mcp.tool()
async def replay_macro(
    macro: dict[str, Any],
    hwnd: int | None = None,
    backend: str = "auto",
    params: dict[str, Any] | None = None,
    self_heal: bool = True,
) -> str:
    """Replay a compiled macro with {{param}} substitution and optional OCR/template self-healing."""
    cua = await _get_cua()
    return _dumps(
        await cua.replay_macro(
            macro,
            hwnd=hwnd,
            backend=backend,  # type: ignore[arg-type]
            params=params,
            self_heal=self_heal,
        )
    )


@mcp.tool()
async def browser_console_log(clear: bool = False, limit: int = 50) -> str:
    """Return captured CDP console/log entries from the ring buffer."""
    cua = await _get_cua()
    return _dumps(await cua.browser_console_log(clear=clear, limit=limit))


@mcp.tool()
async def browser_network_log(
    clear: bool = False,
    limit: int = 50,
    url_contains: str | None = None,
) -> str:
    """Return captured correlated CDP network request/response entries."""
    cua = await _get_cua()
    return _dumps(
        await cua.browser_network_log(clear=clear, limit=limit, url_contains=url_contains)
    )


@mcp.tool()
async def browser_storage_state(state: dict[str, Any] | None = None) -> str:
    """Export current CDP cookies/localStorage when state is omitted, or import a saved state dict."""
    cua = await _get_cua()
    return _dumps(await cua.browser_storage_state(state=state))


@mcp.tool()
async def browser_pdf(landscape: bool = False, print_background: bool = True) -> str:
    """Render the active CDP browser page to a base64 PDF."""
    cua = await _get_cua()
    return _dumps(await cua.browser_pdf(landscape=landscape, print_background=print_background))


def run_stdio() -> None:
    """Run the MCP server over stdio and clean up child processes on exit."""
    logger.info("Starting Shadow-CUA MCP stdio server")
    mcp.run(transport="stdio")


if __name__ == "__main__":
    run_stdio()
