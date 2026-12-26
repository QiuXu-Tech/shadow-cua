"""Live E2E proof suite for ShadowCUA v3.0 ("Apex") on Windows 11.

Verifies:
1. Offline occluded WinRT OCR + `click_text` zero-interference action.
2. Pure-Win32 `win32_fast` tree speed (<15 ms median) vs UIA and `w32:` mutations.
3. Simultaneous parallel orchestration across 2 occluded Win32 windows + 1 headless CDP page.
4. `health_report` warm TTL cache (<50 ms, `cached is True`).
5. `restore_focus_if_stolen=True` option safety on occluded Win32 windows.
"""

from __future__ import annotations

import asyncio
import pathlib
import statistics
import sys
import time

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "python") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "python"))

from benchmarks.zero_interference import (
    FixtureWin32Handle,
    LocalFixtureServer,
    OccluderWindow,
    ZeroInterferenceSentinel,
)
from shadow_cua.protocol import ActionSpec
from shadow_cua.sdk import ShadowCUA


def _find_el(elements: list, name: str, ct: str | None = None):
    nl = name.lower()
    for el in elements:
        en = (el.name or "").lower()
        ec = (el.control_type or "").lower()
        if en == nl and (ct is None or ct.lower() in ec):
            return el
    for el in elements:
        en = (el.name or "").lower()
        ec = (el.control_type or "").lower()
        if nl in en and (ct is None or ct.lower() in ec):
            return el
    return None


@pytest.mark.asyncio
async def test_winrt_ocr_and_click_text_on_occluded_win32() -> None:
    fx = FixtureWin32Handle.spawn(
        sys.executable,
        title="Shadow-CUA v3 OCR Target",
        x=60,
        y=60,
        width=780,
        height=510,
    )
    occ = OccluderWindow(fx.hwnd, fx.rect).start()
    sentinel = ZeroInterferenceSentinel(target_hwnds={fx.hwnd, occ.hwnd}, hz=500.0).start()
    try:
        async with ShadowCUA(auto_start_native=True) as cua:
            # Default `lang="auto"` uses the host user-profile language (zh-Hans-CN on CN Windows 11).
            ocr_auto = await cua.ocr_window(fx.hwnd, lang="auto")
            text_auto = str(ocr_auto.get("text") or "")
            assert ocr_auto.get("word_count", 0) > 0, ocr_auto
            assert "submit form" in text_auto.lower(), f"Missing 'Submit Form' in auto OCR text: {text_auto!r}"
            assert "counter" in text_auto.lower(), f"Missing 'Counter' in auto OCR text: {text_auto!r}"

            # Explicit `lang="en-US"` accurately recognizes English button labels like "Increment".
            ocr_en = await cua.ocr_window(fx.hwnd, lang="en-US")
            text_en = str(ocr_en.get("text") or "")
            assert ocr_en.get("word_count", 0) > 0, ocr_en
            assert "increment" in text_en.lower(), f"Missing 'Increment' in en-US OCR text: {text_en!r}"
            assert "submit form" in text_en.lower(), f"Missing 'Submit Form' in en-US OCR text: {text_en!r}"
            assert "counter" in text_en.lower(), f"Missing 'Counter' in en-US OCR text: {text_en!r}"

            lines = ocr_en.get("lines") or []
            assert len(lines) > 0
            words = [w for ln in lines for w in (ln.get("words") or [])]
            assert len(words) > 0
            for w in words:
                assert len(w.get("rect") or []) == 4
                assert len(w.get("window_rel_rect") or []) == 4

            click_res = await cua.click_text("Increment", hwnd=fx.hwnd, lang="en-US")
            assert click_res.get("ok") is True, click_res
            # PostMessageW is delivered asynchronously to the fixture message pump.
            counter = 0
            for _ in range(20):
                counter = fx.state()["counter"]
                if counter == 1:
                    break
                await asyncio.sleep(0.03)
            assert counter == 1, f"Expected counter == 1 after click_text, got {counter}"

            summary = cua.interference_summary()
            assert summary["focus_steals"] == 0, summary
            assert summary["clipboard_mutations"] == 0, summary
    finally:
        rep = sentinel.stop()
        occ.close()
        fx.close()

    assert rep["zero_focus_steals"] is True, rep
    assert rep["zero_clipboard_mutations"] is True, rep


