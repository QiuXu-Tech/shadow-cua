"""Unit tests for protocol models, grounding (SoM/diff/hybrid), safety, VLM, and static scan."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import pathlib
import sys

import numpy as np
from PIL import Image

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "python") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "python"))

from benchmarks.zero_interference import static_scan_forbidden_apis
from shadow_cua.grounding.diff import diff_frames
from shadow_cua.grounding.hybrid import TripleAnchorGrounder
from shadow_cua.grounding.som import render_som
from shadow_cua.protocol import (
    ActionResult,
    ActionSpec,
    BatchActionSpec,
    GroundingCandidate,
    InterferenceAudit,
    Observation,
    SafetyDecision,
    UIElement,
    WindowInfo,
)
from shadow_cua.safety import InterruptController, SafetyPolicy
from shadow_cua.vlm.providers import LocalDeterministicProvider


def _make_sample_png(width: int = 400, height: int = 300, color: tuple[int, int, int] = (24, 32, 48)) -> bytes:
    img = Image.new("RGB", (width, height), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_elements() -> list[UIElement]:
    return [
        UIElement(
            ref_id="uia:1",
            runtime_id=[1, 10],
            name="Submit Form",
            automation_id="210",
            control_type="Button",
            class_name="Button",
            rect=[120, 120, 230, 152],
            window_rel_rect=[40, 40, 110, 32],
            enabled=True,
            offscreen=False,
            patterns=["Invoke"],
            depth=2,
            som_id=1,
            role="button",
        ),
        UIElement(
            ref_id="uia:2",
            runtime_id=[1, 11],
            name="Username",
            automation_id="201",
            control_type="Edit",
            class_name="Edit",
            rect=[120, 170, 320, 196],
            window_rel_rect=[40, 90, 200, 26],
            enabled=True,
            offscreen=False,
            value="",
            patterns=["Value"],
            depth=2,
            som_id=2,
            role="textbox",
        ),
        UIElement(
            ref_id="uia:3",
            runtime_id=[1, 12],
            name="Enable Notifications",
            automation_id="220",
            control_type="CheckBox",
            class_name="Button",
            rect=[120, 210, 290, 234],
            window_rel_rect=[40, 130, 170, 24],
            enabled=True,
            offscreen=False,
            toggle_state="off",
            patterns=["Toggle"],
            depth=2,
            som_id=3,
            role="checkbox",
        ),
        UIElement(
            ref_id="uia:4",
            runtime_id=[1, 13],
            name="Region",
            automation_id="240",
            control_type="ComboBox",
            class_name="ComboBox",
            rect=[120, 250, 300, 276],
            window_rel_rect=[40, 170, 180, 26],
            enabled=True,
            offscreen=False,
            value="us-east",
            patterns=["ExpandCollapse", "Selection", "Value"],
            depth=2,
            som_id=4,
            role="combobox",
        ),
    ]


def _make_obs() -> Observation:
    png_b64 = base64.b64encode(_make_sample_png()).decode("ascii")
    return Observation(
        backend="uia",
        hwnd=999,
        title="Test Window",
        width=400,
        height=300,
        orig_width=400,
        orig_height=300,
        scale_x=1.0,
        scale_y=1.0,
        frame_hash="deadbeef",
        image_b64=png_b64,
        elements=_make_elements(),
    )


def test_protocol_models_roundtrip() -> None:
    audit = InterferenceAudit(
        cursor_before=[100, 200],
        cursor_after=[100, 200],
        fg_before=12345,
        fg_after=12345,
        clipboard_seq_before=9,
        clipboard_seq_after=9,
        agent_stole_focus=False,
        clipboard_mutated=False,
        interfered=False,
    )
    assert audit.interfered is False
    win = WindowInfo(
        hwnd=999,
        pid=4321,
        title="Test Window",
        class_name="TestClass",
        process_name="test.exe",
        rect=[0, 0, 800, 600],
        dpi=96,
        scale=1.0,
        visible=True,
        minimized=False,
        elevated=False,
    )
    obs = _make_obs()
    assert Observation.model_validate(obs.model_dump()).hwnd == win.hwnd

    action = ActionSpec(action="click", target="Submit Form", backend="auto")
    batch = BatchActionSpec(actions=[action], stop_on_error=True)
    assert len(batch.actions) == 1

    res = ActionResult(ok=True, action=action.action, backend_used="uia", audit=audit, latency_ms=2.5)
    assert res.ok and not res.audit.interfered

    sd = SafetyDecision(risk="read", allowed=True, requires_approval=False, reason="read-only")
    assert sd.allowed

    gc = GroundingCandidate(
        element=obs.elements[0],
        ref_id="uia:1",
        som_id=1,
        method="semantic_exact",
        score=0.99,
        center=[175, 136],
        window_rel_center=[95, 56],
        reason="exact match",
    )
    assert gc.score > 0.9


def test_som_overlay_rendering() -> None:
    png_b64 = base64.b64encode(_make_sample_png()).decode("ascii")
    elements = _make_elements()
    res = render_som(elements, image_b64=png_b64)
    assert res.image_b64 is not None
    raw = base64.b64decode(res.image_b64)
    img = Image.open(io.BytesIO(raw))
    assert img.size == (400, 300)
    assert res.manifest and "Submit Form" in res.manifest
    assert len(res.marks) == 4 if hasattr(res, "marks") else len(res.elements) == 4


def test_frame_diff_detection() -> None:
    img_a = _make_sample_png(320, 240, (10, 10, 10))
    arr = np.array(Image.new("RGB", (320, 240), (10, 10, 10)))
    arr[120:200, 180:280, :] = 250
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="PNG")
    img_b = buf.getvalue()

    same = diff_frames(img_a, img_a)
    changed = diff_frames(img_a, img_b)
    assert same.changed is False
    assert changed.changed is True
    assert changed.diff_ratio > 0.0
    assert len(changed.changed_bboxes) >= 1


def test_triple_anchor_grounder() -> None:
    obs = _make_obs()
    grounder = TripleAnchorGrounder()

    c_exact = grounder.ground(obs, target="Submit Form")
    assert c_exact is not None and c_exact.ref_id == "uia:1"

    c_fuzzy = grounder.ground(obs, target="enable notif")
    assert c_fuzzy is not None and c_fuzzy.ref_id == "uia:3"

    c_som = grounder.ground(obs, som_id=2)
    assert c_som is not None and c_som.ref_id == "uia:2"

    c_ref = grounder.ground(obs, ref_id="uia:4")
    assert c_ref is not None and c_ref.ref_id == "uia:4"

    c_coord = grounder.resolve_coord(obs, 95, 56)
    assert c_coord is not None


def test_safety_policy_and_interrupt_controller() -> None:
    policy = SafetyPolicy()

    d_read = policy.evaluate(ActionSpec(action="screenshot"))
    assert d_read.risk == "read"
    assert d_read.allowed is True

    d_write = policy.evaluate(ActionSpec(action="type_text", target="Username", text="alice"))
    assert d_write.risk in ("safe_write", "read")

    d_high = policy.evaluate(ActionSpec(action="click", target="Delete Production Database"))
    assert d_high.risk == "high_risk"
    assert d_high.requires_approval is True

    async def _check_approval() -> bool:
        action = ActionSpec(action="click", target="Format Disk")
        decision = policy.evaluate(action)
        wait_task = asyncio.create_task(policy.request_approval(decision, timeout_s=2.0))
        await asyncio.sleep(0.05)
        pending = policy.pending_approvals()
        assert len(pending) == 1
        app_id = pending[0]["approval_id"]
        assert policy.resolve_approval(app_id, approved=True) is True
        return bool(await asyncio.wait_for(wait_task, timeout=1.0))

    assert asyncio.run(_check_approval()) is True

    ic = InterruptController()
    assert not ic.is_paused
    ic.pause()
    assert ic.is_paused
    ic.resume()
    assert not ic.is_paused
    ic.inject_steering("click Submit Form")
    msgs = ic.drain_steering()
    assert any("Submit Form" in str(m) for m in msgs)
    ic.abort()
    assert ic.is_aborted


def test_local_deterministic_provider() -> None:
    provider = LocalDeterministicProvider()
    obs = _make_obs()

    async def _run():
        return await provider.plan_next_step("click Submit Form", obs, [])

    decision = asyncio.run(_run())
    assert decision.action is not None
    assert decision.action.action == "click"
    assert decision.action.ref_id == "uia:1" or decision.action.target == "Submit Form"


def test_static_zero_interference_scan() -> None:
    report = static_scan_forbidden_apis()
    assert report["files_scanned"] > 0, "Expected Rust/Python source files to be scanned"
    assert report["code_hits"] == [], (
        f"Forbidden API calls found in source:\n{json.dumps(report['code_hits'], indent=2)}"
    )
