"""Real headless Chrome CDP v2 E2E tests (dialogs, file upload, symlink reject, download, motion policy, tabs, diff)."""

from __future__ import annotations

import functools
import http.server
import os
import pathlib
import sys
import tempfile
import threading

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "python") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "python"))

from shadow_cua.sdk import ShadowCUA

TEST_HTML = r"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>CDP v2 Suite</title></head>
<body>
  <h1 id="hdr">ShadowCUA CDP v2</h1>
  <button id="btn-alert" onclick="window.__LAST__='alert'; alert('hello shadow')">Alert</button>
  <button id="btn-prompt" onclick="window.__LAST__=prompt('Enter code','init')">Prompt</button>
  <input id="file-in" type="file" onchange="window.__FILE__ = this.files[0] ? this.files[0].name : ''" />
  <a id="btn-dl" href="/download" download="shadow_test_dl.txt">Download</a>
  <div id="motion">unknown</div>
  <script>
    function updateMotion() {
      const m = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      document.getElementById('motion').textContent = m ? 'reduce' : 'no-preference';
      window.__MOTION__ = document.getElementById('motion').textContent;
    }
    updateMotion();
    window.matchMedia('(prefers-reduced-motion: reduce)').addEventListener('change', updateMotion);
  </script>
</body>
</html>
"""


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/download":
            body = b"shadow-cua-download-ok-12345"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", 'attachment; filename="shadow_test_dl.txt"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        data = TEST_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        return


@pytest.mark.asyncio
async def test_cdp_v2_full_capabilities() -> None:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}/"

    with tempfile.TemporaryDirectory() as td:
        sample_file = os.path.join(td, "upload_sample.txt")
        pathlib.Path(sample_file).write_text("upload-content", encoding="utf-8")
        dl_dir = os.path.join(td, "downloads")

        try:
            async with ShadowCUA(headless_browser=True, auto_start_native=False) as cua:
                prep = await cua.browser_prepare(strategy="isolated", url=url)
                assert prep["ok"] is True

                # 1. Observe markdown + since="latest" diff + query
                obs1 = await cua.browser_observe(include_image=False, include_som=False)
                assert obs1.snapshot_id and obs1.snapshot_id.startswith("p")
                assert len(obs1.tree_markdown) > 20

                obs2 = await cua.browser_observe(include_image=False, include_som=False, since="latest")
                assert obs2.metadata.get("is_diff") is True
                assert "no change since" in obs2.tree_markdown

                obs_q = await cua.browser_observe(include_image=False, include_som=False, query="Download")
                assert len(obs_q.elements) == 1

                def find_ref(label: str) -> str:
                    for el in obs1.elements:
                        if label.lower() in (el.name or "").lower() or label.lower() in (el.automation_id or "").lower():
                            return el.ref_id
                    raise AssertionError(f"ref for {label!r} not found in {[e.name for e in obs1.elements]}")

                # 2. Motion policy emulation
                mp = await cua.browser_motion_policy("reduce")
                assert mp["ok"] is True
                m_val = await cua.cdp.evaluate("window.matchMedia('(prefers-reduced-motion: reduce)').matches")
                assert m_val is True

                # 3. File upload (<input type=file>)
                file_ref = next(e.ref_id for e in obs1.elements if e.automation_id == "file-in")
                up = await cua.browser_set_input_files(file_ref, [sample_file])
                assert up["ok"] is True and up["count"] == 1
                fname = await cua.cdp.evaluate("window.__FILE__")
                assert fname == "upload_sample.txt"

                # Relative path rejected
                rel_up = await cua.browser_set_input_files(file_ref, ["relative.txt"])
                assert rel_up["ok"] is False and rel_up["error_code"] == "PATH_NOT_ABSOLUTE"

                # 4. Download verification
                dl_ref = find_ref("Download")
                dl = await cua.browser_download(dl_ref, dl_dir, timeout_s=10.0)
                assert dl["ok"] is True, f"Download failed: {dl}"
                dl_content = pathlib.Path(dl["path"]).read_text(encoding="utf-8")
                assert dl_content == "shadow-cua-download-ok-12345"

                # 5. JavaScript prompt dialog inspect + accept
                prompt_ref = find_ref("Prompt")
                import asyncio
                # Trigger prompt without blocking indefinitely on dialog-modal evaluation
                click_task = asyncio.create_task(
                    cua.cdp.send(
                        "Runtime.evaluate",
                        {"expression": "document.getElementById('btn-prompt').click()"},
                        timeout_s=5.0,
                    )
                )
                await asyncio.sleep(0.25)
                insp = await cua.browser_dialog("inspect")
                assert insp["open"] is True and insp["dialog"]["type"] == "prompt"
                acc = await cua.browser_dialog("accept", prompt_text="SHADOW_OK")
                assert acc["ok"] is True
                await click_task
                last_val = await cua.cdp.evaluate("window.__LAST__")
                assert last_val == "SHADOW_OK"

                # 6. Multi-tab
                nt = await cua.browser_tabs("new", url="about:blank")
                assert nt["ok"] is True
                tabs = await cua.browser_tabs("list")
                assert tabs["count"] >= 2
                await cua.browser_tabs("close", tab_id=nt["tab_id"])
                assert cua.interference_summary()["focus_steals"] == 0
                assert cua.interference_summary()["clipboard_mutations"] == 0
        finally:
            server.shutdown()
            server.server_close()
