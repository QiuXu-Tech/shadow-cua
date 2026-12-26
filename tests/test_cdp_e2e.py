"""End-to-end tests for direct async CDP backend against fixture_web_app.html."""

from __future__ import annotations

import asyncio
import base64
import io
import pathlib
import sys
import time

from PIL import Image

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "python") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "python"))

from benchmarks.zero_interference import (
    LocalFixtureServer,
    ZeroInterferenceSentinel,
    check_orphan_processes,
)
from shadow_cua.backends.cdp.manager import CdpBrowserBackend
from shadow_cua.protocol import ActionSpec


def _find_el(elements, label: str, role: str | None = None):
    lbl = label.lower()
    for el in elements:
        name = (el.name or "").lower()
        r = (el.role or el.control_type or "").lower()
        if name == lbl and (role is None or role.lower() in r):
            return el
    for el in elements:
        name = (el.name or "").lower()
        r = (el.role or el.control_type or "").lower()
        if lbl in name and (role is None or role.lower() in r):
            return el
    return None


def test_cdp_rich_web_e2e() -> None:
    async def _run() -> None:
        server = LocalFixtureServer().start()
        sentinel = ZeroInterferenceSentinel(hz=500.0).start()
        backend = CdpBrowserBackend()
        try:
            await backend.launch_isolated(url=server.web_fixture_url)
            await asyncio.sleep(0.35)

            obs = await backend.observe()
            assert obs.elements and len(obs.elements) >= 15, f"Expected >=15 DOM elements, got {len(obs.elements)}"
            assert obs.image_b64, "Expected screenshot/screencast frame in observe()"
            raw_img = base64.b64decode(obs.image_b64)
            img = Image.open(io.BytesIO(raw_img))
            assert img.width >= 800 and img.height >= 400

            async def _act(action: str, label: str, text: str | None = None, role: str | None = None):
                cur_obs = await backend.observe(include_screenshot=False)
                el = _find_el(cur_obs.elements, label, role)
                assert el is not None, f"Element {label!r} not found among {[e.name for e in cur_obs.elements]}"
                spec = ActionSpec(
                    action=action,
                    ref_id=el.ref_id,
                    target=el.name,
                    text=text,
                    value=text if action == "select" else None,
                    backend="cdp",
                )
                res = await backend.act(spec)
                assert res.ok, f"CDP act {action} on {label!r} failed: {res.error}"
                assert res.audit is not None
                assert res.audit.agent_stole_focus is False
                assert res.audit.clipboard_mutated is False
                assert res.audit.interfered is False
                return res

            # Form inputs + select + radio + checkbox + submit
            await _act("type_text", "Full Name", text="Grace Hopper")
            await _act("type_text", "Email Address", text="grace@navy.mil")
            await _act("select", "Department", text="security")
            await _act("type_text", "Role", text="Rear Admiral")
            await _act("click", "Priority High")
            await _act("toggle", "Accept Terms")
            await _act("toggle", "Two-Factor Auth")
            await _act("click", "Submit Form", role="button")

            # Counter + Banner
            await _act("click", "+1 Counter", role="button")
            await _act("click", "+1 Counter", role="button")
            await _act("click", "Toggle Banner", role="button")

            # Table filter & row actions
            await _act("click", "Complete T-01", role="button")
            await _act("click", "Select T-02", role="button")
            await _act("select", "Category Filter", text="cdp")

            # Modal confirmation dialog
            await _act("click", "Delete Draft", role="button")
            await asyncio.sleep(0.08)
            await _act("click", "Confirm Delete", role="button")

            # Async delayed button (250ms delay -> dynamic Download Report button)
            await _act("click", "Run Async Job", role="button")
            await asyncio.sleep(0.45)
            await _act("click", "Download Report", role="button")

            # Ground-truth state inspection via window.__BENCH_STATE__
            state = await backend.evaluate("window.__BENCH_STATE__")
            assert state["full_name"] == "Grace Hopper"
            assert state["email"] == "grace@navy.mil"
            assert state["department"] == "security"
            assert state["role"] == "Rear Admiral"
            assert state["priority"] == "high"
            assert state["accept_terms"] is True
            assert state["two_factor"] is True
            assert state["submissions"] == 1
            assert state["counter"] == 2
            assert state["banner_visible"] is True
            assert "T-01" in state["completed_row_ids"]
            assert "T-02" in state["selected_row_ids"]
            assert state["table_category"] == "cdp"
            assert state["modal_open"] is False
            assert state["draft_deleted_count"] == 1
            assert state["async_job_status"] == "completed"
            assert state["report_downloaded"] is True
        finally:
            await backend.close()
            sentinel_rep = sentinel.stop()
            server.close()

        assert sentinel_rep["zero_focus_steals"] is True, f"Sentinel focus steal: {sentinel_rep}"
        assert sentinel_rep["zero_clipboard_mutations"] is True, f"Sentinel clipboard mutation: {sentinel_rep}"

    asyncio.run(_run())
    time.sleep(0.35)
    orphans = check_orphan_processes()
    assert orphans == [], f"Orphan headless browser processes leaked: {orphans}"
