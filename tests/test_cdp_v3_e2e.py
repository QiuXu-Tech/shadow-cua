"""End-to-end tests for ShadowCUA v3.0 ("Apex") CDP turbo latency, piercing, observability, storage & PDF."""

from __future__ import annotations

import asyncio
import base64
import http.server
import json
import pathlib
import statistics
import sys
import threading
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "python") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "python"))

from benchmarks.zero_interference import check_orphan_processes
from shadow_cua.backends.cdp.manager import CdpBrowserBackend
from shadow_cua.protocol import ActionSpec

MAIN_HTML = r"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>CDP v3 Apex Test</title>
  <style>
    body { font-family: sans-serif; margin: 16px; }
    #f1 { width: 420px; height: 180px; border: 4px solid #333; padding: 8px; margin-top: 12px; }
    button { padding: 8px 14px; margin: 4px; }
  </style>
</head>
<body>
  <h1 id="title">ShadowCUA v3 Apex</h1>
  <div>
    <button id="fast-btn" onclick="window.__CLICKS__ = (window.__CLICKS__ || 0) + 1; document.getElementById('click-count').textContent = String(window.__CLICKS__);">Fast Click</button>
    <span id="click-count">0</span>
    <button id="ping-btn" onclick="doPing()">Ping API</button>
    <button id="log-btn" onclick="console.log('shadow-info-msg', 42); console.error('shadow-err-msg');">Emit Logs</button>
  </div>

  <div id="shadow-host"></div>

  <iframe id="f1" src="/iframe.html"></iframe>

  <script>
    window.__CLICKS__ = 0;
    window.__SHADOW_CLICKS__ = 0;
    window.__PING_RESULT__ = null;

    async function doPing() {
      const resp = await fetch('/api/ping');
      const data = await resp.json();
      window.__PING_RESULT__ = data;
      return data;
    }

    const host = document.getElementById('shadow-host');
    const sr = host.attachShadow({ mode: 'open' });
    sr.innerHTML = `
      <style>button { padding: 8px 12px; } input { padding: 6px; }</style>
      <div style="border: 1px dashed #666; padding: 10px; margin-top: 10px;">
        <button id="sh-btn" type="button">Shadow Action</button>
        <input id="sh-input" type="text" placeholder="Shadow Field" />
      </div>
    `;
    sr.getElementById('sh-btn').addEventListener('click', () => {
      window.__SHADOW_CLICKS__ += 1;
    });
    sr.getElementById('sh-input').addEventListener('input', (e) => {
      window.__SHADOW_VAL__ = e.target.value;
    });
    window.__getShadowValue = () => sr.getElementById('sh-input').value;
  </script>
</body>
</html>
"""

IFRAME_HTML = r"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Child Frame</title>
  <style>
    body { font-family: sans-serif; margin: 12px; }
    button { padding: 8px 12px; }
    input { padding: 6px; margin-left: 8px; }
  </style>
</head>
<body>
  <button id="if-btn" type="button" onclick="window.__IF_CLICKS__ = (window.__IF_CLICKS__ || 0) + 1; parent.__IFRAME_CLICKS__ = window.__IF_CLICKS__;">Frame Action</button>
  <input id="if-input" type="text" placeholder="Frame Field" oninput="window.__IF_VAL__ = this.value; parent.__IFRAME_VAL__ = this.value;" />
  <script>
    window.__IF_CLICKS__ = 0;
    window.__IF_VAL__ = '';
  </script>
</body>
</html>
"""

