"""Tests for ShadowCUA v2 core capabilities (diff, revision lock, zoom, run_steps, verify_state, run_script, recorder, health_report)."""

from __future__ import annotations

import pathlib
import sys
import tempfile

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "python") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "python"))

from shadow_cua.protocol import Observation, UIElement
from shadow_cua.recorder import TrajectoryRecorder
from shadow_cua.sdk import ShadowCUA
from shadow_cua.snapshot_store import SnapshotStore
from shadow_cua.steps_engine import ScriptRunner
from shadow_cua.verifier import evaluate_predicate, verify_state_loop


def _make_elements(n: int = 30, value_0: str = "hello") -> list[UIElement]:
    out = []
    for i in range(n):
        out.append(
            UIElement(
                ref_id=f"uia:100:{i+1}",
                name=f"Control {i+1}",
                control_type="Edit" if i == 0 else "Button",
                value=value_0 if i == 0 else None,
                patterns=["value"] if i == 0 else ["invoke"],
                window_rel_rect=(10, 40 * i, 120, 30),
                rect=(110, 100 + 40 * i, 230, 130 + 40 * i),
                depth=1,
            )
        )
    return out


def test_snapshot_store_diff_and_revision_lock() -> None:
    store = SnapshotStore()
    els1 = _make_elements(30, value_0="alpha")
    s1 = store.record("hwnd:100", els1, prefix="s")
    assert s1["ui_tree_revision"] == 1
    assert not s1["is_diff"]
    full_len = len(s1["tree_markdown"])

    # Unchanged re-read with since="latest" -> revision unchanged, compact "no change" diff
    s2 = store.record("hwnd:100", els1, prefix="s", since="latest")
    assert s2["ui_tree_revision"] == 1
    assert s2["is_diff"] is True
    assert s2["since_status"] == "ok"
    assert "no change since" in s2["tree_markdown"]
    assert len(s2["tree_markdown"]) < full_len * 0.15

    # One element changes -> revision increments, diff shows only ~ [1] row
    els3 = _make_elements(30, value_0="beta")
    s3 = store.record("hwnd:100", els3, prefix="s", since="latest")
    assert s3["ui_tree_revision"] == 2
    assert s3["is_diff"] is True
    assert "~ [1]" in s3["tree_markdown"]
    assert len(s3["tree_markdown"]) < full_len * 0.25

    # Optimistic revision lock rejects stale revision 1
    ok_old, err_old = store.validate_revision("hwnd:100", 1)
    assert not ok_old and "STALE_REVISION" in (err_old or "")
    ok_cur, _ = store.validate_revision("hwnd:100", 2)
    assert ok_cur

    # Single-use capture_id check
    cid = store.register_capture("hwnd:100", scale_x=2.0, scale_y=2.0, orig_width=1000, orig_height=800)
    ok1, _, _ = store.consume_capture(cid, "hwnd:100")
    ok2, err2, _ = store.consume_capture(cid, "hwnd:100")
    assert ok1 is True
    assert ok2 is False and err2 == "CAPTURE_ID_CONSUMED"

    # Zoom coordinate translation
    store.set_zoom_context("hwnd:100", crop_rect_orig=(200, 100, 600, 500), width=400, height=400, orig_width=1000, orig_height=800)
    xy, zerr = store.translate_from_zoom("hwnd:100", 100, 200)
    assert zerr is None and xy == (300, 300)

    # Stale token recovery by unique (role, name)
    token = s1["elements"][4].extra["element_token"]
    els_reindexed = [e.model_copy(update={"ref_id": f"uia:100:NEW_{i}"}) for i, e in enumerate(els3)]
    recovered, was_recov, rerr = store.resolve_token(token, current_elements=els_reindexed)
    assert rerr is None and was_recov is True and recovered is not None and recovered.name == "Control 5"


