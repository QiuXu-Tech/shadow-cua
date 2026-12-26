"""Shadow-CUA command line interface.

Subcommands:
    doctor   Check native engine, browser CDP, WSL2 sandbox, and audit health
    windows  List top-level desktop windows
    observe  Capture a window or browser observation (+ optional image export)
    act      Execute a single zero-interference action
    mcp      Start the official MCP server over stdio
    hud      Start the dark-mode Skydive-style Web Control Console
    run      Execute an autonomous task goal
    bench    Run the repository benchmark suite
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import platform
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import Any

from shadow_cua.backends.wsl_sandbox.manager import DEFAULT_DISTRO
from shadow_cua.sdk import ShadowCUA, _find_native_binary


def _safe_print(text: str) -> None:
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    sys.stdout.write(text.encode(enc, errors="replace").decode(enc, errors="replace") + "\n")
    sys.stdout.flush()


def _print_json(data: Any) -> None:
    if hasattr(data, "model_dump"):
        data = data.model_dump()
    _safe_print(json.dumps(data, indent=2, ensure_ascii=False, default=str))


def _discover_browsers() -> dict[str, str | None]:
    candidates = {
        "chrome": [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            shutil.which("chrome"),
            shutil.which("google-chrome"),
        ],
        "edge": [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            shutil.which("msedge"),
        ],
    }
    found: dict[str, str | None] = {}
    for name, paths in candidates.items():
        found[name] = next((p for p in paths if p and Path(p).is_file()), None)
    return found


async def _cmd_doctor(args: argparse.Namespace) -> int:
    report: dict[str, Any] = {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "native_binary": _find_native_binary(),
        "browsers": _discover_browsers(),
    }
    async with ShadowCUA(wsl_distro=args.distro) as cua:
        report["native_ping"] = await cua.ping()
        report["audit_state"] = await cua.audit_state()
        report["wsl_sandbox"] = await cua.sandbox_doctor(args.distro)
        try:
            wins = await cua.list_windows()
            report["visible_windows"] = len(wins)
        except Exception as exc:
            report["visible_windows_error"] = str(exc)

    if args.json:
        _print_json(report)
        return 0

    _safe_print("=== Shadow-CUA Doctor ===")
    _safe_print(f"Python:        {report['python']} ({report['platform']})")
    _safe_print(f"Native binary: {report['native_binary'] or 'NOT BUILT (fallback active)'}")
    ping = report["native_ping"]
    _safe_print(f"Native ping:   ok={ping.get('ok')} version={ping.get('version', '?')} wgc={ping.get('wgc_available', '?')} uia={ping.get('uia_ready', '?')}")
    _safe_print(f"Chrome:        {report['browsers'].get('chrome') or 'not found'}")
    _safe_print(f"Edge:          {report['browsers'].get('edge') or 'not found'}")
    wsl = report["wsl_sandbox"]
    _safe_print(f"WSL2 ({args.distro}): ready={wsl.get('ready', wsl.get('ok', False))}")
    if "visible_windows" in report:
        _safe_print(f"Windows seen:  {report['visible_windows']}")
    audit = report["audit_state"]
    _safe_print(f"Audit cursor:  {audit.get('cursor')} fg={audit.get('foreground_hwnd')} clip_seq={audit.get('clipboard_seq')}")
    return 0


async def _resolve_hwnd(cua: ShadowCUA, hwnd: int | None, title: str | None) -> int:
    if hwnd is not None:
        return hwnd
    wins = await cua.list_windows()
    if title:
        needle = title.lower()
        for w in wins:
            if needle in (w.title or "").lower() or needle in (w.process_name or "").lower():
                return w.hwnd
        raise SystemExit(f"No window matching title/process: {title!r}")
    if not wins:
        raise SystemExit("No visible windows found.")
    return wins[0].hwnd


async def _cmd_windows(args: argparse.Namespace) -> int:
    async with ShadowCUA() as cua:
        wins = await cua.list_windows(include_hidden=args.include_hidden)
    if args.json:
        _print_json([w.model_dump() for w in wins])
        return 0
    _safe_print(f"{'HWND':>10}  {'PID':>7}  {'DPI':>4}  {'PROCESS':<20}  TITLE")
    _safe_print("-" * 80)
    for w in wins:
        _safe_print(f"{w.hwnd:>10}  {w.pid:>7}  {w.dpi:>4}  {(w.process_name or '')[:20]:<20}  {w.title}")
    return 0


async def _cmd_observe(args: argparse.Namespace) -> int:
    async with ShadowCUA() as cua:
        if args.browser:
            await cua.browser_open(args.browser)
            obs = await cua.browser_observe(include_som=args.som, include_image=True)
        else:
            hwnd = await _resolve_hwnd(cua, args.hwnd, args.title)
            obs = await cua.observe(hwnd, include_som=args.som, include_image=True)

    if args.out:
        b64 = getattr(obs, "som_image_b64", None) or getattr(obs, "image_b64", None)
        if b64:
            Path(args.out).write_bytes(base64.b64decode(b64))
            if not args.json:
                _safe_print(f"Saved observation image to {args.out}")

    if args.json:
        data = obs.model_dump()
        if not args.include_image_json:
            data.pop("image_b64", None)
            data.pop("som_image_b64", None)
        _print_json(data)
        return 0

    _safe_print(
        f"Observation: hwnd={getattr(obs, 'hwnd', None)} backend={getattr(obs, 'backend', '?')} "
        f"{getattr(obs, 'width', 0)}x{getattr(obs, 'height', 0)} "
        f"elements={len(getattr(obs, 'elements', []))} "
        f"capture={getattr(obs, 'capture_ms', 0):.1f}ms tree={getattr(obs, 'tree_ms', 0):.1f}ms"
    )
    manifest = getattr(obs, "som_manifest", None)
    if manifest:
        _safe_print(manifest)
    return 0


async def _cmd_act(args: argparse.Namespace) -> int:
    action_name = args.action or args.kind
    if not action_name:
        raise SystemExit("Either --action or --kind is required.")
    payload: dict[str, Any] = {"action": action_name, "backend": args.backend}
    for key in ("ref_id", "som_id", "target", "text", "value", "key", "x", "y", "delta", "url"):
        val = getattr(args, key, None)
        if val is not None:
            payload[key] = val
    if args.modifiers:
        payload["modifiers"] = [m.strip() for m in args.modifiers.split(",") if m.strip()]

    async with ShadowCUA() as cua:
        if args.browser:
            await cua.browser_open(args.browser)
            res = await cua.browser_act(payload)
        else:
            hwnd = await _resolve_hwnd(cua, args.hwnd, args.title) if (args.hwnd or args.title) else None
            res = await cua.act(payload, hwnd=hwnd)

    if args.json:
        _print_json(res)
        return 0 if res.ok else 1

    _safe_print(
        f"Action ok={res.ok} backend={res.backend_used} "
        f"latency={res.latency_ms:.1f}ms error={res.error}"
    )
    return 0 if res.ok else 1


def _cmd_mcp(_args: argparse.Namespace) -> int:
    from shadow_cua.mcp_server import run_stdio

    run_stdio()
    return 0


def _cmd_hud(args: argparse.Namespace) -> int:
    import uvicorn

    url = f"http://{args.host}:{args.port}"
    _safe_print(f"Starting Shadow-CUA HUD on {url}")
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    uvicorn.run(
        "shadow_cua.hud.server:app",
        host=args.host,
        port=args.port,
        log_level="info",
    )
    return 0


async def _cmd_run(args: argparse.Namespace) -> int:
    async with ShadowCUA() as cua:
        hwnd = None
        if args.browser:
            await cua.browser_open(args.browser)
            backend = "cdp"
        else:
            backend = args.backend
            if args.hwnd or args.title:
                hwnd = await _resolve_hwnd(cua, args.hwnd, args.title)
        res = await cua.run_task(
            args.goal,
            hwnd=hwnd,
            backend=backend,
            max_steps=args.max_steps,
        )
        summary = cua.interference_summary()

    if args.json:
        _print_json({"result": res.model_dump(), "interference": summary})
    else:
        _safe_print(f"Task ok={getattr(res, 'ok', getattr(res, 'success', False))} steps={len(getattr(res, 'steps', []))}")
        _safe_print(f"Zero-interference={summary['zero_interference']} focus_steals={summary['focus_steals']} clipboard_mutations={summary['clipboard_mutations']}")
    return 0


def _cmd_bench(args: argparse.Namespace) -> int:
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "benchmarks" / "run_benchmarks.py"
    if not script.is_file():
        _safe_print(f"Benchmark script not found at {script}")
        return 1
    proc = subprocess.run([sys.executable, str(script), *args.extra], cwd=str(repo_root))
    return proc.returncode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="shadow-cua",
        description="Shadow-CUA: zero-interference universal computer-use engine.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Check engine, browser, WSL2 sandbox, and audit health.")
    p_doc.add_argument("--distro", default=DEFAULT_DISTRO)
    p_doc.add_argument("--json", action="store_true")

    p_win = sub.add_parser("windows", help="List top-level desktop windows.")
    p_win.add_argument("--include-hidden", action="store_true")
    p_win.add_argument("--json", action="store_true")

    p_obs = sub.add_parser("observe", help="Observe a window or headless browser page.")
    p_obs.add_argument("--hwnd", type=int)
    p_obs.add_argument("--title")
    p_obs.add_argument("--browser", help="URL to open in isolated CDP browser")
    p_obs.add_argument("--som", action="store_true", default=True)
    p_obs.add_argument("--no-som", action="store_false", dest="som")
    p_obs.add_argument("--out", help="Write captured/SoM image to file")
    p_obs.add_argument("--include-image-json", action="store_true")
    p_obs.add_argument("--json", action="store_true")

    p_act = sub.add_parser("act", help="Execute a single zero-interference action.")
    p_act.add_argument("--action", help="Action kind (click, type_text, set_value, toggle, ...)")
    p_act.add_argument("--kind", help="Alias for --action")
    p_act.add_argument("--hwnd", type=int)
    p_act.add_argument("--title")
    p_act.add_argument("--browser", help="URL to open in isolated CDP browser")
    p_act.add_argument("--backend", default="auto")
    p_act.add_argument("--ref", dest="ref_id")
    p_act.add_argument("--som-id", type=int)
    p_act.add_argument("--target")
    p_act.add_argument("--text")
    p_act.add_argument("--value")
    p_act.add_argument("--key")
    p_act.add_argument("--modifiers", help="Comma-separated modifiers e.g. ctrl,shift")
    p_act.add_argument("--x", type=int)
    p_act.add_argument("--y", type=int)
    p_act.add_argument("--delta", type=int)
    p_act.add_argument("--url")
    p_act.add_argument("--json", action="store_true")

    sub.add_parser("mcp", help="Run the official MCP stdio server.")

    p_hud = sub.add_parser("hud", help="Launch the dark-mode Skydive-style Web Control Console.")
    p_hud.add_argument("--host", default="127.0.0.1")
    p_hud.add_argument("--port", type=int, default=8765)
    p_hud.add_argument("--no-browser", action="store_true")

    p_run = sub.add_parser("run", help="Run an autonomous task goal.")
    p_run.add_argument("goal")
    p_run.add_argument("--hwnd", type=int)
    p_run.add_argument("--title")
    p_run.add_argument("--browser", help="URL to open in isolated CDP browser")
    p_run.add_argument("--backend", default="auto")
    p_run.add_argument("--max-steps", type=int, default=20)
    p_run.add_argument("--json", action="store_true")

    p_bench = sub.add_parser("bench", help="Run the benchmark suite.")
    p_bench.add_argument("extra", nargs=argparse.REMAINDER)

    return parser


def main(argv: list[str] | None = None) -> None:
    os.environ.setdefault("PYTHONUTF8", "1")
    parser = build_parser()
    args = parser.parse_args(argv)

    cmd = args.command
    if cmd == "mcp":
        code = _cmd_mcp(args)
    elif cmd == "hud":
        code = _cmd_hud(args)
    elif cmd == "bench":
        code = _cmd_bench(args)
    elif cmd == "doctor":
        code = asyncio.run(_cmd_doctor(args))
    elif cmd == "windows":
        code = asyncio.run(_cmd_windows(args))
    elif cmd == "observe":
        code = asyncio.run(_cmd_observe(args))
    elif cmd == "act":
        code = asyncio.run(_cmd_act(args))
    elif cmd == "run":
        code = asyncio.run(_cmd_run(args))
    else:
        parser.error(f"Unknown command: {cmd}")
        code = 2
    raise SystemExit(code)


if __name__ == "__main__":
    main()
