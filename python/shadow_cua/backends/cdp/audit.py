"""Read-only Win32 host interference telemetry for backend action audits.

Only invokes strictly read-only inspection APIs:
- GetCursorPos
- GetForegroundWindow
- GetClipboardSequenceNumber
- GetWindowThreadProcessId
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

from shadow_cua.protocol import InterferenceAudit

HostState = tuple[tuple[int, int], int, int]

if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)

    class _POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    _user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
    _user32.GetCursorPos.restype = wintypes.BOOL

    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND

    _user32.GetClipboardSequenceNumber.argtypes = []
    _user32.GetClipboardSequenceNumber.restype = wintypes.DWORD

    _user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
else:
    _user32 = None


def snapshot_host_state() -> HostState:
    """Capture (cursor_xy, foreground_hwnd, clipboard_seq) without side effects."""
    if _user32 is None:
        return ((0, 0), 0, 0)

    pt = _POINT()
    if _user32.GetCursorPos(ctypes.byref(pt)):
        cursor = (int(pt.x), int(pt.y))
    else:
        cursor = (0, 0)

    fg_hwnd = int(_user32.GetForegroundWindow() or 0)
    clip_seq = int(_user32.GetClipboardSequenceNumber())
    return (cursor, fg_hwnd, clip_seq)


def _hwnd_pid(hwnd: int) -> int:
    if _user32 is None or not hwnd:
        return 0
    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return int(pid.value)


def build_interference_audit(
    before: HostState,
    after: HostState,
    *,
    target_hwnd: int = 0,
    own_pid: int | None = None,
) -> InterferenceAudit:
    """Compute an InterferenceAudit comparing host state before and after an action."""
    cursor_before, fg_before, clip_before = before
    cursor_after, fg_after, clip_after = after

    agent_stole_focus = False
    if target_hwnd and fg_before != target_hwnd and fg_after == target_hwnd:
        agent_stole_focus = True
    elif own_pid and fg_after != fg_before:
        pid_before = _hwnd_pid(fg_before)
        pid_after = _hwnd_pid(fg_after)
        if pid_after == own_pid and pid_before != own_pid:
            agent_stole_focus = True

    clipboard_mutated = clip_before != clip_after
    interfered = agent_stole_focus or clipboard_mutated

    return InterferenceAudit(
        cursor_before=(int(cursor_before[0]), int(cursor_before[1])),
        cursor_after=(int(cursor_after[0]), int(cursor_after[1])),
        fg_before=fg_before,
        fg_after=fg_after,
        clipboard_seq_before=clip_before,
        clipboard_seq_after=clip_after,
        agent_stole_focus=agent_stole_focus,
        clipboard_mutated=clipboard_mutated,
        interfered=interfered,
    )