@pytest.mark.asyncio
async def test_verify_state_tristate() -> None:
    els = _make_elements(5, value_0="ready")
    obs_partial = Observation(hwnd=1, elements=els, metadata={"elements_complete": False})
    obs_full = Observation(hwnd=1, elements=els, metadata={"elements_complete": True})

    # Absence on incomplete tree MUST be unknown, NEVER satisfied!
    r_unk = evaluate_predicate({"role": "button", "name": "Missing", "gone": True}, obs_partial, elements_complete=False)
    assert r_unk.status == "unknown"

    r_sat = evaluate_predicate({"role": "button", "name": "Missing", "gone": True}, obs_full, elements_complete=True)
    assert r_sat.status == "satisfied"

    r_val = evaluate_predicate({"role": "edit", "name": "Control 1", "value_equals": "ready"}, obs_full, elements_complete=True)
    assert r_val.status == "satisfied"

    async def _obs_cb():
        return obs_full, (100, 100, 900, 600), True

    rep = await verify_state_loop(
        _obs_cb,
        [
            {"role": "edit", "name": "Control 1", "value_equals": "ready"},
            {"window": {"bounds": {"x": 100, "y": 100, "width": 800, "height": 500, "tolerance_px": 5}}},
        ],
        timeout_ms=500,
        stable_samples=2,
        poll_ms=20,
    )
    assert rep.ok is True and rep.status == "satisfied" and rep.stable_samples_achieved == 2


@pytest.mark.asyncio
async def test_run_script_sandbox_and_budget() -> None:
    class _FakeSdk:
        async def list_windows(self):
            return [{"hwnd": 1}, {"hwnd": 2}]

    runner = ScriptRunner(_FakeSdk())

    # Allowed loop + branch
    ok_res = await runner.run(
        "wins = await cua.list_windows()\n"
        "total = 0\n"
        "for w in wins:\n"
        "    total += w['hwnd']\n"
        "return total\n"
    )
    assert ok_res["ok"] is True and ok_res["result"] == 3 and ok_res["calls_made"] == 1

    # Forbidden import rejected by AST validator
    bad_imp = await runner.run("import os\nreturn os.name\n")
    assert bad_imp["ok"] is False and bad_imp["error_code"] == "SANDBOX_REJECTED"

    # Forbidden open() rejected
    bad_open = await runner.run("return open('x')\n")
    assert bad_open["ok"] is False and bad_open["error_code"] == "SANDBOX_REJECTED"

    # Forbidden dunder traversal rejected
    bad_dunder = await runner.run("return ().__class__.__bases__\n")
    assert bad_dunder["ok"] is False and bad_dunder["error_code"] == "SANDBOX_REJECTED"

    # Call budget enforced
    bad_budget = await runner.run("for _ in range(5):\n    await cua.list_windows()\n", max_calls=2)
    assert bad_budget["ok"] is False and "max_calls" in bad_budget["error"]


def test_trajectory_recorder_redaction() -> None:
    with tempfile.TemporaryDirectory() as td:
        rec = TrajectoryRecorder()
        st = rec.start(td, redact_values=True, record_video=False)
        assert st.active is True
        turn_path = rec.record_turn(
            action={"action": "set_value", "text": "super-secret", "is_password": True},
            result={"ok": True, "password": "pw123"},
        )
        assert turn_path is not None
        content = pathlib.Path(turn_path).read_text(encoding="utf-8")
        assert "super-secret" not in content
        assert "pw123" not in content
        assert "***REDACTED***" in content
        stopped = rec.stop()
        assert stopped.active is False and stopped.turn_count == 1


@pytest.mark.asyncio
async def test_health_report_and_screen_size_and_debug_info() -> None:
    async with ShadowCUA(auto_start_native=True) as cua:
        hr = await cua.health_report()
        assert hr["ok"] is True
        assert hr["version"] == "2.0.0"
        assert hr["dpi_aware"] is True
        assert hr["wgc_available"] is True
        assert hr["uia_ready"] is True
        assert hr["screen"]["width"] > 0 and hr["screen"]["height"] > 0
        assert hr["zero_interference"] is True

        wins = await cua.list_windows()
        assert len(wins) >= 1
        dbg = await cua.debug_window_info(hwnd=wins[0].hwnd)
        assert dbg["hwnd"] == wins[0].hwnd
        assert "bg_capability" in dbg
