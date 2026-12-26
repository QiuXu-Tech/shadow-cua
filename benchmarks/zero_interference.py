#!/usr/bin/env python3
"""Zero-interference static scanner, 500 Hz runtime sentinel, and fixture helpers.

All helpers in this file obey strict zero-interference: NEVER call
SetForegroundWindow, BringWindowToTop, SetActiveWindow, SwitchToThisWindow,
SetCursorPos, SendInput, mouse_event, keybd_event, OpenClipboard, or SetClipboardData.
"""

from __future__ import annotations

import ast
import ctypes
from ctypes import wintypes
import functools
import http.server
import json
import pathlib
import re
import subprocess
import sys
import threading
import time
from typing import Any

import urllib.request

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

FORBIDDEN_APIS = [
    "SendInput",
    "SetCursorPos",
    "mouse_event",
    "keybd_event",
    "SetForegroundWindow",
    "BringWindowToTop",
    "SetActiveWindow",
    "SwitchToThisWindow",
    "OpenClipboard",
    "SetClipboardData",
]

# UIA SetFocus() is also checked separately
FORBIDDEN_EXTRA = ["SetFocus"]


def _strip_rust_comments(source: str) -> str:
    """Remove // line comments and /* */ block comments while preserving line count."""
    out: list[str] = []
    i = 0
    n = len(source)
    in_str = False
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            while i < n and source[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i < n and not (source[i] == "*" and i + 1 < n and source[i + 1] == "/"):
                if source[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_rust_strings_and_comments(source: str) -> str:
    """Remove comments and string literal bodies for accurate code-call detection."""
    no_comments = _strip_rust_comments(source)
    # Remove double-quoted string literal contents
    return re.sub(r'"(?:\\.|[^"\\])*"', '""', no_comments)


def static_scan_forbidden_apis(
    targets: list[pathlib.Path] | None = None,
) -> dict[str, Any]:
    """Scan Rust and Python source trees for forbidden host-interference APIs."""
    if targets is None:
        targets = [
            REPO_ROOT / "crates" / "shadow-native" / "src",
            REPO_ROOT / "python" / "shadow_cua",
        ]

    opt_in_isolated = {
        str(pathlib.Path("crates/shadow-native/src/foreground_escalate.rs")),
        str(pathlib.Path("crates/shadow-native/src/clipboard.rs")),
    }
    code_hits: list[dict[str, Any]] = []
    literal_or_comment_mentions: list[dict[str, Any]] = []
    isolated_modules_seen: list[str] = []
    files_scanned = 0

    for root in targets:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix not in (".rs", ".py"):
                continue
            rel = str(path.relative_to(REPO_ROOT))
            if rel in opt_in_isolated:
                isolated_modules_seen.append(rel)
                continue
            files_scanned += 1
            raw = path.read_text(encoding="utf-8", errors="replace")

            if path.suffix == ".rs":
                code_only = _strip_rust_strings_and_comments(raw)
                for api in FORBIDDEN_APIS:
                    for m in re.finditer(rf"\b{re.escape(api)}\b", code_only):
                        line = code_only.count("\n", 0, m.start()) + 1
                        code_hits.append({"file": rel, "line": line, "api": api, "kind": "rust_code"})
                    for m in re.finditer(rf"\b{re.escape(api)}\b", raw):
                        line = raw.count("\n", 0, m.start()) + 1
                        if not any(h["file"] == rel and h["line"] == line and h["api"] == api for h in code_hits):
                            literal_or_comment_mentions.append({"file": rel, "line": line, "api": api})
                for api in FORBIDDEN_EXTRA:
                    for m in re.finditer(rf"\.{re.escape(api)}\s*\(", code_only):
                        line = code_only.count("\n", 0, m.start()) + 1
                        code_hits.append({"file": rel, "line": line, "api": api, "kind": "rust_call"})

            elif path.suffix == ".py":
                try:
                    tree = ast.parse(raw, filename=rel)
                except SyntaxError as exc:
                    code_hits.append({"file": rel, "line": exc.lineno or 0, "api": "SYNTAX_ERROR", "kind": str(exc)})
                    continue
                for node in ast.walk(tree):
                    if isinstance(node, ast.Name) and node.id in FORBIDDEN_APIS:
                        code_hits.append({"file": rel, "line": node.lineno, "api": node.id, "kind": "py_name"})
                    elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_APIS:
                        code_hits.append({"file": rel, "line": node.lineno, "api": node.attr, "kind": "py_attr"})
                    elif isinstance(node, ast.Call):
                        if isinstance(node.func, ast.Attribute) and node.func.attr in FORBIDDEN_EXTRA:
                            code_hits.append({"file": rel, "line": node.lineno, "api": node.func.attr, "kind": "py_call"})
                for api in FORBIDDEN_APIS:
                    for m in re.finditer(rf"\b{re.escape(api)}\b", raw):
                        line = raw.count("\n", 0, m.start()) + 1
                        if not any(h["file"] == rel and h["line"] == line and h["api"] == api for h in code_hits):
                            literal_or_comment_mentions.append({"file": rel, "line": line, "api": api})

    return {
        "files_scanned": files_scanned,
        "isolated_opt_in_modules": isolated_modules_seen,
        "code_hits": code_hits,
        "code_hit_count": len(code_hits),
        "literal_or_comment_mentions": literal_or_comment_mentions,
        "passed": len(code_hits) == 0,
    }


def win32_audit_snapshot() -> dict[str, Any]:
    """Read current Win32 cursor, foreground window, and clipboard sequence."""
    if sys.platform != "win32":
        return {"cursor": [0, 0], "foreground_hwnd": 0, "clipboard_seq": 0}
    user32 = ctypes.windll.user32
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    fg = int(user32.GetForegroundWindow() or 0)
    seq = int(user32.GetClipboardSequenceNumber())
    return {"cursor": [int(pt.x), int(pt.y)], "foreground_hwnd": fg, "clipboard_seq": seq}


class ZeroInterferenceSentinel:
    """500 Hz runtime sentinel monitoring cursor, foreground HWND, and clipboard."""

    def __init__(self, target_hwnds: set[int] | None = None, hz: float = 500.0) -> None:
        self.target_hwnds: set[int] = set(target_hwnds or ())
        self.interval_s = 1.0 / max(50.0, hz)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.samples = 0
        self.focus_changes: list[tuple[float, int, int]] = []
        self.focus_steals_to_target: list[tuple[float, int, int]] = []
        self.clipboard_mutations: list[tuple[float, int, int]] = []
        self.cursor_moves: list[tuple[float, list[int], list[int]]] = []
        self.initial: dict[str, Any] = {}
        self.final: dict[str, Any] = {}
        self._start_t = 0.0
        self._end_t = 0.0

    def add_target_hwnd(self, hwnd: int) -> None:
        if hwnd:
            self.target_hwnds.add(int(hwnd))

    def start(self) -> "ZeroInterferenceSentinel":
        self.initial = win32_audit_snapshot()
        self._start_t = time.perf_counter()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="zero-interference-sentinel")
        self._thread.start()
        return self

    def _run(self) -> None:
        user32 = ctypes.windll.user32
        pt = wintypes.POINT()
        prev_fg = int(self.initial["foreground_hwnd"])
        prev_seq = int(self.initial["clipboard_seq"])
        prev_xy = list(self.initial["cursor"])
        t0 = self._start_t

        while not self._stop.is_set():
            user32.GetCursorPos(ctypes.byref(pt))
            xy = [int(pt.x), int(pt.y)]
            fg = int(user32.GetForegroundWindow() or 0)
            seq = int(user32.GetClipboardSequenceNumber())
            elapsed = (time.perf_counter() - t0) * 1000.0
            self.samples += 1

            if fg != prev_fg:
                self.focus_changes.append((elapsed, prev_fg, fg))
                if fg in self.target_hwnds:
                    self.focus_steals_to_target.append((elapsed, prev_fg, fg))
                prev_fg = fg
            if seq != prev_seq:
                self.clipboard_mutations.append((elapsed, prev_seq, seq))
                prev_seq = seq
            if xy != prev_xy:
                self.cursor_moves.append((elapsed, prev_xy, xy))
                prev_xy = xy

            time.sleep(self.interval_s)

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
        self._end_t = time.perf_counter()
        self.final = win32_audit_snapshot()
        duration_s = max(0.001, self._end_t - self._start_t)
        return self.report(duration_s)

    def report(self, duration_s: float = 0.0) -> dict[str, Any]:
        return {
            "samples": self.samples,
            "effective_hz": round(self.samples / duration_s, 1) if duration_s > 0 else 0.0,
            "duration_s": round(duration_s, 3),
            "focus_change_count": len(self.focus_changes),
            "focus_steal_count": len(self.focus_steals_to_target),
            "clipboard_mutation_count": len(self.clipboard_mutations),
            "cursor_move_count": len(self.cursor_moves),
            "initial": self.initial,
            "final": self.final,
            "zero_focus_steals": len(self.focus_steals_to_target) == 0,
            "zero_clipboard_mutations": len(self.clipboard_mutations) == 0,
            "zero_cursor_moves": len(self.cursor_moves) == 0,
        }


class FixtureWin32Handle:
    """Lifecycle wrapper for benchmarks/fixture_win32_app.py."""

    def __init__(self, proc: subprocess.Popen[str], meta: dict[str, Any]) -> None:
        self.proc = proc
        self.hwnd: int = int(meta["hwnd"])
        self.pid: int = int(meta["pid"])
        self.port: int = int(meta["port"])
        self.url: str = str(meta["url"])
        self.title: str = str(meta["title"])
        self.rect: list[int] = list(meta["rect"])

    @classmethod
    def spawn(
        cls,
        python_exe: str | None = None,
        title: str = "Shadow-CUA Win32 Benchmark",
        x: int = 80,
        y: int = 80,
        width: int = 780,
        height: int = 510,
        timeout_s: float = 10.0,
    ) -> "FixtureWin32Handle":
        py = python_exe or sys.executable
        script = str(REPO_ROOT / "benchmarks" / "fixture_win32_app.py")
        proc = subprocess.Popen(
            [
                py,
                script,
                "--title", title,
                "--x", str(x),
                "--y", str(y),
                "--width", str(width),
                "--height", str(height),
                "--no-activate",
                "--start-lowered",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        deadline = time.time() + timeout_s
        assert proc.stdout is not None
        while time.time() < deadline:
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    err = proc.stderr.read() if proc.stderr else ""
                    raise RuntimeError(f"fixture_win32_app exited early ({proc.returncode}): {err}")
                time.sleep(0.02)
                continue
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
                if data.get("ready"):
                    # Drain stdout asynchronously so pipe never fills
                    threading.Thread(
                        target=lambda p=proc: [None for _ in p.stdout],
                        daemon=True,
                    ).start()
                    return cls(proc, data)
            except json.JSONDecodeError:
                continue
        proc.kill()
        raise TimeoutError("Timed out waiting for fixture_win32_app ready JSON")

    def state(self) -> dict[str, Any]:
        with urllib.request.urlopen(f"{self.url}/state", timeout=3.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def reset(self) -> dict[str, Any]:
        req = urllib.request.Request(f"{self.url}/reset", method="POST", data=b"")
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def set_tab(self, index: int) -> dict[str, Any]:
        req = urllib.request.Request(f"{self.url}/tab?index={index}", method="POST", data=b"")
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def close(self) -> None:
        try:
            req = urllib.request.Request(f"{self.url}/quit", method="POST", data=b"")
            with urllib.request.urlopen(req, timeout=2.0):
                pass
        except Exception:
            pass
        try:
            self.proc.wait(timeout=3.0)
        except Exception:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2.0)
            except Exception:
                self.proc.kill()


class OccluderWindow:
    """Harmless non-activated Win32 window placed directly over a fixture HWND.

    Never steals focus (uses WS_EX_NOACTIVATE + SW_SHOWNOACTIVATE + HWND_NOTOPMOST).
    """

    def __init__(self, target_hwnd: int, rect: list[int]) -> None:
        self.target_hwnd = target_hwnd
        self.rect = rect
        self.hwnd = 0
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> "OccluderWindow":
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=5.0):
            raise TimeoutError("Occluder window failed to create")
        return self

    def _run(self) -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

        LRESULT = ctypes.c_ssize_t
        WPARAM = ctypes.c_size_t
        LPARAM = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)

        user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
        user32.DefWindowProcW.restype = LRESULT
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
        user32.PostMessageW.restype = wintypes.BOOL
        user32.PostQuitMessage.argtypes = [ctypes.c_int]
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.GetMessageW.restype = wintypes.BOOL
        user32.RegisterClassExW.restype = wintypes.ATOM
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
        gdi32.CreateSolidBrush.restype = wintypes.HBRUSH

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT), ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON), ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH), ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR), ("hIconSm", wintypes.HICON),
            ]

        class MSG(ctypes.Structure):
            _fields_ = [
                ("hwnd", wintypes.HWND), ("message", wintypes.UINT),
                ("wParam", WPARAM), ("lParam", LPARAM),
                ("time", wintypes.DWORD), ("pt", wintypes.POINT),
            ]

        def wndproc(h: int, m: int, w: int, l: int) -> int:
            if m == 0x0010:  # WM_CLOSE
                user32.DestroyWindow(h)
                return 0
            if m == 0x0002:  # WM_DESTROY
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(h, m, w, l)

        wp_ref = WNDPROC(wndproc)
        hinst = kernel32.GetModuleHandleW(None)
        cls_name = f"ShadowCUAOccluder_{threading.get_ident()}"
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = wp_ref
        wc.hInstance = hinst
        wc.hbrBackground = gdi32.CreateSolidBrush(0x00242424)
        wc.lpszClassName = cls_name
        user32.RegisterClassExW(ctypes.byref(wc))

        l, t, r, b = self.rect
        w, h = max(400, r - l), max(300, b - t)
        WS_POPUP = 0x80000000
        WS_EX_NOACTIVATE = 0x08000000
        WS_EX_TOOLWINDOW = 0x00000080
        self.hwnd = user32.CreateWindowExW(
            WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
            cls_name,
            "Shadow-CUA Occluder",
            WS_POPUP,
            l, t, w, h,
            None, None, hinst, None,
        )
        # Ensure target is BELOW occluder, without activating either
        HWND_BOTTOM = wintypes.HWND(1)
        SWP_NOACTIVATE = 0x0010
        SWP_SHOWWINDOW = 0x0040
        user32.SetWindowPos(self.hwnd, wintypes.HWND(0), l, t, w, h, SWP_NOACTIVATE | SWP_SHOWWINDOW)
        user32.SetWindowPos(self.target_hwnd, wintypes.HWND(self.hwnd), 0, 0, 0, 0, 0x0001 | 0x0002 | SWP_NOACTIVATE)
        self._ready.set()

        msg = MSG()
        while not self._stop.is_set() and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def close(self) -> None:
        self._stop.set()
        if self.hwnd:
            try:
                ctypes.windll.user32.PostMessageW(self.hwnd, 0x0010, 0, 0)
            except Exception:
                pass
        if self._thread:
            self._thread.join(timeout=2.0)


