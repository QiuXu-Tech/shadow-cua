"""End-to-end test on REAL Windows 11 Paint (Microsoft.Paint 11.2609+).

Demonstrates BOTH ShadowCUA v2 superpowers:
1. Default `delivery_mode="background"` cleanly detects WinUI 3 `DesktopChildSiteBridge`
   as `BACKGROUND_UNAVAILABLE` instead of silently dropping strokes or stealing focus.
2. Explicit opt-in `delivery_mode="foreground", allow_foreground=True` (with RAII
   cursor/foreground restoration and Skydive-style Human-Priority Preemption) draws
   the bold 12-ray Claude sunburst logo right on Windows 11 Paint's real canvas,
   captures the finished screenshot via WGC/PrintWindow, and closes Paint cleanly.

Run:
    .venv\\Scripts\\python.exe examples\\draw_claude_win11_paint.py
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import statistics
import time
from pathlib import Path

import numpy as np
from PIL import Image

from shadow_cua.protocol import ActionSpec
from shadow_cua.sdk import ShadowCUA

OUTPUT_PNG = Path(__file__).resolve().parent / "claude_logo_win11_paint.png"

CLAUDE_RAYS = [
    (0, 0.96, 2.7),
    (29, 0.78, 2.4),
    (58, 1.02, 2.9),
    (89, 0.80, 2.5),
    (119, 0.98, 2.8),
    (149, 0.76, 2.3),
    (180, 0.96, 2.7),
    (211, 0.81, 2.5),
    (241, 1.01, 2.9),
    (271, 0.79, 2.4),
    (301, 0.97, 2.8),
    (331, 0.81, 2.5),
]


def find_white_canvas_bbox(img: Image.Image) -> tuple[int, int, int, int]:
    arr = np.asarray(img.convert("RGB"))
    h, w, _ = arr.shape
    white = (arr[:, :, 0] >= 250) & (arr[:, :, 1] >= 250) & (arr[:, :, 2] >= 250)
    top_search = int(h * 0.22)
    sub = white[top_search:, :]
    ys = np.where(sub.mean(axis=1) > 0.35)[0]
    if len(ys) == 0:
        return (int(w * 0.2), int(h * 0.28), int(w * 0.8), int(h * 0.85))
    y0 = top_search + int(ys[0])
    y1 = top_search + int(ys[-1])
    mid = white[y0:y1, :]
    xs = np.where(mid.mean(axis=0) > 0.70)[0]
    if len(xs) == 0:
        return (int(w * 0.2), y0, int(w * 0.8), y1)
    return (int(xs[0]), y0, int(xs[-1]), y1)


def build_claude_strokes(cx: float, cy: float, radius: float) -> list[list[tuple[int, int]]]:
    """Compact bold 12-ray Claude sunburst strokes matched to a ~26-30px rounded brush."""
    strokes: list[list[tuple[int, int]]] = []
    # Dense center hub fill so the core is completely solid with no hollow rings.
    for frac in (0.04, 0.09, 0.14):
        rr = radius * frac
        pts = [
            (round(cx + math.cos(2.0 * math.pi * i / 12) * rr), round(cy + math.sin(2.0 * math.pi * i / 12) * rr))
            for i in range(13)
        ]
        strokes.append(pts)

    # 12 bold asymmetric rounded rays radiating cleanly from the center hub.
    for angle_deg, len_ratio, _half_w_deg in CLAUDE_RAYS:
        rad = math.radians(angle_deg)
        ray_len = radius * len_ratio
        r_start = radius * 0.02
        pts = []
        for s in range(6):
            t = s / 5.0
            rr = r_start + (ray_len - r_start) * t
            pts.append((round(cx + math.cos(rad) * rr), round(cy + math.sin(rad) * rr)))
        strokes.append(pts)
    return strokes


async def wait_cursor_stable(cua: ShadowCUA, *, max_wait_s: float = 5.0) -> dict:
    """Wait briefly until the physical cursor stays idle so preemption does not misfire."""
    deadline = time.monotonic() + max_wait_s
    prev = await cua.audit_state()
    while time.monotonic() < deadline:
        await asyncio.sleep(0.25)
        cur = await cua.audit_state()
        if cur["cursor"] == prev["cursor"]:
            return cur
        prev = cur
    return prev


async def main() -> None:
    async with ShadowCUA(auto_start_native=True) as cua:
        wins = await cua.list_windows()
        existing = next(
            (w for w in wins if "mspaint" in (w.process_name or "").lower() or w.class_name == "MSPaintApp"),
            None,
        )
        launched = False
        if existing is not None:
            hwnd = existing.hwnd
            pid = existing.pid
        else:
            sp = await cua.launch_app("mspaint.exe", timeout_ms=12000, send_to_back=True)
            hwnd = int(sp["hwnd"])
            pid = int(sp["pid"])
            launched = True
            await asyncio.sleep(1.5)

        try:
            audit_initial = await wait_cursor_stable(cua)
            # 1. Default background capability probe -> MUST refuse raw PostMessage on WinUI3 canvas
            cap = await cua.detect_bg_capability(hwnd)
            bg_refuse = await cua.act(
                ActionSpec(
                    action="stroke",
                    hwnd=hwnd,
                    points=[(600, 500), (700, 600)],
                    delivery_mode="background",
                    verify=False,
                ),
                require_approval=False,
            )
            print("BG_CAPABILITY:", json.dumps(cap, ensure_ascii=False))
            print("DEFAULT_BG_STROKE_RESULT:", json.dumps({"ok": bg_refuse.ok, "error_code": bg_refuse.error_code, "error": bg_refuse.error}, ensure_ascii=False))

            # 2. Probe full UIA tree for Paint's Orange swatch and brush-size Slider (RangeValuePattern).
            obs = await cua.observe(
                hwnd,
                include_image=True,
                include_som=False,
                interactive_only=False,
                prefer_fast_win32=False,
                max_depth=14,
                max_elements=500,
                image_format="png",
                max_width=1920,
            )
            orange = next((e for e in obs.elements if e.name.strip() == "橙色" or e.name.strip().lower() == "orange"), None)
            fg_after_uia = audit_initial["foreground_hwnd"]
            if orange is not None:
                r_col = await cua.native.uia_act(
                    hwnd,
                    orange.ref_id,
                    "invoke",
                    restore_focus_if_stolen=True,
                )
                print("UIA_ORANGE:", json.dumps(r_col, ensure_ascii=False))
                await asyncio.sleep(0.25)
                fg_after_uia = (await cua.audit_state())["foreground_hwnd"]

            # 2b. Set bold brush size cleanly via UIA RangeValuePattern (fallback: slider click).
            size_slider = next(
                (
                    e
                    for e in obs.elements
                    if (e.control_type or "").lower() == "slider"
                    and "range" in [p.lower() for p in (e.patterns or [])]
                    and (e.name.strip() in ("大小", "Size") or (e.value or "").endswith(("像素", "px")))
                ),
                None,
            )
            brush_method = "none"
            brush_value_before = size_slider.value if size_slider else None
            brush_value_after = None
            target_brush_px = 28
            if size_slider is not None:
                try:
                    r_size = await cua.native.uia_act(
                        hwnd,
                        size_slider.ref_id,
                        "range_set",
                        value=str(target_brush_px),
                        restore_focus_if_stolen=True,
                    )
                    brush_method = f"uia_range_set:{target_brush_px}"
                    brush_value_after = r_size.get("new_value")
                    print("UIA_BRUSH_SIZE:", json.dumps(r_size, ensure_ascii=False))
                except Exception as exc:
                    print("UIA_BRUSH_SIZE_ERR:", repr(exc))
            if brush_method == "none":
                # Fallback: click directly on the left size slider track around 0.44 height.
                sl_x = int(obs.orig_width * 0.023)
                sl_y = int(obs.orig_height * 0.44)
                await cua.act(
                    ActionSpec(
                        action="click",
                        hwnd=hwnd,
                        x=sl_x,
                        y=sl_y,
                        coord_space="window",
                        delivery_mode="foreground",
                        allow_foreground=True,
                        verify=False,
                    ),
                    require_approval=False,
                )
                brush_method = f"slider_click_fallback:{sl_x},{sl_y}"
            await asyncio.sleep(0.2)

            # Re-read actual slider text after range_set to log exact Paint pixel width
            obs_post_size = await cua.observe(
                hwnd,
                include_image=False,
                include_som=False,
                interactive_only=False,
                prefer_fast_win32=False,
                max_depth=10,
                max_elements=120,
            )
            sl_after = next(
                (
                    e
                    for e in obs_post_size.elements
                    if (e.control_type or "").lower() == "slider"
                    and (e.name.strip() in ("大小", "Size") or (e.value or "").endswith(("像素", "px")))
                ),
                None,
            )
            if sl_after is not None:
                brush_value_after = sl_after.value

            # Locate canvas area in original window pixels
            img0 = Image.open(io.BytesIO(base64.b64decode(obs.image_b64)))
            cx0, cy0, cx1, cy1 = find_white_canvas_bbox(img0)
            sx = obs.orig_width / max(1, obs.width)
            sy = obs.orig_height / max(1, obs.height)
            w_cx0, w_cy0, w_cx1, w_cy1 = cx0 * sx, cy0 * sy, cx1 * sx, cy1 * sy
            cx = (w_cx0 + w_cx1) / 2.0
            cy = (w_cy0 + w_cy1) / 2.0
            radius = min(w_cx1 - w_cx0, w_cy1 - w_cy0) * 0.34
            strokes = build_claude_strokes(cx, cy, radius)

            # 3. Opt-in foreground escalation (with RAII cursor/foreground restore + human preemption!)
            audit_before = await wait_cursor_stable(cua)
            t0 = time.perf_counter()
            latencies: list[float] = []
            preempted = False
            for pts in strokes:
                res = await cua.act(
                    ActionSpec(
                        action="stroke",
                        hwnd=hwnd,
                        points=pts,
                        step_delay_ms=1,
                        coord_space="window",
                        delivery_mode="foreground",
                        allow_foreground=True,
                        verify=False,
                    ),
                    require_approval=False,
                )
                latencies.append(res.latency_ms)
                if res.human_preempted:
                    preempted = True
                    break
            total_ms = (time.perf_counter() - t0) * 1000.0
            audit_after = await cua.audit_state()

            await asyncio.sleep(0.4)
            cap_final = await cua.native.capture_window(hwnd, format="png", max_width=1920, prefer_wgc=True)
            OUTPUT_PNG.write_bytes(base64.b64decode(cap_final["image_b64"]))

            print(
                "REPORT:",
                json.dumps(
                    {
                        "output_png": str(OUTPUT_PNG),
                        "capture_backend": cap_final["backend"],
                        "brush_method": brush_method,
                        "brush_value_before": brush_value_before,
                        "brush_value_after": brush_value_after,
                        "radius_px": round(radius, 1),
                        "strokes": len(strokes),
                        "human_preempted": preempted,
                        "stroke_p50_ms": round(statistics.median(latencies), 2) if latencies else 0,
                        "draw_total_ms": round(total_ms, 2),
                        "fg_initial_before_uia": audit_initial["foreground_hwnd"],
                        "fg_after_uia": fg_after_uia,
                        "fg_before_strokes": audit_before["foreground_hwnd"],
                        "fg_after": audit_after["foreground_hwnd"],
                        "fg_restored_after_strokes": audit_before["foreground_hwnd"] == audit_after["foreground_hwnd"],
                        "fg_restored_end_to_end": audit_initial["foreground_hwnd"] == audit_after["foreground_hwnd"],
                        "cursor_before": audit_before["cursor"],
                        "cursor_after": audit_after["cursor"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            )
        finally:
            if launched:
                await cua.kill_app(pid=pid, hwnd=hwnd, force=True)


if __name__ == "__main__":
    asyncio.run(main())
