"""End-to-end tests for CLI doctor, MCP stdio server, and FastAPI/WebSocket HUD."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import time

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "python") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "python"))

from benchmarks.zero_interference import check_orphan_processes


def test_cli_doctor() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "shadow_cua.cli", "doctor"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=25,
    )
    assert proc.returncode == 0, f"cli doctor failed ({proc.returncode}): {proc.stderr}\n{proc.stdout}"
    combined = proc.stdout.strip()
    assert len(combined) > 10


def test_mcp_stdio_handshake_and_tools() -> None:
    """Perform raw MCP JSON-RPC stdio handshake and verify stdout hygiene + tools."""
    pytest.importorskip("shadow_cua.mcp_server")
    proc = subprocess.Popen(
        [sys.executable, "-m", "shadow_cua.mcp_server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None

        def _send(obj: dict) -> None:
            proc.stdin.write(json.dumps(obj) + "\n")
            proc.stdin.flush()

        def _recv(expected_id: int, timeout_s: float = 10.0) -> dict:
            deadline = time.time() + timeout_s
            while time.time() < deadline:
                line = proc.stdout.readline()
                if not line:
                    if proc.poll() is not None:
                        err = proc.stderr.read() if proc.stderr else ""
                        raise RuntimeError(f"MCP server exited ({proc.returncode}): {err}")
                    time.sleep(0.02)
                    continue
                line = line.strip()
                if not line:
                    continue
                # Must be valid JSON strictly on stdout!
                msg = json.loads(line)
                if msg.get("id") == expected_id:
                    return msg
            raise TimeoutError(f"Timed out waiting for MCP id={expected_id}")

        _send({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "bench-verifier", "version": "0.1.0"},
            },
        })
        init_res = _recv(1)
        assert "result" in init_res, f"Unexpected initialize response: {init_res}"

        _send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        _send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools_res = _recv(2)
        tools = tools_res.get("result", {}).get("tools", [])
        tool_names = {t["name"] for t in tools}
        expected = {
            # v1 core
            "list_windows",
            "observe_window",
            "ground_target",
            "act",
            "batch_act",
            "browser_open",
            "browser_observe",
            "browser_act",
            "sandbox_doctor",
            "run_task",
            "interference_report",
            # v2 full parity+
            "health_report",
            "launch_app",
            "kill_app",
            "set_window_frame",
            "get_screen_size",
            "capture_desktop",
            "debug_window_info",
            "detect_bg_capability",
            "zoom",
            "run_steps",
            "verify_state",
            "invoke_menu",
            "run_script",
            "clipboard_read",
            "clipboard_write",
            "start_recording",
            "stop_recording",
            "get_recording_state",
            "browser_prepare",
            "browser_tabs",
            "browser_dialog",
            "browser_set_input_files",
            "browser_download",
            "browser_motion_policy",
            # v3 apex
            "ocr_window",
            "click_text",
            "find_template",
            "find_color_region",
            "parallel_steps",
            "watch_changes",
            "compile_macro",
            "replay_macro",
            "browser_console_log",
            "browser_network_log",
            "browser_storage_state",
            "browser_pdf",
        }
        missing = expected - tool_names
        assert not missing, f"MCP server missing tools: {sorted(missing)} (found: {sorted(tool_names)})"
        assert len(tool_names) == 47, f"Expected 47 MCP tools, got {len(tool_names)}: {sorted(tool_names)}"

        # Call sandbox_doctor (non-destructive, fast)
        _send({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "sandbox_doctor", "arguments": {}},
        })
        doc_res = _recv(3, timeout_s=15.0)
        assert "result" in doc_res, f"sandbox_doctor tool call failed: {doc_res}"
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=4.0)
        except Exception:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except Exception:
                proc.kill()

    time.sleep(0.15)
    assert check_orphan_processes() == []


def test_hud_fastapi_endpoints_and_websocket() -> None:
    hud_mod = pytest.importorskip("shadow_cua.hud.server")
    fastapi_test = pytest.importorskip("fastapi.testclient")
    TestClient = fastapi_test.TestClient

    if hasattr(hud_mod, "create_app"):
        app = hud_mod.create_app()
    elif hasattr(hud_mod, "app"):
        app = hud_mod.app
    else:
        pytest.fail(f"No FastAPI app factory found in {dir(hud_mod)}")

    with TestClient(app) as client:
        r_home = client.get("/")
        assert r_home.status_code == 200
        assert "html" in r_home.headers.get("content-type", "").lower()

        r_health = client.get("/api/health")
        assert r_health.status_code == 200
        health = r_health.json()
        assert health.get("ok") is True or health.get("status") in ("ok", "healthy")

        r_wins = client.get("/api/windows")
        assert r_wins.status_code == 200
        wins = r_wins.json().get("windows") or []

        # Verify v3 HUD HTML controls are present
        assert "ocrToggle" in r_home.text
        assert "v3Badge" in r_home.text
        assert "winSelect" in r_home.text
        assert "runnerPanel" in r_home.text

        # Verify /api/parallel_steps endpoint
        r_par = client.post(
            "/api/parallel_steps",
            json={"jobs": [], "max_concurrency": 4},
        )
        assert r_par.status_code == 200
        par = r_par.json()
        assert par.get("ok") is True and par.get("total_jobs") == 0

        # Verify /api/macro/replay endpoint
        r_mac = client.post(
            "/api/macro/replay",
            json={
                "macro": {"version": 1, "name": "empty", "params": [], "steps": []},
                "params": {},
                "self_heal": True,
            },
        )
        assert r_mac.status_code == 200
        mac = r_mac.json()
        assert mac.get("ok") is True and mac.get("steps_total") == 0

        # Verify /api/ocr endpoint wiring (real window or mocked fallback)
        target_hwnd = wins[0]["hwnd"] if wins else None
        if target_hwnd is not None:
            r_ocr = client.post(
                "/api/ocr",
                json={"hwnd": target_hwnd, "lang": "auto"},
            )
            assert r_ocr.status_code in (200, 400)
            ocr_body = r_ocr.json()
            assert "lines" in ocr_body and "ocr_ms" in ocr_body

        with client.websocket_connect("/ws/stream") as ws:
            # Verify websocket accepts and responds/streams cleanly
            msg = ws.receive_json()
            assert isinstance(msg, dict)
            assert "v3" in msg


def test_hud_v3_endpoints_contract_mocked() -> None:
    """Verify exact parameter forwarding for /api/ocr, /api/parallel_steps, and /api/macro/replay."""
    from unittest.mock import AsyncMock

    hud_mod = pytest.importorskip("shadow_cua.hud.server")
    fastapi_test = pytest.importorskip("fastapi.testclient")
    TestClient = fastapi_test.TestClient

    app = hud_mod.create_app()
    state = app.state.hud
    state.cua.ocr_window = AsyncMock(
        return_value={
            "hwnd": 12345,
            "language": "en-US",
            "text": "Hello",
            "lines": [
                {
                    "text": "Hello",
                    "rect": [10, 20, 60, 40],
                    "window_rel_rect": [10, 20, 50, 20],
                    "words": [
                        {
                            "text": "Hello",
                            "rect": [10, 20, 60, 40],
                            "window_rel_rect": [10, 20, 50, 20],
                        }
                    ],
                }
            ],
            "word_count": 1,
            "capture_backend": "wgc",
            "ocr_ms": 12.5,
        }
    )
    state.cua.parallel_steps = AsyncMock(
        return_value={
            "ok": True,
            "total_jobs": 2,
            "succeeded": 2,
            "failed": 0,
            "total_ms": 15.0,
            "results": [{"name": "a", "ok": True}, {"name": "b", "ok": True}],
        }
    )
    state.cua.replay_macro = AsyncMock(
        return_value={
            "ok": True,
            "steps_executed": 1,
            "steps_total": 1,
            "healed_steps": [],
            "total_ms": 9.0,
            "results": [{"step": 0, "ok": True}],
        }
    )

    with TestClient(app) as client:
        r_ocr = client.post(
            "/api/ocr",
            json={"hwnd": 12345, "lang": "en-US", "region": [0, 0, 200, 100]},
        )
        assert r_ocr.status_code == 200
        assert r_ocr.json()["ok"] is True
        assert r_ocr.json()["word_count"] == 1
        state.cua.ocr_window.assert_awaited_once_with(
            hwnd=12345,
            region=[0, 0, 200, 100],
            lang="en-US",
            prefer_wgc=True,
        )

        r_par = client.post(
            "/api/parallel_steps",
            json={"jobs": [{"name": "a", "steps": []}, {"name": "b", "steps": []}], "max_concurrency": 3},
        )
        assert r_par.status_code == 200
        assert r_par.json()["succeeded"] == 2
        state.cua.parallel_steps.assert_awaited_once_with(
            [{"name": "a", "steps": []}, {"name": "b", "steps": []}],
            max_concurrency=3,
        )

        macro_payload = {"version": 1, "name": "m1", "params": ["who"], "steps": []}
        r_mac = client.post(
            "/api/macro/replay",
            json={"macro": macro_payload, "hwnd": 12345, "params": {"who": "apex"}, "self_heal": False},
        )
        assert r_mac.status_code == 200
        assert r_mac.json()["ok"] is True
        state.cua.replay_macro.assert_awaited_once_with(
            macro_payload,
            hwnd=12345,
            backend="auto",
            params={"who": "apex"},
            self_heal=False,
        )

        with client.websocket_connect("/ws/stream") as ws:
            snap = ws.receive_json()
            assert snap["v3"]["ocr_ms"] == 12.5
            assert snap["v3"]["ocr"]["word_count"] == 1