class LocalFixtureServer:
    """Serves benchmarks/ directory over localhost on an ephemeral port."""

    def __init__(self, directory: pathlib.Path | None = None) -> None:
        self.directory = str(directory or (REPO_ROOT / "benchmarks"))
        self.server: http.server.ThreadingHTTPServer | None = None
        self.port = 0
        self._thread: threading.Thread | None = None

    @property
    def web_fixture_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/fixture_web_app.html"

    def start(self) -> "LocalFixtureServer":
        handler = functools.partial(QuietStaticHandler, directory=self.directory)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        if self.server:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
        if self._thread:
            self._thread.join(timeout=2.0)


class QuietStaticHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass


def check_orphan_processes() -> list[dict[str, Any]]:
    """Detect any lingering shadow-native, fixture, uvicorn, or test browser processes."""
    if sys.platform != "win32":
        return []
    ps_cmd = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { "
        "($_.ProcessId -ne $PID) -and ($_.Name -ne 'powershell.exe') -and ($_.Name -ne 'pwsh.exe') -and ("
        "($_.Name -eq 'shadow-native.exe') -or "
        "($_.CommandLine -like '*fixture_win32_app.py*') -or "
        "($_.CommandLine -like '*shadow_cua.hud*') -or "
        "($_.CommandLine -like '*uvicorn*shadow_cua*') -or "
        "(($_.Name -in @('chrome.exe','msedge.exe')) -and ($_.CommandLine -like '*shadow_cua_cdp_*'))"
        ") } | Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    out = proc.stdout.strip()
    if not out:
        return []
    try:
        data = json.loads(out)
        return data if isinstance(data, list) else [data]
    except json.JSONDecodeError:
        return [{"raw": out}]


def percentile(values: list[float], p: float) -> float:
    """Compute linear-interpolated percentile from a list of floats."""
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(s) - 1)
    if f == c:
        return float(s[f])
    return float(s[f] * (c - k) + s[c] * (k - f))