SECOND_HTML = r"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Storage Restore Page</title></head>
<body><h1>Second Page</h1></body>
</html>
"""


class _V3Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path.startswith("/iframe.html"):
            body = IFRAME_HTML.encode("utf-8")
            ctype = "text/html; charset=utf-8"
        elif self.path.startswith("/second.html"):
            body = SECOND_HTML.encode("utf-8")
            ctype = "text/html; charset=utf-8"
        elif self.path.startswith("/api/ping"):
            body = json.dumps({"ok": True, "pong": "apex"}).encode("utf-8")
            ctype = "application/json"
        else:
            body = MAIN_HTML.encode("utf-8")
            ctype = "text/html; charset=utf-8"

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return s[idx]


def _find_el(elements: list, name: str):
    target = name.lower()
    for el in elements:
        if (el.name or "").lower() == target:
            return el
    for el in elements:
        if target in (el.name or "").lower():
            return el
    return None


def test_cdp_v3_apex_e2e() -> None:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _V3Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{port}"

    async def _run() -> None:
        backend = CdpBrowserBackend()
        try:
            await backend.launch_isolated(url=f"{base_url}/")
            await asyncio.sleep(0.35)

            obs = await backend.observe(include_screenshot=False)

            # 1. Shadow DOM button click + set_value + type_text
            sh_btn = _find_el(obs.elements, "Shadow Action")
            sh_in = _find_el(obs.elements, "Shadow Field")
            assert sh_btn is not None, f"Shadow button not found in {[(e.name, e.extra) for e in obs.elements]}"
            assert sh_in is not None, f"Shadow input not found in {[(e.name, e.extra) for e in obs.elements]}"
            assert sh_btn.extra.get("in_shadow_dom") is True
            assert sh_in.extra.get("in_shadow_dom") is True
            assert sh_btn.extra.get("shadow_path"), "Expected non-empty shadow_path"

            res_sh_click = await backend.act(ActionSpec(action="click", ref_id=sh_btn.ref_id, backend="cdp"))
            assert res_sh_click.ok, res_sh_click.error
            assert await backend.evaluate("window.__SHADOW_CLICKS__") == 1

            res_sh_set = await backend.act(
                ActionSpec(action="set_value", ref_id=sh_in.ref_id, value="shadow-alpha", backend="cdp")
            )
            assert res_sh_set.ok, res_sh_set.error
            assert res_sh_set.new_value == "shadow-alpha"
            assert await backend.evaluate("window.__getShadowValue()") == "shadow-alpha"

            res_sh_type = await backend.act(
                ActionSpec(
                    action="type_text",
                    ref_id=sh_in.ref_id,
                    text="shadow-typed",
                    metadata={"clear_first": True},
                    backend="cdp",
                )
            )
            assert res_sh_type.ok, res_sh_type.error
            assert await backend.evaluate("window.__getShadowValue()") == "shadow-typed"

            # 2. Same-origin iframe button click + set_value
            if_btn = _find_el(obs.elements, "Frame Action")
            if_in = _find_el(obs.elements, "Frame Field")
            assert if_btn is not None, f"Iframe button not found in {[(e.name, e.extra) for e in obs.elements]}"
            assert if_in is not None, f"Iframe input not found in {[(e.name, e.extra) for e in obs.elements]}"
            assert if_btn.extra.get("iframe_path") == ["iframe#f1"], if_btn.extra
            assert if_in.extra.get("iframe_path") == ["iframe#f1"], if_in.extra

            res_if_click = await backend.act(ActionSpec(action="click", ref_id=if_btn.ref_id, backend="cdp"))
            assert res_if_click.ok, res_if_click.error
            assert await backend.evaluate("window.__IFRAME_CLICKS__") == 1

            res_if_set = await backend.act(
                ActionSpec(action="set_value", ref_id=if_in.ref_id, value="frame-beta", backend="cdp")
            )
            assert res_if_set.ok, res_if_set.error
            assert res_if_set.new_value == "frame-beta"
            assert await backend.evaluate("window.__IFRAME_VAL__") == "frame-beta"

            # 3. Console log capture + Network request/status capture
            log_btn = _find_el(obs.elements, "Emit Logs")
            ping_btn = _find_el(obs.elements, "Ping API")
            assert log_btn is not None and ping_btn is not None
            await backend.get_console_logs(clear=True)
            await backend.get_network_logs(clear=True)

            await backend.act(ActionSpec(action="click", ref_id=log_btn.ref_id, backend="cdp"))
            await backend.act(ActionSpec(action="click", ref_id=ping_btn.ref_id, backend="cdp"))
            await asyncio.sleep(0.25)

            clogs = await backend.get_console_logs(limit=50)
            assert any(c["level"] == "log" and "shadow-info-msg" in c["text"] for c in clogs), clogs
            assert any(c["level"] == "error" and "shadow-err-msg" in c["text"] for c in clogs), clogs
            cleared_c = await backend.get_console_logs(clear=True)
            assert len(cleared_c) >= 2
            assert await backend.get_console_logs() == []

            nlogs = await backend.get_network_logs(url_contains="/api/ping", limit=50)
            assert len(nlogs) >= 1, await backend.get_network_logs(limit=50)
            ping_entry = nlogs[-1]
            assert ping_entry["method"] == "GET"
            assert ping_entry["status"] == 200
            assert "json" in ping_entry["mime_type"]
            assert ping_entry["error"] is None
            assert await backend.evaluate("window.__PING_RESULT__") == {"ok": True, "pong": "apex"}

            # 4. Storage state export -> clear -> new page -> restore verified
            await backend.evaluate(
                "document.cookie = 'shadow_session=tok_apex_123; path=/'; "
                "localStorage.setItem('apex_theme', 'obsidian'); "
                "localStorage.setItem('apex_user', 'grace');"
            )
            exported = await backend.export_storage_state()
            assert any(c.get("name") == "shadow_session" and c.get("value") == "tok_apex_123" for c in exported["cookies"]), exported
            assert len(exported["origins"]) == 1 and exported["origins"][0]["origin"] == base_url

            # Clear cookies + localStorage and navigate to /second.html
            await backend.send("Network.clearBrowserCookies")
            await backend.evaluate("localStorage.clear()")
            await backend.navigate(f"{base_url}/second.html")
            assert await backend.evaluate("localStorage.getItem('apex_theme')") is None
            assert "shadow_session=" not in (await backend.evaluate("document.cookie"))

            imported = await backend.import_storage_state(exported)
            assert imported["cookies_set"] >= 1
            assert imported["local_storage_set"] == 2
            assert await backend.evaluate("localStorage.getItem('apex_theme')") == "obsidian"
            assert await backend.evaluate("localStorage.getItem('apex_user')") == "grace"
            assert "shadow_session=tok_apex_123" in (await backend.evaluate("document.cookie"))

            # 5. PDF export
            await backend.navigate(f"{base_url}/")
            pdf_res = await backend.export_pdf(landscape=False, print_background=True)
            pdf_raw = base64.b64decode(pdf_res["pdf_b64"])
            assert pdf_res["bytes"] == len(pdf_raw)
            assert pdf_raw.startswith(b"%PDF-"), f"Bad PDF header: {pdf_raw[:16]!r}"
            assert pdf_res["bytes"] > 500

            # 6. Latency benchmark: 10 clicks verify=False and 10 clicks default verify=True
            obs_bench = await backend.observe(include_screenshot=False)
            fast_btn = _find_el(obs_bench.elements, "Fast Click")
            assert fast_btn is not None

            # Warm-up 2 clicks
            for _ in range(2):
                await backend.act(ActionSpec(action="click", ref_id=fast_btn.ref_id, backend="cdp", verify=False))

            lat_no_verify: list[float] = []
            for _ in range(10):
                t0 = time.perf_counter()
                r = await backend.act(ActionSpec(action="click", ref_id=fast_btn.ref_id, backend="cdp", verify=False))
                lat_no_verify.append((time.perf_counter() - t0) * 1000.0)
                assert r.ok and r.settled is None and r.verify_ms == 0.0
                assert r.audit is not None and r.audit.interfered is False

            lat_verify: list[float] = []
            for _ in range(10):
                t0 = time.perf_counter()
                r = await backend.act(ActionSpec(action="click", ref_id=fast_btn.ref_id, backend="cdp", verify=True))
                lat_verify.append((time.perf_counter() - t0) * 1000.0)
                assert r.ok and r.settled is True
                assert r.audit is not None and r.audit.interfered is False

            lat_loop: list[float] = []
            for _ in range(10):
                t0 = time.perf_counter()
                o = await backend.observe(include_screenshot=True, prefer_hot_frame=True)
                fb = _find_el(o.elements, "Fast Click")
                assert fb is not None
                r = await backend.act(ActionSpec(action="click", ref_id=fb.ref_id, backend="cdp", verify=True))
                lat_loop.append((time.perf_counter() - t0) * 1000.0)
                assert r.ok

            p50_nv, p95_nv = statistics.median(lat_no_verify), _pct(lat_no_verify, 95)
            p50_v, p95_v = statistics.median(lat_verify), _pct(lat_verify, 95)
            p50_loop, p95_loop = statistics.median(lat_loop), _pct(lat_loop, 95)
            print(
                f"\n[CDP v3 Latency] click(verify=False): p50={p50_nv:.2f}ms p95={p95_nv:.2f}ms | "
                f"click(verify=True): p50={p50_v:.2f}ms p95={p95_v:.2f}ms | "
                f"full_loop(obs+click, verify=True): p50={p50_loop:.2f}ms p95={p95_loop:.2f}ms"
            )
            assert p50_nv < 25.0, f"verify=False click p50 too slow: {p50_nv:.2f}ms"
            assert p50_v < 25.0, f"verify=True click p50 too slow: {p50_v:.2f}ms"
        finally:
            await backend.close()
            server.shutdown()
            server.server_close()

    asyncio.run(_run())
    time.sleep(0.35)
    orphans = check_orphan_processes()
    assert orphans == [], f"Orphan headless browser processes leaked: {orphans}"
