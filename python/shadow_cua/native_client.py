"""Persistent async NDJSON stdio client for shadow-native.exe with safe read-only fallback."""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import json
import logging
import os
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional

from shadow_cua.protocol import InterferenceAudit, WindowInfo

logger = logging.getLogger("shadow_cua.native_client")

_DEFAULT_EXE = (
    Path(__file__).resolve().parents[2]
    / "crates"
    / "shadow-native"
    / "target"
    / "release"
    / "shadow-native.exe"
)


class NativeRPCError(RuntimeError):
    """Error returned by shadow-native.exe or transport layer."""

    def __init__(self, code: str, message: str, audit: Optional[InterferenceAudit] = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.audit = audit


def win32_audit_snapshot() -> tuple[tuple[int, int], int, int]:
    """Read-only Win32 interference snapshot: (cursor_xy, fg_hwnd, clipboard_seq)."""
    if sys.platform != "win32":
        return (0, 0), 0, 0
    user32 = ctypes.windll.user32
    pt = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(pt)):
        cursor = (0, 0)
    else:
        cursor = (int(pt.x), int(pt.y))
    fg_hwnd = int(user32.GetForegroundWindow() or 0)
    clip_seq = int(user32.GetClipboardSequenceNumber() or 0)
    return cursor, fg_hwnd, clip_seq


