"""WSL2 Isolated Desktop Sandbox driver (default distro: SHADOW_CUA_WSL_DISTRO or "Ubuntu").

Provides:
- `doctor()`: probes WSL2 distro availability and checks python3, Xvfb, xdotool,
  openbox, scrot, ffmpeg, and PIL readiness plus a one-line setup script.
- Isolated Xvfb virtual desktop lifecycle (`start`, `launch_app`, `observe`,
  `act`, `close`) via a persistent Python NDJSON helper running inside WSL2 over
  stdio when Xvfb & xdotool are installed.
- Graceful `WSL_SANDBOX_DEPS_MISSING` errors with setup instructions when
  optional Linux GUI packages have not yet been installed.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import subprocess
import sys
import time
from typing import Any

from shadow_cua.backends.cdp.audit import build_interference_audit, snapshot_host_state
from shadow_cua.protocol import (
    ActionResult,
    ActionSpec,
    Observation,
    UIElement,
)

DEFAULT_DISTRO = os.environ.get("SHADOW_CUA_WSL_DISTRO", "Ubuntu")
_REQUIRED_TOOLS = ("python3", "Xvfb", "xdotool")
_OPTIONAL_TOOLS = ("openbox", "scrot", "ffmpeg", "PIL")

# Persistent NDJSON helper executed inside WSL2 via `wsl -d <distro> -- python3 -u -`.
_WSL_HELPER_SCRIPT = r'''
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

state = {
    "display": ":99",
    "width": 1280,
    "height": 800,
    "xvfb": None,
    "openbox": None,
    "apps": [],
}

def _env():
    e = dict(os.environ)
    e["DISPLAY"] = state["display"]
    return e

def _run(cmd, timeout=5.0):
    return subprocess.run(
        cmd,
        env=_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
    )

def _capture_png():
    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    tmp_path = tmp.name
    tmp.close()
    try:
        if shutil.which("scrot"):
            r = _run(["scrot", "-o", tmp_path], timeout=5.0)
            if r.returncode == 0 and os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 0:
                with open(tmp_path, "rb") as f:
                    return f.read(), "scrot"
        if shutil.which("ffmpeg"):
            res = f"{state['width']}x{state['height']}"
            r = _run(
                [
                    "ffmpeg", "-y", "-f", "x11grab", "-video_size", res,
                    "-i", state["display"], "-frames:v", "1", "-f", "image2", tmp_path,
                ],
                timeout=8.0,
            )
            if r.returncode == 0 and os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 0:
                with open(tmp_path, "rb") as f:
                    return f.read(), "ffmpeg"
        return b"", "none"
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

def _list_windows():
    if not shutil.which("xdotool"):
        return []
    r = _run(["xdotool", "search", "--onlyvisible", "--name", "."], timeout=3.0)
    if r.returncode != 0:
        return []
    wins = []
    for line in r.stdout.splitlines():
        wid = line.strip()
        if not wid.isdigit():
            continue
        name_r = _run(["xdotool", "getwindowname", wid], timeout=1.0)
        geo_r = _run(["xdotool", "getwindowgeometry", "--shell", wid], timeout=1.0)
        geo = {}
        for gline in geo_r.stdout.splitlines():
            if "=" in gline:
                k, v = gline.split("=", 1)
                geo[k.strip()] = v.strip()
        x = int(geo.get("X", "0") or 0)
        y = int(geo.get("Y", "0") or 0)
        w = int(geo.get("WIDTH", "0") or 0)
        h = int(geo.get("HEIGHT", "0") or 0)
        if w <= 1 or h <= 1:
            continue
        wins.append({
            "window_id": int(wid),
            "title": name_r.stdout.strip(),
            "rect": [x, y, x + w, y + h],
            "window_rel_rect": [x, y, w, h],
        })
    return wins

def _stop_all():
    for proc in list(state["apps"]):
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                proc.kill()
    state["apps"].clear()
    for key in ("openbox", "xvfb"):
        proc = state[key]
        state[key] = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                proc.kill()

def handle(req):
    method = req.get("method")
    p = req.get("params") or {}

    if method == "ping":
        return {"ok": True, "result": {"display": state["display"], "xvfb_running": state["xvfb"] is not None and state["xvfb"].poll() is None}}

    if method == "start":
        state["display"] = str(p.get("display", ":99"))
        state["width"] = int(p.get("width", 1280))
        state["height"] = int(p.get("height", 800))
        _stop_all()
        state["xvfb"] = subprocess.Popen(
            ["Xvfb", state["display"], "-screen", "0", f"{state['width']}x{state['height']}x24", "-ac"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.35)
        if state["xvfb"].poll() is not None:
            return {"ok": False, "error": f"Xvfb failed to start on {state['display']}"}
        if p.get("start_wm", True) and shutil.which("openbox"):
            state["openbox"] = subprocess.Popen(
                ["openbox"],
                env=_env(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(0.15)
        return {"ok": True, "result": {"display": state["display"], "width": state["width"], "height": state["height"]}}

    if method == "launch_app":
        cmd = p.get("cmd")
        if isinstance(cmd, str):
            proc = subprocess.Popen(cmd, shell=True, env=_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif isinstance(cmd, list) and cmd:
            proc = subprocess.Popen(cmd, env=_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            return {"ok": False, "error": "launch_app requires non-empty cmd"}
        state["apps"].append(proc)
        return {"ok": True, "result": {"pid": proc.pid, "display": state["display"]}}

    if method == "observe":
        wins = _list_windows()
        img_bytes, src = _capture_png() if p.get("include_screenshot", True) else (b"", "none")
        return {
            "ok": True,
            "result": {
                "display": state["display"],
                "width": state["width"],
                "height": state["height"],
                "windows": wins,
                "image_b64": base64.b64encode(img_bytes).decode("ascii") if img_bytes else None,
                "capture_source": src,
            },
        }

    if method == "act":
        kind = p.get("action")
        x = p.get("x")
        y = p.get("y")
        text = p.get("text")
        key = p.get("key")
        delta = p.get("delta")
        if x is not None and y is not None and kind in ("click", "double_click", "right_click", "scroll"):
            _run(["xdotool", "mousemove", "--sync", str(int(x)), str(int(y))])
        if kind == "click":
            r = _run(["xdotool", "click", "1"])
        elif kind == "double_click":
            r = _run(["xdotool", "click", "--repeat", "2", "--delay", "50", "1"])
        elif kind == "right_click":
            r = _run(["xdotool", "click", "3"])
        elif kind == "type_text":
            r = _run(["xdotool", "type", "--clearmodifiers", "--delay", "12", str(text or "")])
        elif kind == "key":
            r = _run(["xdotool", "key", "--clearmodifiers", str(key or "")])
        elif kind == "hotkey":
            combo = str(key or "").replace("Ctrl", "ctrl").replace("Control", "ctrl").replace("Shift", "shift").replace("Alt", "alt")
            r = _run(["xdotool", "key", "--clearmodifiers", combo])
        elif kind == "scroll":
            btn = "5" if (delta is None or int(delta) < 0) else "4"
            reps = max(1, min(10, abs(int(delta or -120)) // 120))
            r = _run(["xdotool", "click", "--repeat", str(reps), btn])
        elif kind == "wait":
            time.sleep(max(0.0, min(10.0, float(p.get("ms", 250)) / 1000.0)))
            return {"ok": True, "result": {"action": kind}}
        else:
            return {"ok": False, "error": f"Unsupported WSL sandbox action: {kind}"}
        if r.returncode != 0:
            return {"ok": False, "error": (r.stderr or r.stdout or "xdotool failed").strip()}
        return {"ok": True, "result": {"action": kind}}

    if method == "close":
        _stop_all()
        return {"ok": True, "result": {"closed": True}}

    return {"ok": False, "error": f"Unknown helper method: {method}"}

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        req = json.loads(line)
        resp = handle(req)
        resp["id"] = req.get("id")
    except Exception as exc:
        resp = {"ok": False, "error": str(exc)}
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()
    if req.get("method") == "close":
        break
'''

_PROBE_SCRIPT = (
    "import importlib.util, json, shutil, sys; "
    "bins = ['python3', 'Xvfb', 'xdotool', 'openbox', 'scrot', 'ffmpeg']; "
    "tools = {b: bool(shutil.which(b)) for b in bins}; "
    "tools['PIL'] = importlib.util.find_spec('PIL') is not None; "
    "print(json.dumps({'python_version': sys.version.split()[0], 'tools': tools}))"
)


def generate_setup_script(distro: str = DEFAULT_DISTRO) -> str:
    """Return the exact one-line WSL2 setup command to install sandbox GUI dependencies."""
    return (
        f"wsl -d {distro} -u root -- bash -lc "
        f'"apt-get update && apt-get install -y xvfb xdotool openbox scrot ffmpeg python3-pil"'
    )


def _decode_wsl_output(raw: bytes) -> str:
    """Decode wsl.exe stdout which is often UTF-16LE on Windows."""
    if not raw:
        return ""
    if b"\x00" in raw:
        try:
            return raw.decode("utf-16-le", errors="ignore").replace("\x00", "")
        except Exception:
            pass
    return raw.decode("utf-8", errors="ignore").replace("\x00", "")


class WslSandboxBackend:
    """Isolated WSL2 Xvfb desktop sandbox backend with clean readiness probing."""

    def __init__(self, distro: str = DEFAULT_DISTRO) -> None:
        self.distro = distro
        self._display = ":99"
        self._width = 1280
        self._height = 800
        self._proc: asyncio.subprocess.Process | None = None
        self._req_id = 0
        self._lock = asyncio.Lock()
        self._last_doctor: dict[str, Any] | None = None
        self._started = False

    @property
    def is_running(self) -> bool:
        return self._started and self._proc is not None and self._proc.returncode is None

    @staticmethod
    def generate_setup_script(distro: str = DEFAULT_DISTRO) -> str:
        return generate_setup_script(distro)

    def _run_doctor_sync(self) -> dict[str, Any]:
        setup_script = generate_setup_script(self.distro)
        if sys.platform != "win32":
            return {
                "ok": False,
                "ready": False,
                "wsl_available": False,
                "distro": self.distro,
                "distros": [],
                "distro_found": False,
                "tools": {},
                "missing": list(_REQUIRED_TOOLS + _OPTIONAL_TOOLS),
                "required_missing": list(_REQUIRED_TOOLS),
                "setup_script": setup_script,
                "message": "WSL2 sandbox is only applicable on Windows hosts.",
            }

        try:
            list_res = subprocess.run(
                ["wsl", "-l", "-q"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=8.0,
                check=False,
            )
        except FileNotFoundError:
            return {
                "ok": False,
                "ready": False,
                "wsl_available": False,
                "distro": self.distro,
                "distros": [],
                "distro_found": False,
                "tools": {},
                "missing": list(_REQUIRED_TOOLS + _OPTIONAL_TOOLS),
                "required_missing": list(_REQUIRED_TOOLS),
                "setup_script": setup_script,
                "message": "wsl.exe not found on PATH.",
            }
        except Exception as exc:
            return {
                "ok": False,
                "ready": False,
                "wsl_available": False,
                "distro": self.distro,
                "distros": [],
                "distro_found": False,
                "tools": {},
                "missing": list(_REQUIRED_TOOLS + _OPTIONAL_TOOLS),
                "required_missing": list(_REQUIRED_TOOLS),
                "setup_script": setup_script,
                "message": f"Failed to probe WSL: {exc}",
            }

        distros = [
            line.strip().lstrip("\ufeff")
            for line in _decode_wsl_output(list_res.stdout).splitlines()
            if line.strip()
        ]
        distro_found = any(d.lower() == self.distro.lower() for d in distros)
        if not distro_found:
            return {
                "ok": False,
                "ready": False,
                "wsl_available": True,
                "distro": self.distro,
                "distros": distros,
                "distro_found": False,
                "tools": {},
                "missing": list(_REQUIRED_TOOLS + _OPTIONAL_TOOLS),
                "required_missing": list(_REQUIRED_TOOLS),
                "setup_script": setup_script,
                "message": f"WSL distro '{self.distro}' not found. Available: {distros}",
            }

        try:
            probe_res = subprocess.run(
                ["wsl", "-d", self.distro, "--", "python3", "-c", _PROBE_SCRIPT],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15.0,
                check=False,
            )
            probe_out = _decode_wsl_output(probe_res.stdout).strip()
            probe_err = _decode_wsl_output(probe_res.stderr).strip()
            if probe_res.returncode != 0 or not probe_out:
                return {
                    "ok": False,
                    "ready": False,
                    "wsl_available": True,
                    "distro": self.distro,
                    "distros": distros,
                    "distro_found": True,
                    "tools": {},
                    "missing": list(_REQUIRED_TOOLS + _OPTIONAL_TOOLS),
                    "required_missing": list(_REQUIRED_TOOLS),
                    "setup_script": setup_script,
                    "message": f"python3 probe failed inside '{self.distro}': {probe_err or 'empty output'}",
                }
            payload = json.loads(probe_out.splitlines()[-1])
            tools: dict[str, bool] = payload.get("tools") or {}
        except Exception as exc:
            return {
                "ok": False,
                "ready": False,
                "wsl_available": True,
                "distro": self.distro,
                "distros": distros,
                "distro_found": True,
                "tools": {},
                "missing": list(_REQUIRED_TOOLS + _OPTIONAL_TOOLS),
                "required_missing": list(_REQUIRED_TOOLS),
                "setup_script": setup_script,
                "message": f"Probe error inside '{self.distro}': {exc}",
            }

        missing = [k for k in (*_REQUIRED_TOOLS, *_OPTIONAL_TOOLS) if not tools.get(k)]
        required_missing = [k for k in _REQUIRED_TOOLS if not tools.get(k)]
        ready = len(required_missing) == 0
        if ready:
            msg = f"WSL2 sandbox '{self.distro}' is ready (optional missing: {missing or 'none'})."
        else:
            msg = (
                f"WSL_SANDBOX_DEPS_MISSING: Missing required tools {required_missing} "
                f"in '{self.distro}'. Run: {setup_script}"
            )

        result = {
            "ok": True,
            "ready": ready,
            "wsl_available": True,
            "distro": self.distro,
            "distros": distros,
            "distro_found": True,
            "python_version": payload.get("python_version"),
            "tools": tools,
            "missing": missing,
            "required_missing": required_missing,
            "setup_script": setup_script,
            "message": msg,
        }
        self._last_doctor = result
        return result

    async def doctor(self) -> dict[str, Any]:
        """Probe WSL2 distro and GUI sandbox tool availability asynchronously."""
        return await asyncio.to_thread(self._run_doctor_sync)

    def _missing_deps_error(self, doc: dict[str, Any]) -> str:
        req = doc.get("required_missing") or list(_REQUIRED_TOOLS)
        return (
            f"WSL_SANDBOX_DEPS_MISSING: Missing {req} in WSL2 distro '{self.distro}'. "
            f"Install with: {doc.get('setup_script', generate_setup_script(self.distro))}"
        )

    async def _ensure_helper(self) -> tuple[bool, str | None]:
        if self._proc is not None and self._proc.returncode is None:
            return (True, None)

        doc = self._last_doctor or await self.doctor()
        if not doc.get("ready"):
            return (False, self._missing_deps_error(doc))

        # Pass helper script via base64 bootstrap so stdin stays cleanly reserved for NDJSON.
        script_b64 = base64.b64encode(_WSL_HELPER_SCRIPT.encode("utf-8")).decode("ascii")
        bootstrap = f"import base64; exec(base64.b64decode('{script_b64}').decode('utf-8'))"

        self._proc = await asyncio.create_subprocess_exec(
            "wsl",
            "-d",
            self.distro,
            "--",
            "python3",
            "-u",
            "-c",
            bootstrap,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        return (True, None)

    async def _rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        async with self._lock:
            ok, err = await self._ensure_helper()
            if not ok or self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
                return {"ok": False, "error": err or "WSL_SANDBOX_DEPS_MISSING"}

            self._req_id += 1
            req = {"id": self._req_id, "method": method, "params": params or {}}
            line = (json.dumps(req) + "\n").encode("utf-8")
            self._proc.stdin.write(line)
            await self._proc.stdin.drain()

            raw = await asyncio.wait_for(self._proc.stdout.readline(), timeout=timeout_s)
            if not raw:
                return {"ok": False, "error": "WSL sandbox helper terminated unexpectedly"}
            return json.loads(raw.decode("utf-8", errors="replace"))

    async def start(
        self,
        display: str = ":99",
        *,
        width: int = 1280,
        height: int = 800,
        start_wm: bool = True,
    ) -> ActionResult:
        """Start the isolated Xvfb virtual desktop inside WSL2."""
        before = snapshot_host_state()
        t0 = time.perf_counter()
        self._display = display
        self._width = width
        self._height = height

        doc = await self.doctor()
        if not doc.get("ready"):
            after = snapshot_host_state()
            return ActionResult(
                ok=False,
                backend_used="wsl_sandbox",
                action="wait",
                error=self._missing_deps_error(doc),
                error_code="WSL_SANDBOX_DEPS_MISSING",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                audit=build_interference_audit(before, after),
                metadata={"doctor": doc},
            )

        resp = await self._rpc(
            "start",
            {"display": display, "width": width, "height": height, "start_wm": start_wm},
        )
        ok = bool(resp.get("ok"))
        self._started = ok
        after = snapshot_host_state()
        return ActionResult(
            ok=ok,
            backend_used="wsl_sandbox",
            action="wait",
            error=None if ok else str(resp.get("error") or "Failed to start Xvfb"),
            error_code=None if ok else "WSL_START_FAILED",
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            audit=build_interference_audit(before, after),
            metadata={"message": f"WSL2 Xvfb started on {display}" if ok else "", **(resp.get("result") or {})},
        )

    async def launch_app(self, cmd: str | list[str]) -> ActionResult:
        """Launch a GUI application inside the isolated WSL2 Xvfb display."""
        before = snapshot_host_state()
        t0 = time.perf_counter()
        doc = self._last_doctor or await self.doctor()
        if not doc.get("ready"):
            after = snapshot_host_state()
            return ActionResult(
                ok=False,
                backend_used="wsl_sandbox",
                action="wait",
                error=self._missing_deps_error(doc),
                error_code="WSL_SANDBOX_DEPS_MISSING",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                audit=build_interference_audit(before, after),
                metadata={"doctor": doc},
            )

        resp = await self._rpc("launch_app", {"cmd": cmd})
        ok = bool(resp.get("ok"))
        after = snapshot_host_state()
        return ActionResult(
            ok=ok,
            backend_used="wsl_sandbox",
            action="wait",
            error=None if ok else str(resp.get("error") or "Failed to launch app"),
            error_code=None if ok else "WSL_LAUNCH_FAILED",
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            audit=build_interference_audit(before, after),
            metadata={"message": "Launched app in WSL2 sandbox" if ok else "", **(resp.get("result") or {})},
        )

    async def observe(self, *, include_screenshot: bool = True) -> Observation:
        """Observe visible X11 windows and optionally capture the Xvfb framebuffer."""
        t0 = time.perf_counter()
        doc = self._last_doctor or await self.doctor()
        if not doc.get("ready"):
            return Observation(
                hwnd=0,
                backend="wsl_sandbox",
                title=f"WSL2:{self.distro} ({self._display})",
                width=self._width,
                height=self._height,
                orig_width=self._width,
                orig_height=self._height,
                scale_x=1.0,
                scale_y=1.0,
                dpi=96,
                capture_backend="wsl_unavailable",
                elements=[],
                metadata={
                    "error": self._missing_deps_error(doc),
                    "doctor": doc,
                },
            )

        resp = await self._rpc("observe", {"include_screenshot": include_screenshot})
        elapsed = (time.perf_counter() - t0) * 1000.0
        result = resp.get("result") or {}
        elements: list[UIElement] = []
        for idx, win in enumerate(result.get("windows") or [], start=1):
            wid = win.get("window_id", idx)
            elements.append(
                UIElement(
                    ref_id=f"wsl:{wid}",
                    runtime_id=[int(wid)],
                    name=str(win.get("title") or f"X11Window {wid}"),
                    automation_id=str(wid),
                    control_type="Window",
                    class_name="X11Window",
                    rect=tuple(int(v) for v in (win.get("rect") or (0, 0, 0, 0))),
                    window_rel_rect=tuple(int(v) for v in (win.get("window_rel_rect") or (0, 0, 0, 0))),
                    enabled=True,
                    offscreen=False,
                    patterns=["Invoke"],
                    depth=1,
                    som_id=idx,
                    role="window",
                )
            )

        img_b64 = result.get("image_b64")
        fhash = ""
        if img_b64:
            fhash = hashlib.blake2b(base64.b64decode(img_b64), digest_size=8).hexdigest()

        return Observation(
            hwnd=0,
            backend="wsl_sandbox",
            title=f"WSL2:{self.distro} ({self._display})",
            image_b64=img_b64,
            image_format="png",
            width=int(result.get("width") or self._width),
            height=int(result.get("height") or self._height),
            orig_width=int(result.get("width") or self._width),
            orig_height=int(result.get("height") or self._height),
            scale_x=1.0,
            scale_y=1.0,
            dpi=96,
            capture_backend=str(result.get("capture_source", "none")),
            frame_hash=fhash,
            elements=elements,
            capture_ms=round(elapsed, 2),
            tree_ms=round(elapsed, 2),
            metadata={
                "display": self._display,
                "capture_source": result.get("capture_source", "none"),
                "ok": bool(resp.get("ok")),
                "error": resp.get("error"),
            },
        )

    async def act(self, action: ActionSpec | dict[str, Any]) -> ActionResult:
        """Execute an action inside the isolated WSL2 Xvfb desktop."""
        spec = action if isinstance(action, ActionSpec) else ActionSpec.model_validate(action)
        before = snapshot_host_state()
        t0 = time.perf_counter()

        doc = self._last_doctor or await self.doctor()
        if not doc.get("ready"):
            after = snapshot_host_state()
            return ActionResult(
                ok=False,
                backend_used="wsl_sandbox",
                action=spec.action,
                error=self._missing_deps_error(doc),
                error_code="WSL_SANDBOX_DEPS_MISSING",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                audit=build_interference_audit(before, after),
                metadata={"setup_script": doc.get("setup_script")},
            )

        payload = {
            "action": spec.action,
            "x": spec.x,
            "y": spec.y,
            "text": spec.text,
            "key": spec.key,
            "delta": spec.delta,
            "ms": spec.wait_ms if spec.wait_ms is not None else 250,
        }
        resp = await self._rpc("act", payload)
        ok = bool(resp.get("ok"))
        after = snapshot_host_state()
        return ActionResult(
            ok=ok,
            backend_used="wsl_sandbox",
            action=spec.action,
            verified=ok,
            error=None if ok else str(resp.get("error") or "WSL2 action failed"),
            error_code=None if ok else "WSL_ACTION_FAILED",
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            audit=build_interference_audit(before, after),
            metadata={"message": f"WSL2 action {spec.action} executed" if ok else "", **(resp.get("result") or {})},
        )

    async def close(self) -> None:
        """Cleanly terminate the WSL2 Xvfb helper and any launched sandbox processes."""
        self._started = False
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.returncode is None and proc.stdin is not None:
            try:
                proc.stdin.write(b'{"id": 999999, "method": "close", "params": {}}\n')
                await proc.stdin.drain()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
