"""End-to-end tests for real shadow-native.exe against an occluded Win32 fixture app."""

from __future__ import annotations

import asyncio
import base64
import io
import pathlib
import sys
import time

import numpy as np
from PIL import Image
import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "python") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "python"))

from benchmarks.zero_interference import (
    FixtureWin32Handle,
    OccluderWindow,
    ZeroInterferenceSentinel,
    check_orphan_processes,
)

NATIVE_EXE = REPO_ROOT / "crates" / "shadow-native" / "target" / "release" / "shadow-native.exe"


def _find_el(elements: list[dict], name: str, control_type: str | None = None) -> dict | None:
    name_l = name.lower()
    for el in elements:
        if el.get("name", "").lower() == name_l:
            if control_type is None or control_type.lower() in el.get("control_type", "").lower():
                return el
    for el in elements:
        if name_l in el.get("name", "").lower():
            if control_type is None or control_type.lower() in el.get("control_type", "").lower():
                return el
    return None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_native_windows_occluded_e2e() -> None:
    assert NATIVE_EXE.exists(), f"Missing native binary: {NATIVE_EXE}"
    from shadow_cua.native_client import NativeClient

    async def _run() -> None:
        fixture = FixtureWin32Handle.spawn(
            python_exe=sys.executable,
            title="Shadow-CUA E2E Occluded Fixture",
            x=90,
            y=90,
            width=780,
            height=510,
        )
        occluder = None
        sentinel = None
        client = NativeClient(exe_path=str(NATIVE_EXE), allow_fallback=False)

        try:
            occluder = OccluderWindow(fixture.hwnd, fixture.rect).start()
            sentinel = ZeroInterferenceSentinel(target_hwnds={fixture.hwnd, occluder.hwnd}, hz=500.0).start()
            await client.start()

            # 1. ping
            ping_res = await client.ping()
            assert ping_res.get("dpi_aware") is True
            assert ping_res.get("uia_ready") is True

            # 2. audit_state
            st_res = await client.audit_state()
            assert "cursor" in st_res and "foreground_hwnd" in st_res and "clipboard_seq" in st_res

            # 3. list_windows finds our occluded fixture
            win_list = await client.list_windows(include_hidden=False)
            matched = [w for w in win_list if w.hwnd == fixture.hwnd]
            assert len(matched) == 1, f"Fixture hwnd {fixture.hwnd} not found in list_windows"

            # 4. capture_window cold + hot while 100% occluded
            cap1 = await client.capture_window(fixture.hwnd, format="png", max_width=1280, prefer_wgc=True)
            cap2 = await client.capture_window(fixture.hwnd, format="png", max_width=1280, prefer_wgc=True)
            for cap in (cap1, cap2):
                assert cap["backend"] in ("wgc", "print_window")
                raw = base64.b64decode(cap["image_b64"])
                img = Image.open(io.BytesIO(raw))
                assert img.width > 100 and img.height > 100
                arr = np.array(img.convert("RGB"))
                assert float(arr.std()) > 5.0, f"Captured occluded frame looks blank (std={arr.std():.2f})"

            # 5. uia_tree extracts genuine native controls
            tree_res = await client.uia_tree(fixture.hwnd, max_depth=8, max_elements=300, interactive_only=True)
            elements = tree_res.get("elements", [])
            assert len(elements) >= 12, f"Expected >=12 interactive Win32 controls, got {len(elements)}"

            inc_btn = _find_el(elements, "Increment", "Button")
            chk_notify = _find_el(elements, "Enable Notifications", "CheckBox")
            assert inc_btn is not None, f"Increment button missing in UIA tree: {[e['name'] for e in elements]}"
            assert chk_notify is not None, "Enable Notifications checkbox missing in UIA tree"

            prev_hash = cap2["frame_hash"]

            # 6. uia_act: invoke Increment twice, toggle checkbox
            act1 = await client.uia_act(fixture.hwnd, inc_btn["ref_id"], "invoke")
            act2 = await client.uia_act(fixture.hwnd, inc_btn["ref_id"], "invoke")
            act3 = await client.uia_act(fixture.hwnd, chk_notify["ref_id"], "toggle")
            for a in (act1, act2, act3):
                assert a.get("acted") is True

            await asyncio.sleep(0.08)
            app_st = fixture.state()
            assert app_st["counter"] == 2, f"Expected counter==2, got {app_st['counter']}"
            assert app_st["notifications"] is True, "Expected notifications checkbox toggled ON"

            # 7. wait_visual_settle confirms visual frame changed after actions
            settle = await client.wait_visual_settle(
                fixture.hwnd, prev_hash=prev_hash, timeout_ms=1500, settle_ms=100, poll_ms=25
            )
            assert settle.get("settled") is True

            # 8. bg_input: PostMessage click on Decrement + set_text on Username
            dec_btn = _find_el(elements, "Decrement", "Button")
            assert dec_btn is not None
            l, t, r, b = dec_btn["rect"]
            bg1 = await client.bg_input(
                fixture.hwnd,
                action="click",
                x=(l + r) // 2,
                y=(t + b) // 2,
                coord_space="screen",
            )
            assert bg1.get("messages_sent", 0) >= 2

            user_edit = _find_el(elements, "Username", "Edit")
            if user_edit is None:
                edits = [e for e in elements if "edit" in e.get("control_type", "").lower()]
                user_edit = edits[0] if edits else None
            assert user_edit is not None, "Username Edit control not found"
            el_l, el_t, el_r, el_b = user_edit["rect"]
            bg2 = await client.bg_input(
                fixture.hwnd,
                action="set_text",
                x=(el_l + el_r) // 2,
                y=(el_t + el_b) // 2,
                text="ShadowTester",
                coord_space="screen",
            )
            assert bg2.get("messages_sent", 0) >= 1

            await asyncio.sleep(0.08)
            app_st2 = fixture.state()
            assert app_st2["counter"] == 1, f"Expected counter==1 after bg_input Decrement, got {app_st2['counter']}"
            assert app_st2["username"] == "ShadowTester", f"Expected username=='ShadowTester', got {app_st2['username']!r}"

            # 9. Check zero interference from per-RPC audits
            summary = client.interference_summary()
            assert summary.get("focus_steals", 0) == 0, f"Focus steal detected: {summary}"
            assert summary.get("clipboard_mutations", 0) == 0, f"Clipboard mutated: {summary}"
            assert summary.get("interfered", summary.get("interfered_count", 0)) == 0, f"Interference: {summary}"
        finally:
            await client.close()
            sentinel_rep = sentinel.stop() if sentinel else {"zero_focus_steals": True, "zero_clipboard_mutations": True}
            if occluder:
                occluder.close()
            fixture.close()

        assert sentinel_rep["zero_focus_steals"] is True, f"500Hz sentinel detected focus steal: {sentinel_rep}"
        assert sentinel_rep["zero_clipboard_mutations"] is True, f"500Hz sentinel detected clipboard mutation: {sentinel_rep}"

    asyncio.run(_run())
    time.sleep(0.25)
    orphans = check_orphan_processes()
    assert orphans == [], f"Orphan processes leaked after native E2E: {orphans}"