@pytest.mark.asyncio
async def test_win32_fast_tree_speed_and_accuracy() -> None:
    fx = FixtureWin32Handle.spawn(
        sys.executable,
        title="Shadow-CUA v3 FastTree Target",
        x=90,
        y=90,
        width=780,
        height=510,
    )
    occ = OccluderWindow(fx.hwnd, fx.rect).start()
    sentinel = ZeroInterferenceSentinel(target_hwnds={fx.hwnd, occ.hwnd}, hz=500.0).start()
    try:
        async with ShadowCUA(auto_start_native=True) as cua:
            # Warm once so native process/handle caches are initialized
            warm = await cua.observe(
                fx.hwnd,
                include_image=False,
                include_som=False,
                prefer_fast_win32=True,
            )
            assert warm.metadata.get("tree_source") == "win32_fast", warm.metadata

            fast_ms: list[float] = []
            last_fast = warm
            for _ in range(10):
                t0 = time.perf_counter()
                obs = await cua.observe(
                    fx.hwnd,
                    include_image=False,
                    include_som=False,
                    prefer_fast_win32=True,
                )
                fast_ms.append((time.perf_counter() - t0) * 1000.0)
                assert obs.metadata.get("tree_source") == "win32_fast", obs.metadata
                last_fast = obs

            fast_median = statistics.median(fast_ms)
            assert fast_median < 15.0, f"win32_fast median {fast_median:.2f} ms >= 15 ms (samples={fast_ms})"

            t0 = time.perf_counter()
            uia_obs = await cua.observe(
                fx.hwnd,
                include_image=False,
                include_som=False,
                prefer_fast_win32=False,
            )
            uia_ms = (time.perf_counter() - t0) * 1000.0
            assert uia_obs.metadata.get("tree_source") == "uia", uia_obs.metadata
            assert uia_ms > fast_median, f"Expected UIA ({uia_ms:.2f} ms) slower than win32_fast ({fast_median:.2f} ms)"

            # Verify w32: set_value + toggle + select + invoke ground truth
            user_el = _find_el(last_fast.elements, "Username", "Edit")
            notif_el = _find_el(last_fast.elements, "Enable Notifications", "CheckBox")
            high_el = _find_el(last_fast.elements, "Priority High", "Radio")
            inc_el = _find_el(last_fast.elements, "Increment", "Button")
            assert all(x is not None for x in (user_el, notif_el, high_el, inc_el)), [
                (e.ref_id, e.control_type, e.name) for e in last_fast.elements
            ]
            assert user_el.ref_id.startswith("w32:")
            assert notif_el.ref_id.startswith("w32:")
            assert high_el.ref_id.startswith("w32:")
            assert inc_el.ref_id.startswith("w32:")

            # Re-populate fast tree ref map after UIA walk replaced hwnd_refs
            await cua.observe(
                fx.hwnd,
                include_image=False,
                include_som=False,
                prefer_fast_win32=True,
            )

            r_set = await cua.native.uia_act(fx.hwnd, user_el.ref_id, "set_value", value="ApexFast")
            r_tog = await cua.native.uia_act(fx.hwnd, notif_el.ref_id, "toggle")
            r_sel = await cua.native.uia_act(fx.hwnd, high_el.ref_id, "select")
            r_inv = await cua.native.uia_act(fx.hwnd, inc_el.ref_id, "invoke")
            assert r_set["acted"] and r_tog["acted"] and r_sel["acted"] and r_inv["acted"]

            st = fx.state()
            assert st["username"] == "ApexFast", st
            assert st["notifications"] is True, st
            assert st["priority"] == "high", st
            assert st["counter"] == 1, st

            summary = cua.interference_summary()
            assert summary["focus_steals"] == 0, summary
            assert summary["clipboard_mutations"] == 0, summary
    finally:
        rep = sentinel.stop()
        occ.close()
        fx.close()

    assert rep["zero_focus_steals"] is True, rep
    assert rep["zero_clipboard_mutations"] is True, rep