def _win32_fallback_list_windows(include_hidden: bool = False) -> list[WindowInfo]:
    """Read-only ctypes window enumeration fallback when shadow-native.exe is absent."""
    if sys.platform != "win32":
        return []
    user32 = ctypes.windll.user32
    windows: list[WindowInfo] = []

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    get_dpi = getattr(user32, "GetDpiForWindow", None)

    def _callback(hwnd, _lparam):
        visible = bool(user32.IsWindowVisible(hwnd))
        if not include_hidden and not visible:
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        title_buf = ctypes.create_unicode_buffer(max(1, length + 1))
        user32.GetWindowTextW(hwnd, title_buf, len(title_buf))
        title = title_buf.value
        if not include_hidden and not title:
            return True
        cls_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        rect = RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        dpi = 96
        if get_dpi is not None:
            try:
                val = int(get_dpi(hwnd))
                if val > 0:
                    dpi = val
            except Exception:
                dpi = 96
        windows.append(
            WindowInfo(
                hwnd=int(hwnd),
                pid=int(pid.value),
                title=title,
                class_name=cls_buf.value,
                process_name="",
                rect=(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
                dpi=dpi,
                scale=round(dpi / 96.0, 3),
                visible=visible,
                minimized=bool(user32.IsIconic(hwnd)),
                elevated=False,
            )
        )
        return True

    user32.EnumWindows(EnumWindowsProc(_callback), 0)
    return windows


class NativeClient:
    """Persistent async JSON-RPC NDJSON client for shadow-native.exe --stdio."""

    def __init__(
        self,
        exe_path: Optional[str | os.PathLike[str]] = None,
        *,
        default_timeout: float = 10.0,
        max_restarts: int = 3,
        allow_fallback: bool = True,
        audit_history_size: int = 500,
    ) -> None:
        self.exe_path = Path(exe_path) if exe_path else _DEFAULT_EXE
        self.default_timeout = default_timeout
        self.max_restarts = max_restarts
        self.allow_fallback = allow_fallback

        self._proc: Optional[asyncio.subprocess.Process] = None
        self._reader_task: Optional[asyncio.Task[None]] = None
        self._stderr_task: Optional[asyncio.Task[None]] = None
        self._write_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 1
        self._restarts = 0
        self._closed = False

        self.last_audit: Optional[InterferenceAudit] = None
        self.audit_history: deque[InterferenceAudit] = deque(maxlen=audit_history_size)
        self.using_fallback: bool = False

    @property
    def is_available(self) -> bool:
        return self.exe_path.is_file()

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def __aenter__(self) -> "NativeClient":
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def start(self) -> None:
        """Start the shadow-native.exe subprocess if present."""
        async with self._start_lock:
            self._closed = False
            if self.is_running:
                return
            if not self.exe_path.is_file():
                if self.allow_fallback:
                    self.using_fallback = True
                    logger.warning(
                        "shadow-native.exe not found at %s; using read-only Win32 fallback",
                        self.exe_path,
                    )
                    return
                raise FileNotFoundError(f"shadow-native.exe not found at {self.exe_path}")

            self.using_fallback = False
            self._proc = await asyncio.create_subprocess_exec(
                str(self.exe_path),
                "--stdio",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=32 * 1024 * 1024,  # 32 MB line limit for large base64 PNGs
            )
            self._reader_task = asyncio.create_task(self._read_loop(), name="shadow-native-reader")
            self._stderr_task = asyncio.create_task(self._drain_stderr(), name="shadow-native-stderr")
            logger.debug("Started shadow-native.exe pid=%s", self._proc.pid)

    async def close(self) -> None:
        """Terminate subprocess cleanly and cancel reader tasks."""
        self._closed = True
        proc = self._proc
        self._proc = None

        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(NativeRPCError("CLIENT_CLOSED", "NativeClient closed"))
        self._pending.clear()

        if proc is not None and proc.returncode is None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except Exception:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._reader_task = None
        self._stderr_task = None

    async def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError as exc:
                    logger.warning("Malformed JSON from shadow-native.exe: %s", exc)
                    continue
                req_id = msg.get("id")
                fut = self._pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("shadow-native stdout reader exited: %s", exc)
        finally:
            err = NativeRPCError("SUBPROCESS_EOF", "shadow-native.exe stdout closed")
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()

    async def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                logger.debug("[shadow-native] %s", line.decode("utf-8", errors="replace").rstrip())
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    def _record_audit(self, raw_audit: Optional[dict[str, Any]]) -> Optional[InterferenceAudit]:
        if not raw_audit:
            return None
        try:
            audit = InterferenceAudit.model_validate(raw_audit)
        except Exception:
            return None
        self.last_audit = audit
        self.audit_history.append(audit)
        return audit

    async def _ensure_running(self) -> None:
        if self._closed:
            raise NativeRPCError("CLIENT_CLOSED", "NativeClient is closed")
        if self.is_running:
            return
        if not self.exe_path.is_file():
            if self.allow_fallback:
                self.using_fallback = True
                return
            raise FileNotFoundError(f"shadow-native.exe not found at {self.exe_path}")
        if self._restarts > self.max_restarts:
            raise NativeRPCError("MAX_RESTARTS", "shadow-native.exe exceeded max restarts")
        if self._proc is not None:
            self._restarts += 1
        await self.start()

    async def call(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
        raise_on_error: bool = True,
    ) -> dict[str, Any]:
        """Send one JSON-RPC request and return the full response envelope."""
        await self._ensure_running()
        if self.using_fallback or not self.is_running:
            return self._fallback_call(method, params or {})

        req_id = self._next_id
        self._next_id += 1
        payload = json.dumps(
            {"id": req_id, "method": method, "params": params or {}},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8") + b"\n"

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut

        try:
            async with self._write_lock:
                proc = self._proc
                if proc is None or proc.stdin is None:
                    raise NativeRPCError("NOT_RUNNING", "shadow-native.exe stdin unavailable")
                proc.stdin.write(payload)
                await proc.stdin.drain()

            resp = await asyncio.wait_for(fut, timeout=timeout or self.default_timeout)
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            raise NativeRPCError("TIMEOUT", f"RPC {method} timed out after {timeout or self.default_timeout}s")
        except NativeRPCError:
            self._pending.pop(req_id, None)
            raise
        except Exception as exc:
            self._pending.pop(req_id, None)
            raise NativeRPCError("TRANSPORT_ERROR", str(exc)) from exc

        audit = self._record_audit(resp.get("audit"))
        if raise_on_error and not resp.get("ok", False):
            err = resp.get("error") or {}
            raise NativeRPCError(
                str(err.get("code", "RPC_ERROR")),
                str(err.get("message", "Unknown native RPC error")),
                audit=audit,
            )
        return resp

    def _fallback_call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        cur0, fg0, clip0 = win32_audit_snapshot()
        if method == "audit_state":
            result = {
                "cursor": list(cur0),
                "foreground_hwnd": fg0,
                "clipboard_seq": clip0,
            }
        elif method == "list_windows":
            wins = _win32_fallback_list_windows(include_hidden=bool(params.get("include_hidden", False)))
            result = {"windows": [w.model_dump() for w in wins]}
        elif method == "ping":
            result = {
                "version": "0.1.0-fallback",
                "dpi_aware": False,
                "wgc_available": False,
                "uia_ready": False,
            }
        else:
            raise NativeRPCError(
                "NATIVE_EXE_MISSING",
                f"shadow-native.exe not built at {self.exe_path}; method {method!r} requires native binary",
            )
        cur1, fg1, clip1 = win32_audit_snapshot()
        audit = InterferenceAudit.from_snapshots(
            cursor_before=cur0,
            cursor_after=cur1,
            fg_before=fg0,
            fg_after=fg1,
            clipboard_seq_before=clip0,
            clipboard_seq_after=clip1,
        )
        self.last_audit = audit
        self.audit_history.append(audit)
        return {
            "id": 0,
            "ok": True,
            "result": result,
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
            "audit": audit.model_dump(),
        }

    # --- 9 RPC Methods ---

    async def ping(self) -> dict[str, Any]:
        resp = await self.call("ping", {})
        return dict(resp.get("result") or {})

    async def audit_state(self) -> dict[str, Any]:
        resp = await self.call("audit_state", {})
        return dict(resp.get("result") or {})

    async def list_windows(self, include_hidden: bool = False) -> list[WindowInfo]:
        resp = await self.call("list_windows", {"include_hidden": include_hidden})
        raw = (resp.get("result") or {}).get("windows") or []
        return [WindowInfo.model_validate(w) for w in raw]

    async def spawn_background(
        self,
        exe: str,
        args: Optional[list[str]] = None,
        cwd: Optional[str] = None,
        timeout_ms: int = 5000,
        x: Optional[int] = None,
        y: Optional[int] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        send_to_back: bool = True,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "exe": exe,
            "args": args or [],
            "cwd": cwd,
            "timeout_ms": timeout_ms,
            "x": x,
            "y": y,
            "width": width,
            "height": height,
            "send_to_back": send_to_back,
        }
        resp = await self.call("spawn_background", params, timeout=max(5.0, timeout_ms / 1000.0 + 3.0))
        return dict(resp.get("result") or {})

    async def capture_window(
        self,
        hwnd: int,
        format: str = "png",
        quality: int = 80,
        max_width: int = 1280,
        prefer_wgc: bool = True,
    ) -> dict[str, Any]:
        resp = await self.call(
            "capture_window",
            {
                "hwnd": int(hwnd),
                "format": format,
                "quality": int(quality),
                "max_width": int(max_width),
                "prefer_wgc": bool(prefer_wgc),
            },
        )
        return dict(resp.get("result") or {})

    async def uia_tree(
        self,
        hwnd: int,
        max_depth: int = 8,
        max_elements: int = 300,
        interactive_only: bool = True,
        timeout_ms: int = 1000,
        query: Optional[str] = None,
        include_observations: bool = True,
        prefer_fast_win32: bool = True,
        use_cache: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "hwnd": int(hwnd),
            "max_depth": int(max_depth),
            "max_elements": int(max_elements),
            "interactive_only": bool(interactive_only),
            "timeout_ms": int(timeout_ms),
            "include_observations": bool(include_observations),
            "prefer_fast_win32": bool(prefer_fast_win32),
            "use_cache": bool(use_cache),
        }
        if query is not None:
            params["query"] = query
        resp = await self.call("uia_tree", params)
        return dict(resp.get("result") or {})

    async def uia_act(
        self,
        hwnd: int,
        ref_id: str,
        action: str,
        value: Optional[str] = None,
        scroll_amount: Optional[str] = None,
        scroll_axis: str = "vertical",
        restore_focus_if_stolen: bool = False,
    ) -> dict[str, Any]:
        resp = await self.call(
            "uia_act",
            {
                "hwnd": int(hwnd),
                "ref_id": ref_id,
                "action": action,
                "value": value,
                "scroll_amount": scroll_amount,
                "scroll_axis": scroll_axis,
                "restore_focus_if_stolen": bool(restore_focus_if_stolen),
            },
        )
        return dict(resp.get("result") or {})

    async def ocr_window(
        self,
        hwnd: int,
        *,
        region: list[int] | tuple[int, int, int, int] | None = None,
        lang: str = "auto",
        prefer_wgc: bool = True,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "hwnd": int(hwnd),
            "lang": str(lang),
            "prefer_wgc": bool(prefer_wgc),
        }
        if region is not None:
            if len(region) != 4:
                raise ValueError("region must be a 4-element [x, y, w, h] sequence")
            params["region"] = [int(v) for v in region]
        resp = await self.call("ocr_window", params)
        return dict(resp.get("result") or {})

    async def bg_input(
        self,
        hwnd: int,
        action: str,
        x: Optional[int] = None,
        y: Optional[int] = None,
        text: Optional[str] = None,
        key: Optional[str] = None,
        modifiers: Optional[list[str]] = None,
        delta: Optional[int] = None,
        coord_space: str = "window",
        to_x: Optional[int] = None,
        to_y: Optional[int] = None,
        steps: Optional[int] = None,
        step_delay_ms: Optional[int] = None,
        points: Optional[list[tuple[int, int]] | list[list[int]]] = None,
        target_class: Optional[str] = None,
        delivery_mode: str = "background",
        allow_foreground: bool = False,
        uia_hit_test: bool = True,
        force_post_message: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "hwnd": int(hwnd),
            "action": action,
            "x": x,
            "y": y,
            "text": text,
            "key": key,
            "modifiers": modifiers or [],
            "delta": delta,
            "coord_space": coord_space,
            "delivery_mode": delivery_mode,
            "allow_foreground": bool(allow_foreground),
            "uia_hit_test": bool(uia_hit_test),
            "force_post_message": bool(force_post_message),
        }
        if to_x is not None:
            params["to_x"] = int(to_x)
        if to_y is not None:
            params["to_y"] = int(to_y)
        if steps is not None:
            params["steps"] = int(steps)
        if step_delay_ms is not None:
            params["step_delay_ms"] = int(step_delay_ms)
        if points is not None:
            params["points"] = [[int(p[0]), int(p[1])] for p in points]
        if target_class is not None:
            params["target_class"] = target_class
        resp = await self.call("bg_input", params)
        return dict(resp.get("result") or {})

    # --- v2 Native RPC Methods ---

    async def launch_app(
        self,
        exe: str,
        args: Optional[list[str]] = None,
        cwd: Optional[str] = None,
        timeout_ms: int = 8000,
        x: Optional[int] = None,
        y: Optional[int] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        send_to_back: bool = True,
    ) -> dict[str, Any]:
        resp = await self.call(
            "launch_app",
            {
                "exe": exe,
                "args": args or [],
                "cwd": cwd,
                "timeout_ms": int(timeout_ms),
                "x": x,
                "y": y,
                "width": width,
                "height": height,
                "send_to_back": bool(send_to_back),
            },
            timeout=max(6.0, timeout_ms / 1000.0 + 4.0),
        )
        return dict(resp.get("result") or {})

    async def uia_hit_test(
        self,
        hwnd: int,
        x: int,
        y: int,
        coord_space: str = "window",
        invoke_if_supported: bool = False,
    ) -> dict[str, Any]:
        resp = await self.call(
            "uia_hit_test",
            {
                "hwnd": int(hwnd),
                "x": int(x),
                "y": int(y),
                "coord_space": coord_space,
                "invoke_if_supported": bool(invoke_if_supported),
            },
        )
        return dict(resp.get("result") or {})

    async def detect_bg_capability(
        self,
        hwnd: int,
        x: Optional[int] = None,
        y: Optional[int] = None,
        coord_space: str = "window",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"hwnd": int(hwnd), "coord_space": coord_space}
        if x is not None:
            params["x"] = int(x)
        if y is not None:
            params["y"] = int(y)
        resp = await self.call("detect_bg_capability", params)
        return dict(resp.get("result") or {})

    async def set_window_frame(
        self,
        hwnd: int,
        x: Optional[int] = None,
        y: Optional[int] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
    ) -> dict[str, Any]:
        resp = await self.call(
            "set_window_frame",
            {"hwnd": int(hwnd), "x": x, "y": y, "width": width, "height": height},
        )
        return dict(resp.get("result") or {})

    async def kill_app(
        self,
        *,
        pid: Optional[int] = None,
        hwnd: Optional[int] = None,
        force: bool = False,
    ) -> dict[str, Any]:
        resp = await self.call("kill_app", {"pid": pid, "hwnd": hwnd, "force": bool(force)})
        return dict(resp.get("result") or {})

    async def get_screen_size(self) -> dict[str, Any]:
        resp = await self.call("get_screen_size", {})
        return dict(resp.get("result") or {})

    async def capture_desktop(
        self,
        format: str = "png",
        quality: int = 80,
        max_width: int = 1920,
    ) -> dict[str, Any]:
        resp = await self.call(
            "capture_desktop",
            {"format": format, "quality": int(quality), "max_width": int(max_width)},
        )
        return dict(resp.get("result") or {})

    async def zoom_region(
        self,
        hwnd: int,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        padding: float = 0.20,
        format: str = "png",
        quality: int = 90,
    ) -> dict[str, Any]:
        resp = await self.call(
            "zoom_region",
            {
                "hwnd": int(hwnd),
                "x1": int(x1),
                "y1": int(y1),
                "x2": int(x2),
                "y2": int(y2),
                "padding": float(padding),
                "format": format,
                "quality": int(quality),
            },
        )
        return dict(resp.get("result") or {})

    async def debug_window_info(
        self,
        *,
        hwnd: Optional[int] = None,
        pid: Optional[int] = None,
    ) -> dict[str, Any]:
        resp = await self.call("debug_window_info", {"hwnd": hwnd, "pid": pid})
        return dict(resp.get("result") or {})

    async def clipboard_read(self, include_text: bool = False) -> dict[str, Any]:
        resp = await self.call("clipboard_read", {"include_text": bool(include_text)})
        return dict(resp.get("result") or {})

    async def clipboard_write(self, text: str) -> dict[str, Any]:
        resp = await self.call("clipboard_write", {"text": text})
        return dict(resp.get("result") or {})

    async def wait_visual_settle(
        self,
        hwnd: int,
        prev_hash: Optional[str] = None,
        timeout_ms: int = 1500,
        settle_ms: int = 120,
        poll_ms: int = 25,
    ) -> dict[str, Any]:
        resp = await self.call(
            "wait_visual_settle",
            {
                "hwnd": int(hwnd),
                "prev_hash": prev_hash,
                "timeout_ms": int(timeout_ms),
                "settle_ms": int(settle_ms),
                "poll_ms": int(poll_ms),
            },
            timeout=max(5.0, timeout_ms / 1000.0 + 3.0),
        )
        return dict(resp.get("result") or {})

    def interference_summary(self) -> dict[str, int]:
        focus_steals = sum(1 for a in self.audit_history if a.agent_stole_focus)
        clipboard_mutations = sum(1 for a in self.audit_history if a.clipboard_mutated)
        interfered = sum(1 for a in self.audit_history if a.interfered)
        return {
            "total_calls": len(self.audit_history),
            "interfered_count": interfered,
            "focus_steals": focus_steals,
            "clipboard_mutations": clipboard_mutations,
        }
