"""Live zero-interference proof: draw the Claude sunburst logo on a headless Chrome HTML5 Canvas via CDP.

Every single mark on the canvas is drawn stroke-by-stroke via ShadowCUA's direct CDP
`Input.dispatchMouseEvent` pipeline inside an invisible `--headless=new` Chrome instance —
zero host cursor movement, zero focus stealing, zero clipboard mutation.

Run:
    .venv\\Scripts\\python.exe examples\\draw_claude_cdp_canvas.py
"""

from __future__ import annotations

import asyncio
import base64
import functools
import http.server
import json
import math
import statistics
import threading
import time
from pathlib import Path

from shadow_cua.protocol import ActionSpec
from shadow_cua.sdk import ShadowCUA

OUTPUT_PNG = Path(__file__).resolve().parent / "claude_logo_cdp_canvas.png"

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

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>ShadowCUA Headless CDP Paint</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background: #FAF9F5;
    color: #141413;
    font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
    width: 1000px;
    height: 760px;
    overflow: hidden;
    display: flex;
    flex-direction: column;
  }
  .toolbar {
    height: 60px;
    background: #F0EEE6;
    border-bottom: 1px solid #E4E1D6;
    padding: 0 20px;
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .brand { font-size: 16px; font-weight: 700; margin-right: 12px; letter-spacing: -0.02em; }
  .swatch {
    border: 2px solid transparent;
    border-radius: 6px;
    padding: 6px 12px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    color: #fff;
  }
  .swatch.active { border-color: #141413; box-shadow: 0 0 0 2px rgba(20,20,19,0.14); }
  .size-btn {
    border: 1px solid #CFCBC0;
    background: #FAF9F5;
    border-radius: 6px;
    padding: 6px 10px;
    font-size: 12px;
    cursor: pointer;
    color: #141413;
  }
  .size-btn.active { background: #141413; color: #FAF9F5; border-color: #141413; }
  .spacer { flex: 1; }
  .status { font-size: 12px; color: #66635A; font-variant-numeric: tabular-nums; }
  .stage {
    flex: 1;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    position: relative;
  }
  canvas {
    background: #FAF9F5;
    border: 1px solid #E4E1D6;
    border-radius: 14px;
    box-shadow: 0 8px 28px rgba(20,20,19,0.06);
  }
  .caption {
    position: absolute;
    bottom: 18px;
    font-size: 12px;
    color: #8A8578;
    letter-spacing: 0.01em;
  }
</style>
</head>
<body>
  <div class="toolbar">
    <span class="brand">ShadowCUA CDP Canvas</span>
    <button id="c-black" class="swatch active" style="background:#262624" onclick="setColor('#262624', this)">Black</button>
    <button id="c-terra" class="swatch" style="background:#D97757" onclick="setColor('#D97757', this)">Terracotta</button>
    <button id="c-amber" class="swatch" style="background:#E5A04B;color:#141413" onclick="setColor('#E5A04B', this)">Amber</button>
    <button id="s-6" class="size-btn" onclick="setSize(6, this)">6px</button>
    <button id="s-16" class="size-btn active" onclick="setSize(16, this)">16px</button>
    <button id="s-24" class="size-btn" onclick="setSize(24, this)">24px</button>
    <span class="spacer"></span>
    <span id="status" class="status">Color: #262624 | Size: 16px | Strokes: 0</span>
  </div>
  <div class="stage">
    <canvas id="board" width="920" height="640"></canvas>
    <div class="caption">Drawn in headless Chrome via ShadowCUA direct CDP Input.dispatchMouseEvent &middot; 0 host steals</div>
  </div>
<script>
  const canvas = document.getElementById('board');
  const ctx = canvas.getContext('2d');
  const statusEl = document.getElementById('status');
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';

  const state = { color: '#262624', size: 16, drawing: false, strokes: 0, points: 0 };
  window.__PAINT_STATE__ = state;

  function renderStatus() {
    statusEl.textContent = `Color: ${state.color} | Size: ${state.size}px | Strokes: ${state.strokes}`;
  }
  function setColor(c, btn) {
    state.color = c;
    document.querySelectorAll('.swatch').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    renderStatus();
  }
  function setSize(s, btn) {
    state.size = s;
    document.querySelectorAll('.size-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    renderStatus();
  }
  function canvasPos(e) {
    const r = canvas.getBoundingClientRect();
    return [e.clientX - r.left, e.clientY - r.top];
  }
  canvas.addEventListener('mousedown', (e) => {
    const [x, y] = canvasPos(e);
    state.drawing = true;
    state.points += 1;
    ctx.strokeStyle = state.color;
    ctx.fillStyle = state.color;
    ctx.lineWidth = state.size;
    ctx.beginPath();
    ctx.moveTo(x, y);
  });
  canvas.addEventListener('mousemove', (e) => {
    if (!state.drawing) return;
    const [x, y] = canvasPos(e);
    state.points += 1;
    ctx.lineTo(x, y);
    ctx.stroke();
  });
  canvas.addEventListener('mouseup', () => {
    if (!state.drawing) return;
    state.drawing = false;
    state.strokes += 1;
    renderStatus();
  });
</script>
</body>
</html>
"""


def build_claude_strokes(cx: float, cy: float, radius: float) -> list[list[tuple[int, int]]]:
    """Generate tapered organic multi-pass strokes for the iconic Claude sunburst logo."""
    strokes: list[list[tuple[int, int]]] = []
    hub_r = radius * 0.22
    # Solid center fill so there is no pinhole
    strokes.append([(round(cx - 2), round(cy)), (round(cx + 2), round(cy))])
    strokes.append([(round(cx), round(cy - 2)), (round(cx), round(cy + 2))])
    for frac in (0.20, 0.42, 0.65, 0.85, 1.0):
        rr = hub_r * frac
        pts: list[tuple[int, int]] = []
        n = 20
        for i in range(n + 1):
            a = 2.0 * math.pi * (i / n)
            pts.append((round(cx + math.cos(a) * rr), round(cy + math.sin(a) * rr)))
        strokes.append(pts)

    for angle_deg, len_ratio, half_w_deg in CLAUDE_RAYS:
        rad = math.radians(angle_deg)
        ray_len = radius * len_ratio
        bend_dir = 1.0 if (angle_deg % 58 < 29) else -1.0
        for pass_idx in (-1.0, -0.5, 0.0, 0.5, 1.0):
            base_ang = rad + math.radians(pass_idx * half_w_deg * 2.2)
            tip_ang = rad + math.radians(pass_idx * half_w_deg * 0.55)
            r_start = radius * (0.04 if abs(pass_idx) < 0.8 else 0.12)
            r_end = ray_len * (1.0 - 0.04 * abs(pass_idx))
            pts = []
            segs = 10
            for s in range(segs + 1):
                t = s / segs
                rr = r_start + (r_end - r_start) * t
                ang = base_ang + (tip_ang - base_ang) * t + bend_dir * 0.012 * math.sin(math.pi * t)
                pts.append((round(cx + math.cos(ang) * rr), round(cy + math.sin(ang) * rr)))
            strokes.append(pts)
    return strokes


def pct(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * q))))
    return s[idx]


class _SilentHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        data = HTML_PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return


async def main() -> None:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SilentHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}/"

    try:
        async with ShadowCUA(headless_browser=True, auto_start_native=False) as cua:
            await cua.cdp.launch_isolated(url=url, width=1000, height=760, headless=True)
            obs0 = await cua.browser_observe(include_image=False)
            print(f"CDP opened: {len(obs0.elements)} elements in {obs0.tree_ms:.2f}ms")

            # Click "Terracotta" swatch and "16px" brush via semantic element refs
            terra = next((el for el in obs0.elements if el.name.strip().lower() == "terracotta"), None)
            if terra is None:
                raise RuntimeError("Terracotta button not found in CDP observation")
            r_col = await cua.browser_act(ActionSpec(action="click", backend="cdp", ref_id=terra.ref_id, verify=False))
            print(f"Clicked Terracotta ({terra.ref_id}): ok={r_col.ok} {r_col.latency_ms:.2f}ms")

            # Measure exact canvas bounding rect
            rect = await cua.cdp.evaluate(
                "(() => { const r = document.getElementById('board').getBoundingClientRect(); "
                "return {x: r.left, y: r.top, w: r.width, h: r.height}; })()"
            )
            cx = rect["x"] + rect["w"] / 2.0
            cy = rect["y"] + rect["h"] / 2.0
            radius = min(rect["w"], rect["h"]) * 0.37
            strokes = build_claude_strokes(cx, cy, radius)

            t0 = time.perf_counter()
            latencies: list[float] = []
            events_total = 0
            audits = []
            for pts in strokes:
                res = await cua.browser_act(
                    ActionSpec(
                        action="stroke",
                        backend="cdp",
                        points=pts,
                        step_delay_ms=0,
                        verify=False,
                    )
                )
                if not res.ok:
                    raise RuntimeError(f"Stroke failed: {res.error}")
                latencies.append(res.latency_ms)
                events_total += int((res.metadata or {}).get("events", 0))
                if res.audit is not None:
                    audits.append(res.audit)
            total_ms = (time.perf_counter() - t0) * 1000.0

            paint_state = await cua.cdp.evaluate("window.__PAINT_STATE__")
            # Capture crisp full-viewport PNG via CDP Page.captureScreenshot
            shot = await cua.cdp.send("Page.captureScreenshot", {"format": "png"})
            OUTPUT_PNG.write_bytes(base64.b64decode(shot["data"]))

            report = {
                "backend": "cdp_headless_chrome",
                "output_png": str(OUTPUT_PNG),
                "paint_state": paint_state,
                "strokes": len(strokes),
                "events_sent": events_total,
                "stroke_p50_ms": round(pct(latencies, 0.50), 2),
                "stroke_p95_ms": round(pct(latencies, 0.95), 2),
                "stroke_mean_ms": round(statistics.mean(latencies), 2),
                "draw_total_ms": round(total_ms, 2),
                "interference": {
                    "audited_actions": len(audits),
                    "focus_steals": sum(1 for a in audits if a.agent_stole_focus),
                    "clipboard_mutations": sum(1 for a in audits if a.clipboard_mutated),
                    "interfered_count": sum(1 for a in audits if a.interfered),
                    "cursor_moved": any(a.cursor_moved for a in audits),
                },
            }
            print("REPORT:", json.dumps(report, indent=2))
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    asyncio.run(main())