@pytest.mark.asyncio
async def test_parallel_multi_window_and_cdp_concurrency() -> None:
    fx1 = FixtureWin32Handle.spawn(
        sys.executable,
        title="Shadow-CUA v3 Parallel 1",
        x=40,
        y=40,
        width=760,
        height=490,
    )
    fx2 = FixtureWin32Handle.spawn(
        sys.executable,
        title="Shadow-CUA v3 Parallel 2",
        x=120,
        y=110,
        width=760,
        height=490,
    )
    occ1 = OccluderWindow(fx1.hwnd, fx1.rect).start()
    occ2 = OccluderWindow(fx2.hwnd, fx2.rect).start()
    server = LocalFixtureServer().start()
    sentinel = ZeroInterferenceSentinel(
        target_hwnds={fx1.hwnd, fx2.hwnd, occ1.hwnd, occ2.hwnd},
        hz=500.0,
    ).start()
    try:
        async with ShadowCUA(auto_start_native=True) as cua:
            await cua.browser_prepare(strategy="isolated", url=server.web_fixture_url, headless=True)

            jobs = [
                {
                    "name": "win32_fx1",
                    "hwnd": fx1.hwnd,
                    "backend": "uia",
                    "steps": [
                        {"tool": "set_value", "role": "edit", "name": "Username", "value": "ParallelOne"},
                        {"tool": "click", "role": "button", "name": "Increment"},
                        {"tool": "click", "role": "button", "name": "Submit Form"},
                    ],
                },
                {
                    "name": "win32_fx2",
                    "hwnd": fx2.hwnd,
                    "backend": "uia",
                    "steps": [
                        {"tool": "set_value", "role": "edit", "name": "Username", "value": "ParallelTwo"},
                        {"tool": "click", "role": "button", "name": "Increment"},
                        {"tool": "click", "role": "button", "name": "Increment"},
                    ],
                },
                {
                    "name": "cdp_web",
                    "backend": "cdp",
                    "steps": [
                        {"tool": "click", "role": "button", "name": "+1 Counter"},
                        {"tool": "click", "role": "button", "name": "+1 Counter"},
                        {"tool": "set_value", "name": "Quick Note", "value": "ParallelCDP"},
                    ],
                },
            ]

            res = await cua.parallel_steps(jobs, max_concurrency=3)
            assert res["ok"] is True, res
            assert res["succeeded"] == 3, res
            assert res["failed"] == 0, res

            st1 = fx1.state()
            st2 = fx2.state()
            web_st = await cua.cdp.evaluate("window.__BENCH_STATE__")
            assert st1["username"] == "ParallelOne" and st1["counter"] == 1 and st1["submitted_count"] == 1, st1
            assert st2["username"] == "ParallelTwo" and st2["counter"] == 2, st2
            assert web_st["counter"] == 2 and web_st["quick_note"] == "ParallelCDP", web_st

            summary = cua.interference_summary()
            assert summary["focus_steals"] == 0, summary
            assert summary["clipboard_mutations"] == 0, summary
    finally:
        rep = sentinel.stop()
        server.close()
        occ2.close()
        occ1.close()
        fx2.close()
        fx1.close()

    assert rep["zero_focus_steals"] is True, rep
    assert rep["zero_clipboard_mutations"] is True, rep


@pytest.mark.asyncio
async def test_health_report_warm_cache() -> None:
    async with ShadowCUA(auto_start_native=True) as cua:
        cold = await cua.health_report(force_refresh=True)
        assert cold["ok"] is True, cold
        assert cold["cached"] is False, cold
        assert cold["apex_version"] == "3.0.0", cold

        t0 = time.perf_counter()
        warm = await cua.health_report()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert warm["ok"] is True, warm
        assert warm["cached"] is True, warm
        assert elapsed_ms < 50.0, f"Warm health_report took {elapsed_ms:.2f} ms >= 50 ms"


@pytest.mark.asyncio
async def test_restore_focus_if_stolen_option_safe() -> None:
    fx = FixtureWin32Handle.spawn(
        sys.executable,
        title="Shadow-CUA v3 RestoreFocus Target",
        x=110,
        y=110,
        width=780,
        height=510,
    )
    occ = OccluderWindow(fx.hwnd, fx.rect).start()
    sentinel = ZeroInterferenceSentinel(target_hwnds={fx.hwnd, occ.hwnd}, hz=500.0).start()
    try:
        async with ShadowCUA(auto_start_native=True) as cua:
            obs = await cua.observe(fx.hwnd, include_image=False, include_som=False, prefer_fast_win32=True)
            inc_el = _find_el(obs.elements, "Increment", "Button")
            assert inc_el is not None

            res = await cua.act(
                ActionSpec(
                    action="click",
                    hwnd=fx.hwnd,
                    ref_id=inc_el.ref_id,
                    restore_focus_if_stolen=True,
                    verify=False,
                ),
                require_approval=False,
            )
            assert res.ok is True, res
            assert fx.state()["counter"] == 1

            r2 = await cua.native.uia_act(
                fx.hwnd,
                inc_el.ref_id,
                "invoke",
                restore_focus_if_stolen=True,
            )
            assert r2["acted"] is True, r2
            assert fx.state()["counter"] == 2

            summary = cua.interference_summary()
            assert summary["focus_steals"] == 0, summary
            assert summary["clipboard_mutations"] == 0, summary
    finally:
        rep = sentinel.stop()
        occ.close()
        fx.close()

    assert rep["zero_focus_steals"] is True, rep
    assert rep["zero_clipboard_mutations"] is True, rep
