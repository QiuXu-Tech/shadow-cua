"""Tests for ShadowCUA v3.0 visual grounding, QuadAnchorGrounder, and orchestration."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import pathlib
import sys
import time
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "python") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "python"))

from benchmarks.zero_interference import static_scan_forbidden_apis
from shadow_cua.grounding.hybrid import QuadAnchorGrounder, TripleAnchorGrounder
from shadow_cua.grounding.visual import find_color_region, find_template
from shadow_cua.orchestrator import MacroEngine, ParallelOrchestrator, WindowWatcher
from shadow_cua.protocol import Observation, UIElement


def _img_to_b64(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _make_textured_icon(width: int = 48, height: int = 48) -> Image.Image:
    """Create a distinctive non-uniform icon pattern suitable for multi-scale NCC."""
    img = Image.new("RGB", (width, height), (36, 40, 52))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([2, 2, width - 3, height - 3], radius=8, fill=(217, 119, 87), outline=(255, 244, 232), width=2)
    draw.polygon(
        [(width // 2, 9), (width - 10, height // 2), (width // 2, height - 9), (10, height // 2)],
        fill=(255, 250, 240),
    )
    draw.ellipse([width // 2 - 5, height // 2 - 5, width // 2 + 5, height // 2 + 5], fill=(28, 34, 48))
    return img


def _make_noise_bg(width: int, height: int, seed: int = 7) -> Image.Image:
    rng = np.random.default_rng(seed)
    arr = rng.integers(18, 48, size=(height, width, 3), dtype=np.uint8)
    # Add subtle UI-like panels so NCC must actually discriminate structure.
    arr[40:120, 40:1200] = (30, 34, 44)
    arr[160:680, 40:300] = (26, 30, 40)
    return Image.fromarray(arr, mode="RGB")


def _make_obs(image_b64: str | None = None, *, elements: list[UIElement] | None = None, scale: float = 1.0) -> Observation:
    return Observation(
        backend="uia",
        hwnd=1001,
        title="Apex Test Window",
        width=int(round(640 * scale)),
        height=int(round(360 * scale)),
        orig_width=640,
        orig_height=360,
        scale_x=scale,
        scale_y=scale,
        frame_hash="hash_base",
        image_b64=image_b64,
        elements=elements or [],
    )


# ---------------------------------------------------------------------------
# 1. Visual grounding: find_template
# ---------------------------------------------------------------------------


def test_find_template_exact_multiscale_and_nms() -> None:
    tmpl = _make_textured_icon(56, 56)
    tmpl_b64 = _img_to_b64(tmpl)

    # Exact scale placement + scaled 0.85x + scaled 1.15x on one canvas.
    bg = _make_noise_bg(800, 480, seed=42)
    t_085 = tmpl.resize((int(round(56 * 0.85)), int(round(56 * 0.85))), Image.Resampling.BILINEAR)
    t_115 = tmpl.resize((int(round(56 * 1.15)), int(round(56 * 1.15))), Image.Resampling.BILINEAR)

    bg.paste(tmpl, (120, 90))
    bg.paste(t_085, (380, 210))
    bg.paste(t_115, (600, 300))

    matches = find_template(_img_to_b64(bg), tmpl_b64, threshold=0.82, scales=(1.0, 0.85, 1.15), max_matches=5)
    assert len(matches) == 3, f"Expected 3 NMS-separated matches, got: {matches}"

    expected_centers = [
        (120 + 28, 90 + 28, 1.0),
        (380 + t_085.width // 2, 210 + t_085.height // 2, 0.85),
        (600 + t_115.width // 2, 300 + t_115.height // 2, 1.15),
    ]
    for ex, ey, es in expected_centers:
        hit = next(
            (m for m in matches if abs(m["center_x"] - ex) <= 3 and abs(m["center_y"] - ey) <= 3),
            None,
        )
        assert hit is not None, f"Missing expected center ({ex}, {ey}) at scale {es}; got {matches}"
        assert abs(hit["scale"] - es) < 0.01
        assert hit["score"] >= 0.82
        assert set(hit.keys()) == {"x", "y", "width", "height", "center_x", "center_y", "score", "scale"}


def test_find_template_edge_cases_and_nms_dedup() -> None:
    tmpl = _make_textured_icon(40, 40)
    tmpl_b64 = _img_to_b64(tmpl)

    # Flat zero-variance template must return [].
    flat_b64 = _img_to_b64(Image.new("RGB", (40, 40), (128, 128, 128)))
    scene = _make_noise_bg(320, 240)
    scene.paste(tmpl, (100, 100))
    assert find_template(_img_to_b64(scene), flat_b64) == []

    # Oversized template must be skipped cleanly.
    tiny_b64 = _img_to_b64(Image.new("RGB", (30, 30), (10, 20, 30)))
    assert find_template(tiny_b64, tmpl_b64, scales=(1.0, 1.15)) == []

    # Multiple matches should respect max_matches and not cluster on one spot.
    multi = _make_noise_bg(480, 240, seed=11)
    for px in (40, 140, 240, 340):
        multi.paste(tmpl, (px, 80))
    matches = find_template(_img_to_b64(multi), tmpl_b64, threshold=0.90, scales=(1.0,), max_matches=3)
    assert len(matches) == 3
    for i in range(len(matches)):
        for j in range(i + 1, len(matches)):
            dist = abs(matches[i]["center_x"] - matches[j]["center_x"]) + abs(
                matches[i]["center_y"] - matches[j]["center_y"]
            )
            assert dist >= 40


def test_find_template_1280x720_latency() -> None:
    tmpl = _make_textured_icon(64, 64)
    bg = _make_noise_bg(1280, 720, seed=99)
    bg.paste(tmpl, (912, 416))
    bg_b64 = _img_to_b64(bg)
    tmpl_b64 = _img_to_b64(tmpl)

    # Warm-up FFT path, then measure.
    _ = find_template(bg_b64, tmpl_b64, threshold=0.80, scales=(1.0, 0.85, 1.15), max_matches=5)
    t0 = time.perf_counter()
    matches = find_template(bg_b64, tmpl_b64, threshold=0.80, scales=(1.0, 0.85, 1.15), max_matches=5)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    print(f"BENCHMARK find_template 1280x720 (3 scales): {elapsed_ms:.2f} ms")
    assert len(matches) >= 1
    assert abs(matches[0]["center_x"] - (912 + 32)) <= 2
    assert abs(matches[0]["center_y"] - (416 + 32)) <= 2
    assert matches[0]["score"] >= 0.95
    assert elapsed_ms < 100.0, f"Template matching too slow: {elapsed_ms:.2f} ms"


# ---------------------------------------------------------------------------
# 2. Visual grounding: find_color_region
# ---------------------------------------------------------------------------


def test_find_color_region_distinct_blobs_and_claude_accent() -> None:
    img = Image.new("RGB", (400, 300), (24, 24, 28))
    draw = ImageDraw.Draw(img)

    # Large Claude #D97757 (217, 119, 87) cluster (slightly noisy within tolerance).
    draw.rectangle([200, 120, 279, 179], fill=(217, 119, 87))  # 80x60 = 4800 px
    draw.rectangle([210, 130, 229, 149], fill=(224, 122, 90))  # within tol=20

    # Smaller #D97757 cluster.
    draw.rectangle([30, 40, 59, 59], fill=(215, 117, 86))  # 30x20 = 600 px

    # Tiny noise speck (< min_pixels=25) must be ignored.
    draw.rectangle([10, 10, 13, 13], fill=(217, 119, 87))  # 4x4 = 16 px

    # Unrelated blue rectangle must be ignored.
    draw.rectangle([300, 20, 380, 100], fill=(40, 120, 240))

    regions = find_color_region(_img_to_b64(img), (217, 119, 87), tolerance=20, min_pixels=25, max_regions=10)
    assert len(regions) == 2

    largest, smaller = regions
    assert largest["pixel_count"] == 4800
    assert largest["x"] == 200 and largest["y"] == 120
    assert largest["width"] == 80 and largest["height"] == 60
    assert abs(largest["center_x"] - 240) <= 1 and abs(largest["center_y"] - 150) <= 1

    assert smaller["pixel_count"] == 600
    assert smaller["x"] == 30 and smaller["y"] == 40
    assert smaller["width"] == 30 and smaller["height"] == 20
    assert abs(smaller["center_x"] - 45) <= 1 and abs(smaller["center_y"] - 50) <= 1


# ---------------------------------------------------------------------------
# 3. QuadAnchorGrounder: OCR (English + CJK) & Visual template fallback
# ---------------------------------------------------------------------------


def test_quad_anchor_grounder_ocr_english_and_cjk() -> None:
    assert QuadAnchorGrounder is TripleAnchorGrounder
    grounder = QuadAnchorGrounder()

    ocr_data = [
        {
            "text": "Submit Form",
            "rect": [100, 200, 260, 232],
            "window_rel_rect": [80, 160, 160, 32],
            "words": [
                {"text": "Submit", "rect": [100, 200, 180, 232], "window_rel_rect": [80, 160, 80, 32]},
                {"text": "Form", "rect": [190, 200, 260, 232], "window_rel_rect": [170, 160, 70, 32]},
            ],
        },
        {
            "text": "提 交",
            "rect": [300, 200, 380, 232],
            "window_rel_rect": [280, 160, 80, 32],
        },
        {
            "text": "橙色主题颜色",
            "rect": [100, 260, 260, 292],
            "window_rel_rect": [80, 220, 160, 32],
        },
    ]

    # Exact English line and nested word match.
    c_line = grounder.rank_ocr(ocr_data, "Submit Form", top_k=3)
    assert c_line and c_line[0].method == "semantic_exact"
    assert c_line[0].center == (180, 216)

    c_word = grounder.rank_ocr(ocr_data, "submit", top_k=3)
    assert c_word and c_word[0].method == "semantic_exact"
    assert c_word[0].center == (140, 216)

    # CJK exact match tolerating OCR inter-character space.
    c_cjk = grounder.rank_ocr(ocr_data, "提交", top_k=3)
    assert c_cjk and c_cjk[0].method == "semantic_exact"
    assert c_cjk[0].center == (340, 216)

    # CJK substring match.
    c_cjk_sub = grounder.rank_ocr(ocr_data, "橙色", top_k=3)
    assert c_cjk_sub and c_cjk_sub[0].method == "semantic_fuzzy"
    assert c_cjk_sub[0].center == (180, 276)

    # ground() fallback: UIA element exists for "Settings", misses "颜色" -> falls back to OCR.
    el = UIElement(
        ref_id="uia:1",
        name="Settings",
        control_type="Button",
        rect=[10, 10, 90, 40],
        window_rel_rect=[10, 10, 80, 30],
        som_id=1,
    )
    obs = _make_obs(elements=[el])

    hit_uia = grounder.ground(obs, target="Settings", ocr_words=ocr_data)
    assert hit_uia is not None and hit_uia.ref_id == "uia:1"

    hit_ocr = grounder.ground(obs, target="颜色", ocr_words=ocr_data)
    assert hit_ocr is not None and hit_ocr.ref_id is None
    assert hit_ocr.center == (180, 276)
    assert "OCR" in hit_ocr.reason


def test_quad_anchor_grounder_visual_template_fallback() -> None:
    grounder = QuadAnchorGrounder()
    tmpl = _make_textured_icon(48, 48)
    scene = _make_noise_bg(640, 360, seed=5)
    scene.paste(tmpl, (300, 180))

    # Simulate 0.5x image scale so image center (324, 204) maps to window center (648, 408).
    obs = _make_obs(_img_to_b64(scene), elements=[], scale=0.5)
    hit = grounder.ground(
        obs,
        target="nonexistent-button",
        ocr_words=[{"text": "unrelated", "rect": [0, 0, 50, 20], "window_rel_rect": [0, 0, 50, 20]}],
        template_b64=_img_to_b64(tmpl),
        template_threshold=0.80,
    )
    assert hit is not None
    assert hit.method == "roi_zoom"
    assert hit.score >= 0.90
    assert hit.window_rel_center is not None
    assert abs(hit.window_rel_center[0] - 648) <= 4
    assert abs(hit.window_rel_center[1] - 408) <= 4


# ---------------------------------------------------------------------------
# 4. ParallelOrchestrator
# ---------------------------------------------------------------------------


def test_parallel_orchestrator_concurrency_and_failure_isolation() -> None:
    class MockParallelSDK:
        def __init__(self) -> None:
            self.active = 0
            self.max_active = 0

        async def run_steps(self, steps: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                sleep_s = float(steps[0].get("sleep_s", 0.12))
                await asyncio.sleep(sleep_s)
                if steps[0].get("raise"):
                    raise RuntimeError("boom isolated")
                if steps[0].get("fail"):
                    return {"ok": False, "error": "step failed"}
                return {"ok": True, "hwnd": kwargs.get("hwnd")}
            finally:
                self.active -= 1

    async def _run() -> None:
        sdk = MockParallelSDK()
        orch = ParallelOrchestrator(sdk)
        jobs = [
            {"name": "a", "hwnd": 1, "steps": [{"sleep_s": 0.15}]},
            {"name": "b", "hwnd": 2, "steps": [{"sleep_s": 0.15}]},
            {"name": "c", "hwnd": 3, "steps": [{"sleep_s": 0.15}]},
        ]
        t0 = time.perf_counter()
        res = await orch.run_parallel(jobs, max_concurrency=3)
        wall = time.perf_counter() - t0
        assert res["ok"] is True
        assert res["total_jobs"] == 3 and res["succeeded"] == 3 and res["failed"] == 0
        # 3 × 0.15s = 0.45s sequential; concurrent must finish well below 0.32s.
        assert wall < 0.32, f"Jobs did not run concurrently (wall={wall:.3f}s)"
        assert sdk.max_active == 3

        # Isolated failure + semaphore cap=2.
        sdk2 = MockParallelSDK()
        orch2 = ParallelOrchestrator(sdk2)
        jobs2 = [
            {"name": "ok1", "steps": [{"sleep_s": 0.05}]},
            {"name": "err", "steps": [{"sleep_s": 0.05, "raise": True}]},
            {"name": "fail", "steps": [{"sleep_s": 0.05, "fail": True}]},
            {"name": "ok2", "steps": [{"sleep_s": 0.05}]},
        ]
        res2 = await orch2.run_parallel(jobs2, max_concurrency=2)
        assert res2["ok"] is False
        assert res2["total_jobs"] == 4
        assert res2["succeeded"] == 2
        assert res2["failed"] == 2
        assert sdk2.max_active <= 2
        by_name = {r["name"]: r for r in res2["results"]}
        assert by_name["ok1"]["ok"] is True and by_name["ok2"]["ok"] is True
        assert "boom isolated" in by_name["err"]["error"]
        assert by_name["fail"]["ok"] is False

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. WindowWatcher
# ---------------------------------------------------------------------------


def test_window_watcher_all_triggers() -> None:
    class MockWatchSDK:
        def __init__(self, frames: list[str], texts: list[str]) -> None:
            self.frames = frames
            self.texts = texts
            self.f_idx = 0
            self.t_idx = 0

        async def capture_window(self, hwnd: int | None = None, **kwargs: Any) -> dict[str, Any]:
            val = self.frames[min(self.f_idx, len(self.frames) - 1)]
            self.f_idx += 1
            return {"frame_hash": val}

        async def observe(self, hwnd: int | None = None, **kwargs: Any) -> Observation:
            val = self.texts[min(self.t_idx, len(self.texts) - 1)]
            self.t_idx += 1
            return Observation(
                hwnd=hwnd or 1,
                elements=[UIElement(ref_id="u:1", name=val)],
                frame_hash="obs_hash",
            )

    async def _run() -> None:
        # visual change
        w_vis = WindowWatcher(MockWatchSDK(["h1", "h1", "h2"], ["idle"]))
        r_vis = await w_vis.watch_changes(hwnd=1, watch_visual=True, timeout_ms=500, poll_ms=10)
        assert r_vis["changed"] is True and r_vis["trigger"] == "visual" and r_vis["frame_hash"] == "h2"

        # text_appeared
        w_app = WindowWatcher(MockWatchSDK(["h1"], ["Loading", "Loading", "生成完成"]))
        r_app = await w_app.watch_changes(
            hwnd=1, watch_visual=False, watch_text="生成完成", timeout_ms=500, poll_ms=10
        )
        assert r_app["changed"] is True and r_app["trigger"] == "text_appeared"
        assert r_app["matched_text"] == "生成完成"

        # text_gone
        w_gone = WindowWatcher(MockWatchSDK(["h1"], ["Thinking...", "Thinking...", "Ready"]))
        r_gone = await w_gone.watch_changes(
            hwnd=1, watch_visual=False, watch_text="Thinking", watch_gone=True, timeout_ms=500, poll_ms=10
        )
        assert r_gone["changed"] is True and r_gone["trigger"] == "text_gone"

        # timeout
        w_to = WindowWatcher(MockWatchSDK(["same"], ["still here"]))
        r_to = await w_to.watch_changes(
            hwnd=1, watch_visual=True, watch_text="never appears", timeout_ms=60, poll_ms=15
        )
        assert r_to["changed"] is False and r_to["trigger"] == "timeout"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. MacroEngine: compile_macro & replay_macro with {{param}} + self-heal
# ---------------------------------------------------------------------------


def test_macro_engine_compile_params_and_self_heal() -> None:
    class MockMacroSDK:
        def __init__(self) -> None:
            self.calls: list[list[dict[str, Any]]] = []
            self.clicked_texts: list[str] = []
            self.tmpl_calls: list[str] = []

        async def run_steps(self, steps: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
            self.calls.append(steps)
            for idx, step in enumerate(steps):
                args = step.get("args") or {}
                if args.get("name") == "Legacy OCR Button":
                    return {
                        "ok": False,
                        "failed_step": idx,
                        "failed_phase": "find",
                        "error": "Target not found",
                        "results": [{"step": i, "ok": True} for i in range(idx)]
                        + [{"step": idx, "ok": False, "phase": "find", "error": "Target not found"}],
                    }
                if args.get("name") == "Template Only Icon":
                    return {
                        "ok": False,
                        "failed_step": idx,
                        "failed_phase": "find",
                        "error": "Target not found",
                        "results": [{"step": i, "ok": True} for i in range(idx)]
                        + [{"step": idx, "ok": False, "phase": "find", "error": "Target not found"}],
                    }
            return {"ok": True, "results": [{"step": i, "ok": True} for i in range(len(steps))]}

        async def click_text(self, text: str, hwnd: int | None = None, **kwargs: Any) -> dict[str, Any]:
            self.clicked_texts.append(text)
            if text == "Template Only Icon":
                return {"ok": False, "error": "not found in OCR"}
            return {"ok": True, "clicked": text}

        async def find_template(self, template_b64: str, hwnd: int | None = None, **kwargs: Any) -> list[dict[str, Any]]:
            self.tmpl_calls.append(template_b64)
            return [{"x": 100, "y": 200, "width": 40, "height": 40, "center_x": 120, "center_y": 220, "score": 0.97, "scale": 1.0}]

    async def _run() -> None:
        sdk = MockMacroSDK()
        engine = MacroEngine(sdk)

        # Compile from TrajectoryRecorder dict.
        recording = {
            "events": [
                {"action": {"action": "type_text", "name": "Prompt", "text": "Hello {{user}}"}},
                {"action": {"action": "click", "name": "{{btn}}"}},
                {
                    "action": {"action": "click", "name": "Template Only Icon"},
                    "template_b64": "FAKE_TMPL_B64",
                },
                {"action": {"action": "wait", "wait_ms": "{{delay}}"}},
            ]
        }
        macro = engine.compile_macro("send_flow", recording, params=["extra"])
        assert macro["version"] == 1
        assert macro["name"] == "send_flow"
        assert macro["params"] == ["extra", "user", "btn", "delay"]
        # Verify JSON portability.
        portable = json.loads(json.dumps(macro))

        res = await engine.replay_macro(
            portable,
            hwnd=77,
            params={"user": "Alice", "btn": "Legacy OCR Button", "delay": 250},
            self_heal=True,
        )
        assert res["ok"] is True
        assert res["steps_total"] == 4
        assert res["steps_executed"] == 4
        assert len(res["healed_steps"]) == 2
        assert res["healed_steps"][0]["method"] == "click_text"
        assert res["healed_steps"][1]["method"] == "find_template"

        # Verify parameter substitution happened recursively.
        first_call = sdk.calls[0]
        assert first_call[0]["args"]["text"] == "Hello Alice"
        assert first_call[1]["args"]["name"] == "Legacy OCR Button"
        assert first_call[3]["args"]["wait_ms"] == 250
        assert sdk.clicked_texts == ["Legacy OCR Button", "Template Only Icon"]
        assert sdk.tmpl_calls == ["FAKE_TMPL_B64"]

        # With self_heal=False, find failure stops replay.
        sdk2 = MockMacroSDK()
        engine2 = MacroEngine(sdk2)
        res_no_heal = await engine2.replay_macro(
            portable,
            hwnd=77,
            params={"user": "Bob", "btn": "Legacy OCR Button", "delay": 10},
            self_heal=False,
        )
        assert res_no_heal["ok"] is False
        assert res_no_heal["healed_steps"] == []

    asyncio.run(_run())


def test_zero_interference_clean_for_v3_modules() -> None:
    targets = [
        REPO_ROOT / "python" / "shadow_cua" / "grounding" / "visual.py",
        REPO_ROOT / "python" / "shadow_cua" / "grounding" / "hybrid.py",
        REPO_ROOT / "python" / "shadow_cua" / "orchestrator.py",
    ]
    report = static_scan_forbidden_apis()
    rel_targets = {str(p.relative_to(REPO_ROOT)) for p in targets}
    hits = [h for h in report["code_hits"] if h.get("file") in rel_targets]
    assert hits == [], f"Forbidden API hits in owned files: {hits}"
