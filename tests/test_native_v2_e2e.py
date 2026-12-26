"""Real Windows E2E tests for ShadowCUA v2 native engine improvements."""

from __future__ import annotations

import base64
import io
import pathlib
import subprocess
import sys
import tempfile
import time

import numpy as np
import pytest
from PIL import Image

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "python") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "python"))

from benchmarks.zero_interference import FixtureWin32Handle, OccluderWindow, check_orphan_processes
from shadow_cua.sdk import ShadowCUA


@pytest.mark.asyncio
async def test_wgc_occlusion_freshness_on_win32_gdi_canvas() -> None:
    """Verify `prefer_wgc=True` NEVER returns a stale pre-action frame on an occluded Win32 GDI canvas."""
    from examples.draw_claude_win32_canvas import WIN32_PAINT_SOURCE, build_claude_strokes

    app_script = pathlib.Path(tempfile.gettempdir()) / "shadow_cua_wgc_fresh_test.py"
    app_script.write_text(WIN32_PAINT_SOURCE, encoding="utf-8")

    async with ShadowCUA(auto_start_native=True) as cua:
        sp = await cua.native.spawn_background(
            sys.executable,
            [str(app_script)],
            timeout_ms=8000,
            x=120,
            y=80,
            width=1000,
            height=760,
            send_to_back=True,
        )
        pid, hwnd = int(sp["pid"]), int(sp["hwnd"])
        try:
            import asyncio
            await asyncio.sleep(0.45)
            cap0 = await cua.native.capture_window(hwnd, format="png", max_width=1000, prefer_wgc=True)
            img0 = np.asarray(Image.open(io.BytesIO(base64.b64decode(cap0["image_b64"]))).convert("RGB"))

            # Click terracotta + draw 67 strokes strictly via background PostMessageW
            await cua.native.bg_input(hwnd, action="click", x=379, y=34, coord_space="client")
            strokes = build_claude_strokes(492.0, 382.0, 242.0)
            for pts in strokes:
                await cua.native.bg_input(hwnd, action="stroke", points=pts, step_delay_ms=0, coord_space="client")
                await asyncio.sleep(0.005)
            await asyncio.sleep(0.35)

            # Capture with prefer_wgc=True -> MUST show terracotta rays (not blank/dot!)
            cap1 = await cua.native.capture_window(hwnd, format="png", max_width=1000, prefer_wgc=True)
            img1 = np.asarray(Image.open(io.BytesIO(base64.b64decode(cap1["image_b64"]))).convert("RGB"))

            # Count Claude Terracotta (#D97757 = 217,119,87) pixels inside canvas region (y > 80)
            canvas1 = img1[85:-45, 50:-50]
            terra_mask = (
                (np.abs(canvas1[:, :, 0].astype(int) - 217) < 25)
                & (np.abs(canvas1[:, :, 1].astype(int) - 119) < 25)
                & (np.abs(canvas1[:, :, 2].astype(int) - 87) < 25)
            )
            terra_pixels = int(terra_mask.sum())
            assert terra_pixels > 50_000, f"WGC capture stale! Only {terra_pixels} terracotta pixels found (backend={cap1['backend']})"
            assert cua.native.interference_summary()["clipboard_mutations"] == 0
            assert not np.array_equal(img0, img1)
        finally:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            app_script.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_native_v2_diff_zoom_run_steps_and_frame() -> None:
    """Verify v2 observe diff, zoom+from_zoom, set_window_frame, detect_bg_capability, and run_steps."""
    fx = FixtureWin32Handle.spawn(sys.executable)
    occ = OccluderWindow(fx.hwnd, fx.rect).start()
    try:
        async with ShadowCUA(auto_start_native=True) as cua:
            # 1. detect_bg_capability
            cap = await cua.detect_bg_capability(fx.hwnd)
            assert cap["elevated"] is False
            assert "background_supported" in cap

            # 2. Observe full + diff (since="latest")
            obs1 = await cua.observe(fx.hwnd, include_image=True, include_som=False, tree_format="markdown")
            assert obs1.snapshot_id and obs1.snapshot_id.startswith("s")
            assert obs1.ui_tree_revision == 1
            assert obs1.capture_id is not None
            assert len(obs1.tree_markdown) > 0

            obs2 = await cua.observe(fx.hwnd, include_image=False, include_som=False, since="latest", tree_format="markdown")
            assert obs2.metadata.get("is_diff") is True
            assert "no change since" in obs2.tree_markdown

            # 3. Query projection
            obs_q = await cua.observe(fx.hwnd, include_image=False, include_som=False, query="Increment|Submit")
            assert len(obs_q.elements) >= 1
            assert len(obs_q.elements) <= len(obs1.elements)

            # 4. Zoom native resolution crop
            z = await cua.zoom(fx.hwnd, 20, 20, 220, 140)
            assert z["width"] > 0 and z["height"] > 0 and len(z["image_b64"]) > 100

            # 5. set_window_frame readback
            fr = await cua.set_window_frame(fx.hwnd, x=110, y=95, width=790, height=520)
            assert fr["actual"][0] == 110 or abs(fr["actual"][0] - 110) <= 4

            # 6. run_steps with name addressing + end-of-batch diff observe
            steps_res = await cua.run_steps(
                [
                    {"click": {"role": "button", "name": "Increment"}},
                ],
                hwnd=fx.hwnd,
                observe={"since": "latest"},
            )
            assert steps_res["ok"] is True, f"run_steps failed: {steps_res}"
            assert steps_res["observe"] is not None
            assert cua.interference_summary()["focus_steals"] == 0
            assert cua.interference_summary()["clipboard_mutations"] == 0
    finally:
        occ.close()
        fx.close()
    time.sleep(0.1)
    assert check_orphan_processes() == []
