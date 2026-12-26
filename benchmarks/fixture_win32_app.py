#!/usr/bin/env python3
"""Rich native Win32 desktop benchmark fixture app for Shadow-CUA verification.

Uses pure Win32 CreateWindowExW controls (SysTabControl32, BUTTON, EDIT,
COMBOBOX, LISTBOX, STATIC) so every widget exposes genuine Windows UI
Automation (UIA) providers AND genuine child HWNDs for PostMessage/bg_input
testing.

STRICT ZERO-INTERFERENCE: Never calls SetForegroundWindow, BringWindowToTop,
SetActiveWindow, SwitchToThisWindow, SetCursorPos, SendInput, OpenClipboard,
or SetClipboardData. Launches with SW_SHOWNOACTIVATE and HWND_BOTTOM.

Endpoints (localhost HTTP, ephemeral port by default):
  GET  /health   -> {"ok": true, "hwnd": ..., "pid": ...}
  GET  /state    -> full deterministic UI ground-truth JSON snapshot
  POST /reset    -> reset all controls and action log
  POST /tab?index=N -> switch visible tab (0, 1, 2)
  POST /quit     -> gracefully close window and exit
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import http.server
import json
import os
import sys
import threading
import time
import urllib.parse
from typing import Any

if sys.platform != "win32":
    raise SystemExit("fixture_win32_app.py requires Windows")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
comctl32 = ctypes.WinDLL("comctl32", use_last_error=True)

# 64-bit safe types
LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)

# Constants
WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_CLIPCHILDREN = 0x02000000
WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000
WS_TABSTOP = 0x00010000
WS_BORDER = 0x00800000
WS_VSCROLL = 0x00200000
WS_GROUP = 0x00020000
WS_EX_CLIENTEDGE = 0x00000200
WS_EX_NOACTIVATE = 0x08000000

SW_SHOWNOACTIVATE = 4
SW_HIDE = 0
SW_SHOW = 5
HWND_BOTTOM = wintypes.HWND(1)
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040

WM_CREATE = 0x0001
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_SETFONT = 0x0030
WM_NOTIFY = 0x004E
WM_COMMAND = 0x0111
WM_CTLCOLORSTATIC = 0x0138
WM_CTLCOLORBTN = 0x0135
WM_CTLCOLOREDIT = 0x0133
WM_USER = 0x0400

# Button styles / messages
BS_PUSHBUTTON = 0x00000000
BS_AUTOCHECKBOX = 0x00000003
BS_AUTORADIOBUTTON = 0x00000009
BS_GROUPBOX = 0x00000007
BM_GETCHECK = 0x00F0
BM_SETCHECK = 0x00F1
BST_UNCHECKED = 0
BST_CHECKED = 1
BN_CLICKED = 0

# Edit styles / notifications
ES_LEFT = 0x0000
ES_AUTOHSCROLL = 0x0080
ES_MULTILINE = 0x0004
ES_AUTOVSCROLL = 0x0040
ES_READONLY = 0x0800
EN_CHANGE = 0x0300

# Combobox styles / messages / notifications
CBS_DROPDOWNLIST = 0x0003
CBS_HASSTRINGS = 0x0200
CB_ADDSTRING = 0x0143
CB_SETCURSEL = 0x014E
CB_GETCURSEL = 0x0147
CB_GETLBTEXT = 0x0148
CB_GETLBTEXTLEN = 0x0149
CBN_SELCHANGE = 1

# Listbox styles / messages / notifications
LBS_NOTIFY = 0x0001
LBS_NOINTEGRALHEIGHT = 0x0100
LB_ADDSTRING = 0x0180
LB_RESETCONTENT = 0x0184
LB_GETCURSEL = 0x0188
LB_SETCURSEL = 0x0186
LB_GETTEXT = 0x0189
LB_GETTEXTLEN = 0x018A
LB_GETCOUNT = 0x018B
LBN_SELCHANGE = 1

# Static styles
SS_LEFT = 0x0000

# Tab control messages / notifications
TCM_FIRST = 0x1300
TCM_INSERTITEMW = TCM_FIRST + 62
TCM_GETCURSEL = TCM_FIRST + 11
TCM_SETCURSEL = TCM_FIRST + 12
TCIF_TEXT = 0x0001
TCN_SELCHANGE = -551

# Common controls
ICC_TAB_CLASSES = 0x00000008
COLOR_WINDOW = 5
COLOR_BTNFACE = 15
COLOR_BTNTEXT = 18
TRANSPARENT = 1

# Custom app messages
WM_APP_RESET = WM_USER + 101
WM_APP_SET_TAB = WM_USER + 102
WM_APP_READ_STATE = WM_USER + 103


class INITCOMMONCONTROLSEX(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("dwICC", wintypes.DWORD)]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class TCITEMW(ctypes.Structure):
    _fields_ = [
        ("mask", wintypes.UINT),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("pszText", wintypes.LPWSTR),
        ("cchTextMax", ctypes.c_int),
        ("iImage", ctypes.c_int),
        ("lParam", LPARAM),
    ]


class NMHDR(ctypes.Structure):
    _fields_ = [
        ("hwndFrom", wintypes.HWND),
        ("idFrom", ctypes.c_size_t),
        ("code", ctypes.c_int),
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", WPARAM),
        ("lParam", LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]


# Declare signatures for 64-bit safety
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.SendMessageW.restype = LRESULT
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
user32.SetWindowTextW.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.UpdateWindow.argtypes = [wintypes.HWND]
user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT), wintypes.BOOL]
user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
user32.LoadCursorW.restype = wintypes.HANDLE
user32.GetDpiForWindow.argtypes = [wintypes.HWND]
user32.GetDpiForWindow.restype = wintypes.UINT
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
gdi32.CreateFontW.restype = wintypes.HFONT
gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
gdi32.SetBkColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]


def _set_dpi_aware() -> None:
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass


def _get_text(hwnd: int) -> str:
    if not hwnd:
        return ""
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 2)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _get_checked(hwnd: int) -> bool:
    return bool(user32.SendMessageW(hwnd, BM_GETCHECK, 0, 0) == BST_CHECKED)


def _set_checked(hwnd: int, checked: bool) -> None:
    user32.SendMessageW(hwnd, BM_SETCHECK, BST_CHECKED if checked else BST_UNCHECKED, 0)


def _combo_get_text(hwnd: int) -> str:
    idx = user32.SendMessageW(hwnd, CB_GETCURSEL, 0, 0)
    if idx < 0:
        return ""
    length = user32.SendMessageW(hwnd, CB_GETLBTEXTLEN, idx, 0)
    if length < 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 2)
    user32.SendMessageW(hwnd, CB_GETLBTEXT, idx, ctypes.addressof(buf))
    return buf.value


def _listbox_get_selected(hwnd: int) -> str:
    idx = user32.SendMessageW(hwnd, LB_GETCURSEL, 0, 0)
    if idx < 0:
        return ""
    length = user32.SendMessageW(hwnd, LB_GETTEXTLEN, idx, 0)
    if length < 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 2)
    user32.SendMessageW(hwnd, LB_GETTEXT, idx, ctypes.addressof(buf))
    return buf.value


def _listbox_get_items(hwnd: int) -> list[str]:
    count = user32.SendMessageW(hwnd, LB_GETCOUNT, 0, 0)
    items: list[str] = []
    for i in range(max(0, count)):
        length = user32.SendMessageW(hwnd, LB_GETTEXTLEN, i, 0)
        buf = ctypes.create_unicode_buffer(max(1, length) + 2)
        user32.SendMessageW(hwnd, LB_GETTEXT, i, ctypes.addressof(buf))
        items.append(buf.value)
    return items


def _get_rect(hwnd: int) -> list[int]:
    rect = wintypes.RECT()
    if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return [rect.left, rect.top, rect.right, rect.bottom]
    return [0, 0, 0, 0]


# Control IDs
CID_TAB = 100
# Tab 0: Controls
CID_USERNAME = 201
CID_EMAIL = 202
CID_NOTES = 203
CID_BTN_SUBMIT = 210
CID_BTN_CLEAR = 211
CID_BTN_INC = 212
CID_BTN_DEC = 213
CID_BTN_SAVE_DRAFT = 214
CID_BTN_APPLY_FILTER = 215
CID_CHK_NOTIFY = 220
CID_CHK_AUTOSAVE = 221
CID_CHK_STRICT = 222
CID_RAD_LOW = 230
CID_RAD_MED = 231
CID_RAD_HIGH = 232
CID_CMB_REGION = 240
CID_LBL_COUNTER = 250
CID_LBL_LAST_ACTION = 251
CID_LBL_ACTION_COUNT = 252
CID_LBL_SUBMITTED = 253

# Tab 1: Records
CID_FILTER_EDIT = 301
CID_BTN_SEARCH = 302
CID_LIST_RECORDS = 310
CID_BTN_SELECT_FIRST = 320
CID_BTN_MARK_COMPLETE = 321
CID_BTN_ARCHIVE = 322
CID_BTN_ADD_ITEM = 323
CID_CHK_SHOW_ARCHIVED = 330
CID_LOG_EDIT = 340

# Tab 2: Settings
CID_CHK_DARK = 401
CID_CHK_TELEMETRY = 402
CID_CHK_SAFEGUARD = 403
CID_CHK_HOTRELOAD = 404
CID_CMB_LOGLEVEL = 410
CID_EDIT_ENDPOINT = 420
CID_BTN_TEST_CONN = 430
CID_BTN_RESET_DEFAULTS = 431
CID_BTN_PING_SVC = 432
CID_RAD_FAST = 440
CID_RAD_BALANCED = 441
CID_RAD_ACCURATE = 442

REGIONS = ["us-east", "eu-west", "ap-south", "local-dev"]
LOG_LEVELS = ["DEBUG", "INFO", "WARN", "ERROR"]
INITIAL_RECORDS = [
    "Alpha Task",
    "Beta Audit",
    "Gamma Build",
    "Delta Sync",
    "Epsilon Check",
    "Zeta Deploy",
    "Eta Review",
    "Theta Verify",
]


class Win32FixtureApp:
    def __init__(self, title: str, x: int, y: int, width: int, height: int, no_activate: bool) -> None:
        self.title = title
        self.x = x
        self.y = y
        self.width = width
        self.height = height
        self.no_activate = no_activate

        self.hwnd: int = 0
        self.tab_hwnd: int = 0
        self.hfont: int = 0
        self.bg_brush: int = 0
        self.controls: dict[int, int] = {}
        self.tab_controls: dict[int, list[int]] = {0: [], 1: [], 2: []}
        self.lock = threading.RLock()
        self._state_event = threading.Event()
        self._snapshot_cache: dict[str, Any] = {}
        self._suppress_events = False

        # App logical state
        self.active_tab = 0
        self.counter = 0
        self.action_count = 0
        self.last_action = "initialized"
        self.submitted_count = 0
        self.draft_saved_count = 0
        self.filter_applied_count = 0
        self.connection_tested_count = 0
        self.service_ping_count = 0
        self.last_submitted: dict[str, Any] | None = None
        self.completed_records: list[str] = []
        self.archived_records: list[str] = []
        self.all_records: list[str] = list(INITIAL_RECORDS)
        self.action_log: list[str] = []

        self._wndproc_ref = WNDPROC(self._wndproc)
        self.ready_event = threading.Event()
        self.http_port: int = 0

    def _log_event(self, event: str, detail: str = "") -> None:
        self.action_count += 1
        self.last_action = f"{event}: {detail}" if detail else event
        entry = f"[{self.action_count}] {self.last_action}"
        self.action_log.append(entry)
        if len(self.action_log) > 200:
            self.action_log = self.action_log[-200:]
        self._update_status_labels()
        self._update_log_edit()
        try:
            print(json.dumps({"event": event, "detail": detail, "action_count": self.action_count}), flush=True)
        except Exception:
            pass

    def _update_status_labels(self) -> None:
        if CID_LBL_COUNTER in self.controls:
            user32.SetWindowTextW(self.controls[CID_LBL_COUNTER], f"Counter: {self.counter}")
        if CID_LBL_LAST_ACTION in self.controls:
            user32.SetWindowTextW(self.controls[CID_LBL_LAST_ACTION], f"Last Action: {self.last_action}")
        if CID_LBL_ACTION_COUNT in self.controls:
            user32.SetWindowTextW(self.controls[CID_LBL_ACTION_COUNT], f"Actions: {self.action_count}")
        if CID_LBL_SUBMITTED in self.controls:
            user32.SetWindowTextW(self.controls[CID_LBL_SUBMITTED], f"Submitted: {self.submitted_count}")

    def _update_log_edit(self) -> None:
        hwnd = self.controls.get(CID_LOG_EDIT)
        if hwnd:
            text = "\r\n".join(self.action_log[-20:])
            self._suppress_events = True
            try:
                user32.SetWindowTextW(hwnd, text)
            finally:
                self._suppress_events = False

    def _ctrl(
        self,
        tab: int | None,
        cls: str,
        text: str,
        style: int,
        x: int,
        y: int,
        w: int,
        h: int,
        cid: int,
        ex_style: int = 0,
    ) -> int:
        hwnd = user32.CreateWindowExW(
            ex_style,
            cls,
            text,
            WS_CHILD | WS_VISIBLE | style,
            x, y, w, h,
            self.hwnd,
            ctypes.c_void_p(cid),
            kernel32.GetModuleHandleW(None),
            None,
        )
        if self.hfont:
            user32.SendMessageW(hwnd, WM_SETFONT, self.hfont, 1)
        if cid:
            self.controls[cid] = hwnd
        if tab is not None:
            self.tab_controls[tab].append(hwnd)
        return hwnd

    def _build_ui(self) -> None:
        self.bg_brush = gdi32.CreateSolidBrush(0x00F6F4F2)  # light neutral BGR
        # Crisp Segoe UI font
        self.hfont = gdi32.CreateFontW(
            -14, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI"
        )

        # Tab control
        self.tab_hwnd = user32.CreateWindowExW(
            0,
            "SysTabControl32",
            "",
            WS_CHILD | WS_VISIBLE | WS_TABSTOP,
            12, 10, 740, 32,
            self.hwnd,
            ctypes.c_void_p(CID_TAB),
            kernel32.GetModuleHandleW(None),
            None,
        )
        if self.hfont:
            user32.SendMessageW(self.tab_hwnd, WM_SETFONT, self.hfont, 1)
        for idx, label in enumerate(["Controls", "Records", "Settings"]):
            item = TCITEMW()
            item.mask = TCIF_TEXT
            buf = ctypes.create_unicode_buffer(label)
            item.pszText = ctypes.cast(buf, wintypes.LPWSTR)
            user32.SendMessageW(self.tab_hwnd, TCM_INSERTITEMW, idx, ctypes.addressof(item))

        # --- TAB 0: Controls ---
        self._ctrl(0, "STATIC", "Username:", SS_LEFT, 24, 62, 100, 22, 0)
        self._ctrl(0, "EDIT", "", ES_LEFT | ES_AUTOHSCROLL | WS_TABSTOP, 130, 58, 220, 26, CID_USERNAME, WS_EX_CLIENTEDGE)

        self._ctrl(0, "STATIC", "Email:", SS_LEFT, 24, 98, 100, 22, 0)
        self._ctrl(0, "EDIT", "", ES_LEFT | ES_AUTOHSCROLL | WS_TABSTOP, 130, 94, 220, 26, CID_EMAIL, WS_EX_CLIENTEDGE)

        self._ctrl(0, "STATIC", "Region:", SS_LEFT, 24, 134, 100, 22, 0)
        cmb = self._ctrl(0, "COMBOBOX", "", CBS_DROPDOWNLIST | CBS_HASSTRINGS | WS_VSCROLL | WS_TABSTOP, 130, 130, 220, 160, CID_CMB_REGION)
        for r in REGIONS:
            buf = ctypes.create_unicode_buffer(r)
            user32.SendMessageW(cmb, CB_ADDSTRING, 0, ctypes.addressof(buf))
        user32.SendMessageW(cmb, CB_SETCURSEL, 0, 0)

        self._ctrl(0, "STATIC", "Notes:", SS_LEFT, 24, 172, 100, 22, 0)
        self._ctrl(0, "EDIT", "", ES_LEFT | ES_MULTILINE | ES_AUTOVSCROLL | WS_VSCROLL | WS_TABSTOP, 130, 170, 220, 88, CID_NOTES, WS_EX_CLIENTEDGE)

        # Checkboxes
        self._ctrl(0, "BUTTON", "Options", BS_GROUPBOX, 382, 54, 180, 120, 0)
        self._ctrl(0, "BUTTON", "Enable Notifications", BS_AUTOCHECKBOX | WS_TABSTOP, 396, 78, 158, 24, CID_CHK_NOTIFY)
        self._ctrl(0, "BUTTON", "Auto Save", BS_AUTOCHECKBOX | WS_TABSTOP, 396, 106, 158, 24, CID_CHK_AUTOSAVE)
        self._ctrl(0, "BUTTON", "Strict Mode", BS_AUTOCHECKBOX | WS_TABSTOP, 396, 134, 158, 24, CID_CHK_STRICT)

        # Radio buttons
        self._ctrl(0, "BUTTON", "Priority", BS_GROUPBOX, 576, 54, 168, 120, 0)
        self._ctrl(0, "BUTTON", "Priority Low", BS_AUTORADIOBUTTON | WS_GROUP | WS_TABSTOP, 590, 78, 140, 24, CID_RAD_LOW)
        self._ctrl(0, "BUTTON", "Priority Medium", BS_AUTORADIOBUTTON | WS_TABSTOP, 590, 106, 140, 24, CID_RAD_MED)
        self._ctrl(0, "BUTTON", "Priority High", BS_AUTORADIOBUTTON | WS_TABSTOP, 590, 134, 140, 24, CID_RAD_HIGH)

        # Buttons row 1 & 2
        self._ctrl(0, "BUTTON", "Submit Form", BS_PUSHBUTTON | WS_TABSTOP, 382, 190, 114, 32, CID_BTN_SUBMIT)
        self._ctrl(0, "BUTTON", "Clear Fields", BS_PUSHBUTTON | WS_TABSTOP, 506, 190, 114, 32, CID_BTN_CLEAR)
        self._ctrl(0, "BUTTON", "Save Draft", BS_PUSHBUTTON | WS_TABSTOP, 630, 190, 114, 32, CID_BTN_SAVE_DRAFT)
        self._ctrl(0, "BUTTON", "Increment", BS_PUSHBUTTON | WS_TABSTOP, 382, 232, 114, 32, CID_BTN_INC)
        self._ctrl(0, "BUTTON", "Decrement", BS_PUSHBUTTON | WS_TABSTOP, 506, 232, 114, 32, CID_BTN_DEC)
        self._ctrl(0, "BUTTON", "Apply Filter", BS_PUSHBUTTON | WS_TABSTOP, 630, 232, 114, 32, CID_BTN_APPLY_FILTER)

        # Status labels (persistent on tab 0)
        self._ctrl(0, "BUTTON", "Live Status", BS_GROUPBOX, 24, 282, 720, 128, 0)
        self._ctrl(0, "STATIC", "Counter: 0", SS_LEFT, 42, 310, 220, 24, CID_LBL_COUNTER)
        self._ctrl(0, "STATIC", "Submitted: 0", SS_LEFT, 280, 310, 220, 24, CID_LBL_SUBMITTED)
        self._ctrl(0, "STATIC", "Actions: 0", SS_LEFT, 520, 310, 200, 24, CID_LBL_ACTION_COUNT)
        self._ctrl(0, "STATIC", "Last Action: initialized", SS_LEFT, 42, 350, 680, 42, CID_LBL_LAST_ACTION)

        # --- TAB 1: Records ---
        self._ctrl(1, "STATIC", "Filter Records:", SS_LEFT, 24, 62, 110, 22, 0)
        self._ctrl(1, "EDIT", "", ES_LEFT | ES_AUTOHSCROLL | WS_TABSTOP, 136, 58, 260, 26, CID_FILTER_EDIT, WS_EX_CLIENTEDGE)
        self._ctrl(1, "BUTTON", "Run Search", BS_PUSHBUTTON | WS_TABSTOP, 410, 56, 110, 28, CID_BTN_SEARCH)
        self._ctrl(1, "BUTTON", "Show Archived", BS_AUTOCHECKBOX | WS_TABSTOP, 540, 58, 160, 24, CID_CHK_SHOW_ARCHIVED)

        self._ctrl(1, "LISTBOX", "", LBS_NOTIFY | LBS_NOINTEGRALHEIGHT | WS_VSCROLL | WS_TABSTOP, 24, 98, 372, 210, CID_LIST_RECORDS, WS_EX_CLIENTEDGE)
        self._ctrl(1, "BUTTON", "Select First", BS_PUSHBUTTON | WS_TABSTOP, 414, 98, 140, 32, CID_BTN_SELECT_FIRST)
        self._ctrl(1, "BUTTON", "Mark Complete", BS_PUSHBUTTON | WS_TABSTOP, 414, 140, 140, 32, CID_BTN_MARK_COMPLETE)
        self._ctrl(1, "BUTTON", "Archive Selected", BS_PUSHBUTTON | WS_TABSTOP, 414, 182, 140, 32, CID_BTN_ARCHIVE)
        self._ctrl(1, "BUTTON", "Add Item", BS_PUSHBUTTON | WS_TABSTOP, 414, 224, 140, 32, CID_BTN_ADD_ITEM)

        self._ctrl(1, "STATIC", "Event Log:", SS_LEFT, 24, 320, 100, 22, 0)
        self._ctrl(1, "EDIT", "", ES_LEFT | ES_MULTILINE | ES_AUTOVSCROLL | ES_READONLY | WS_VSCROLL, 24, 344, 720, 106, CID_LOG_EDIT, WS_EX_CLIENTEDGE)

        # --- TAB 2: Settings ---
        self._ctrl(2, "BUTTON", "Feature Flags", BS_GROUPBOX, 24, 58, 280, 150, 0)
        self._ctrl(2, "BUTTON", "Dark Theme", BS_AUTOCHECKBOX | WS_TABSTOP, 40, 84, 200, 24, CID_CHK_DARK)
        self._ctrl(2, "BUTTON", "Telemetry", BS_AUTOCHECKBOX | WS_TABSTOP, 40, 114, 200, 24, CID_CHK_TELEMETRY)
        self._ctrl(2, "BUTTON", "Safe Guard", BS_AUTOCHECKBOX | WS_TABSTOP, 40, 144, 200, 24, CID_CHK_SAFEGUARD)
        self._ctrl(2, "BUTTON", "Hot Reload", BS_AUTOCHECKBOX | WS_TABSTOP, 40, 174, 200, 24, CID_CHK_HOTRELOAD)

        self._ctrl(2, "BUTTON", "Execution Mode", BS_GROUPBOX, 324, 58, 220, 150, 0)
        self._ctrl(2, "BUTTON", "Mode Fast", BS_AUTORADIOBUTTON | WS_GROUP | WS_TABSTOP, 340, 84, 160, 24, CID_RAD_FAST)
        self._ctrl(2, "BUTTON", "Mode Balanced", BS_AUTORADIOBUTTON | WS_TABSTOP, 340, 114, 160, 24, CID_RAD_BALANCED)
        self._ctrl(2, "BUTTON", "Mode Accurate", BS_AUTORADIOBUTTON | WS_TABSTOP, 340, 144, 160, 24, CID_RAD_ACCURATE)

        self._ctrl(2, "STATIC", "Log Level:", SS_LEFT, 24, 232, 100, 22, 0)
        cmb2 = self._ctrl(2, "COMBOBOX", "", CBS_DROPDOWNLIST | CBS_HASSTRINGS | WS_VSCROLL | WS_TABSTOP, 130, 228, 174, 160, CID_CMB_LOGLEVEL)
        for lvl in LOG_LEVELS:
            buf = ctypes.create_unicode_buffer(lvl)
            user32.SendMessageW(cmb2, CB_ADDSTRING, 0, ctypes.addressof(buf))
        user32.SendMessageW(cmb2, CB_SETCURSEL, 1, 0)

        self._ctrl(2, "STATIC", "Endpoint:", SS_LEFT, 24, 272, 100, 22, 0)
        self._ctrl(2, "EDIT", "http://127.0.0.1:8080", ES_LEFT | ES_AUTOHSCROLL | WS_TABSTOP, 130, 268, 414, 26, CID_EDIT_ENDPOINT, WS_EX_CLIENTEDGE)

        self._ctrl(2, "BUTTON", "Test Connection", BS_PUSHBUTTON | WS_TABSTOP, 24, 320, 150, 34, CID_BTN_TEST_CONN)
        self._ctrl(2, "BUTTON", "Reset Defaults", BS_PUSHBUTTON | WS_TABSTOP, 190, 320, 150, 34, CID_BTN_RESET_DEFAULTS)
        self._ctrl(2, "BUTTON", "Ping Service", BS_PUSHBUTTON | WS_TABSTOP, 356, 320, 150, 34, CID_BTN_PING_SVC)

        self._apply_defaults()
        self._refresh_records_list()
        self._switch_tab(0, log_change=False)

    def _apply_defaults(self) -> None:
        self._suppress_events = True
        try:
            user32.SetWindowTextW(self.controls[CID_USERNAME], "")
            user32.SetWindowTextW(self.controls[CID_EMAIL], "")
            user32.SetWindowTextW(self.controls[CID_NOTES], "")
            user32.SetWindowTextW(self.controls[CID_FILTER_EDIT], "")
            user32.SetWindowTextW(self.controls[CID_EDIT_ENDPOINT], "http://127.0.0.1:8080")
            user32.SendMessageW(self.controls[CID_CMB_REGION], CB_SETCURSEL, 0, 0)
            user32.SendMessageW(self.controls[CID_CMB_LOGLEVEL], CB_SETCURSEL, 1, 0)

            _set_checked(self.controls[CID_CHK_NOTIFY], False)
            _set_checked(self.controls[CID_CHK_AUTOSAVE], True)
            _set_checked(self.controls[CID_CHK_STRICT], False)
            _set_checked(self.controls[CID_CHK_SHOW_ARCHIVED], False)
            _set_checked(self.controls[CID_CHK_DARK], False)
            _set_checked(self.controls[CID_CHK_TELEMETRY], False)
            _set_checked(self.controls[CID_CHK_SAFEGUARD], True)
            _set_checked(self.controls[CID_CHK_HOTRELOAD], False)

            _set_checked(self.controls[CID_RAD_LOW], False)
            _set_checked(self.controls[CID_RAD_MED], True)
            _set_checked(self.controls[CID_RAD_HIGH], False)
            _set_checked(self.controls[CID_RAD_FAST], False)
            _set_checked(self.controls[CID_RAD_BALANCED], True)
            _set_checked(self.controls[CID_RAD_ACCURATE], False)

            self.counter = 0
            self.action_count = 0
            self.last_action = "reset"
            self.submitted_count = 0
            self.draft_saved_count = 0
            self.filter_applied_count = 0
            self.connection_tested_count = 0
            self.service_ping_count = 0
            self.last_submitted = None
            self.completed_records = []
            self.archived_records = []
            self.all_records = list(INITIAL_RECORDS)
            self.action_log = []
            self._refresh_records_list()
            self._update_status_labels()
            user32.SetWindowTextW(self.controls[CID_LOG_EDIT], "")
        finally:
            self._suppress_events = False

    def _refresh_records_list(self) -> None:
        lb = self.controls.get(CID_LIST_RECORDS)
        if not lb:
            return
        query = _get_text(self.controls.get(CID_FILTER_EDIT, 0)).strip().lower()
        show_archived = _get_checked(self.controls.get(CID_CHK_SHOW_ARCHIVED, 0))
        prev_sel = _listbox_get_selected(lb)
        user32.SendMessageW(lb, LB_RESETCONTENT, 0, 0)
        sel_idx = -1
        idx = 0
        for item in self.all_records:
            if not show_archived and item in self.archived_records:
                continue
            if query and query not in item.lower():
                continue
            display = f"{item} [DONE]" if item in self.completed_records else item
            if item in self.archived_records:
                display = f"{display} [ARCHIVED]"
            buf = ctypes.create_unicode_buffer(display)
            user32.SendMessageW(lb, LB_ADDSTRING, 0, ctypes.addressof(buf))
            if display == prev_sel or item == prev_sel:
                sel_idx = idx
            idx += 1
        if sel_idx >= 0:
            user32.SendMessageW(lb, LB_SETCURSEL, sel_idx, 0)

    def _switch_tab(self, index: int, log_change: bool = True) -> None:
        index = max(0, min(2, index))
        self.active_tab = index
        user32.SendMessageW(self.tab_hwnd, TCM_SETCURSEL, index, 0)
        for tab_idx, hwnds in self.tab_controls.items():
            cmd = SW_SHOW if tab_idx == index else SW_HIDE
            for h in hwnds:
                user32.ShowWindow(h, cmd)
        user32.InvalidateRect(self.hwnd, None, True)
        if log_change and not self._suppress_events:
            self._log_event("tab_change", str(index))

    def _get_priority(self) -> str:
        if _get_checked(self.controls.get(CID_RAD_LOW, 0)):
            return "low"
        if _get_checked(self.controls.get(CID_RAD_HIGH, 0)):
            return "high"
        return "medium"

    def _get_mode(self) -> str:
        if _get_checked(self.controls.get(CID_RAD_FAST, 0)):
            return "fast"
        if _get_checked(self.controls.get(CID_RAD_ACCURATE, 0)):
            return "accurate"
        return "balanced"

    def read_state_direct(self) -> dict[str, Any]:
        """Thread-safe snapshot read executed on UI thread via WM_APP_READ_STATE."""
        lb = self.controls.get(CID_LIST_RECORDS, 0)
        selected_raw = _listbox_get_selected(lb)
        selected_base = selected_raw.replace(" [DONE]", "").replace(" [ARCHIVED]", "")
        dpi = 96
        try:
            dpi = int(user32.GetDpiForWindow(self.hwnd)) or 96
        except Exception:
            pass
        return {
            "hwnd": int(self.hwnd),
            "pid": os.getpid(),
            "title": self.title,
            "rect": _get_rect(self.hwnd),
            "dpi": dpi,
            "active_tab": self.active_tab,
            "counter": self.counter,
            "action_count": self.action_count,
            "last_action": self.last_action,
            "submitted_count": self.submitted_count,
            "draft_saved_count": self.draft_saved_count,
            "filter_applied_count": self.filter_applied_count,
            "connection_tested_count": self.connection_tested_count,
            "service_ping_count": self.service_ping_count,
            "last_submitted": self.last_submitted,
            "username": _get_text(self.controls.get(CID_USERNAME, 0)),
            "email": _get_text(self.controls.get(CID_EMAIL, 0)),
            "notes": _get_text(self.controls.get(CID_NOTES, 0)),
            "region": _combo_get_text(self.controls.get(CID_CMB_REGION, 0)),
            "notifications": _get_checked(self.controls.get(CID_CHK_NOTIFY, 0)),
            "auto_save": _get_checked(self.controls.get(CID_CHK_AUTOSAVE, 0)),
            "strict_mode": _get_checked(self.controls.get(CID_CHK_STRICT, 0)),
            "priority": self._get_priority(),
            "filter_query": _get_text(self.controls.get(CID_FILTER_EDIT, 0)),
            "show_archived": _get_checked(self.controls.get(CID_CHK_SHOW_ARCHIVED, 0)),
            "visible_records": _listbox_get_items(lb),
            "selected_record": selected_base,
            "completed_records": list(self.completed_records),
            "archived_records": list(self.archived_records),
            "dark_theme": _get_checked(self.controls.get(CID_CHK_DARK, 0)),
            "telemetry": _get_checked(self.controls.get(CID_CHK_TELEMETRY, 0)),
            "safe_guard": _get_checked(self.controls.get(CID_CHK_SAFEGUARD, 0)),
            "hot_reload": _get_checked(self.controls.get(CID_CHK_HOTRELOAD, 0)),
            "log_level": _combo_get_text(self.controls.get(CID_CMB_LOGLEVEL, 0)),
            "endpoint": _get_text(self.controls.get(CID_EDIT_ENDPOINT, 0)),
            "mode": self._get_mode(),
            "log_tail": self.action_log[-10:],
        }

    def get_state_threadsafe(self) -> dict[str, Any]:
        with self.lock:
            self._state_event.clear()
            user32.SendMessageW(self.hwnd, WM_APP_READ_STATE, 0, 0)
            return dict(self._snapshot_cache)

    def _handle_command(self, cid: int, code: int) -> None:
        if self._suppress_events:
            return
        if code == BN_CLICKED:
            if cid == CID_BTN_SUBMIT:
                self.submitted_count += 1
                self.last_submitted = {
                    "username": _get_text(self.controls[CID_USERNAME]),
                    "email": _get_text(self.controls[CID_EMAIL]),
                    "region": _combo_get_text(self.controls[CID_CMB_REGION]),
                    "notes": _get_text(self.controls[CID_NOTES]),
                    "priority": self._get_priority(),
                    "notifications": _get_checked(self.controls[CID_CHK_NOTIFY]),
                    "auto_save": _get_checked(self.controls[CID_CHK_AUTOSAVE]),
                    "strict_mode": _get_checked(self.controls[CID_CHK_STRICT]),
                }
                self._log_event("submit_form", self.last_submitted["username"] or "empty")
            elif cid == CID_BTN_CLEAR:
                self._suppress_events = True
                try:
                    user32.SetWindowTextW(self.controls[CID_USERNAME], "")
                    user32.SetWindowTextW(self.controls[CID_EMAIL], "")
                    user32.SetWindowTextW(self.controls[CID_NOTES], "")
                finally:
                    self._suppress_events = False
                self._log_event("clear_fields")
            elif cid == CID_BTN_INC:
                self.counter += 1
                self._log_event("increment", str(self.counter))
            elif cid == CID_BTN_DEC:
                self.counter -= 1
                self._log_event("decrement", str(self.counter))
            elif cid == CID_BTN_SAVE_DRAFT:
                self.draft_saved_count += 1
                self._log_event("save_draft", str(self.draft_saved_count))
            elif cid == CID_BTN_APPLY_FILTER:
                self.filter_applied_count += 1
                self._log_event("apply_filter", str(self.filter_applied_count))
            elif cid in (CID_CHK_NOTIFY, CID_CHK_AUTOSAVE, CID_CHK_STRICT, CID_CHK_DARK,
                         CID_CHK_TELEMETRY, CID_CHK_SAFEGUARD, CID_CHK_HOTRELOAD):
                names = {
                    CID_CHK_NOTIFY: "notifications",
                    CID_CHK_AUTOSAVE: "auto_save",
                    CID_CHK_STRICT: "strict_mode",
                    CID_CHK_DARK: "dark_theme",
                    CID_CHK_TELEMETRY: "telemetry",
                    CID_CHK_SAFEGUARD: "safe_guard",
                    CID_CHK_HOTRELOAD: "hot_reload",
                }
                self._log_event("toggle", f"{names[cid]}={_get_checked(self.controls[cid])}")
            elif cid == CID_CHK_SHOW_ARCHIVED:
                self._refresh_records_list()
                self._log_event("toggle", f"show_archived={_get_checked(self.controls[cid])}")
            elif cid in (CID_RAD_LOW, CID_RAD_MED, CID_RAD_HIGH):
                self._log_event("priority", self._get_priority())
            elif cid in (CID_RAD_FAST, CID_RAD_BALANCED, CID_RAD_ACCURATE):
                self._log_event("mode", self._get_mode())
            elif cid == CID_BTN_SEARCH:
                self._refresh_records_list()
                self._log_event("search_records", _get_text(self.controls[CID_FILTER_EDIT]))
            elif cid == CID_BTN_SELECT_FIRST:
                lb = self.controls[CID_LIST_RECORDS]
                if user32.SendMessageW(lb, LB_GETCOUNT, 0, 0) > 0:
                    user32.SendMessageW(lb, LB_SETCURSEL, 0, 0)
                self._log_event("select_first", _listbox_get_selected(lb))
            elif cid == CID_BTN_MARK_COMPLETE:
                sel = _listbox_get_selected(self.controls[CID_LIST_RECORDS]).replace(" [DONE]", "").replace(" [ARCHIVED]", "")
                if sel and sel not in self.completed_records:
                    self.completed_records.append(sel)
                    self._refresh_records_list()
                self._log_event("mark_complete", sel)
            elif cid == CID_BTN_ARCHIVE:
                sel = _listbox_get_selected(self.controls[CID_LIST_RECORDS]).replace(" [DONE]", "").replace(" [ARCHIVED]", "")
                if sel and sel not in self.archived_records:
                    self.archived_records.append(sel)
                    self._refresh_records_list()
                self._log_event("archive_selected", sel)
            elif cid == CID_BTN_ADD_ITEM:
                new_name = f"Item {len(self.all_records) + 1}"
                self.all_records.append(new_name)
                self._refresh_records_list()
                self._log_event("add_item", new_name)
            elif cid == CID_BTN_TEST_CONN:
                self.connection_tested_count += 1
                self._log_event("test_connection", _get_text(self.controls[CID_EDIT_ENDPOINT]))
            elif cid == CID_BTN_RESET_DEFAULTS:
                self._apply_defaults()
                self._switch_tab(2, log_change=False)
                self._log_event("reset_defaults")
            elif cid == CID_BTN_PING_SVC:
                self.service_ping_count += 1
                self._log_event("ping_service", str(self.service_ping_count))
        elif code == CBN_SELCHANGE:
            if cid == CID_CMB_REGION:
                self._log_event("region_change", _combo_get_text(self.controls[cid]))
            elif cid == CID_CMB_LOGLEVEL:
                self._log_event("log_level_change", _combo_get_text(self.controls[cid]))
        elif code == LBN_SELCHANGE:
            if cid == CID_LIST_RECORDS:
                self._log_event("record_select", _listbox_get_selected(self.controls[cid]))
        elif code == EN_CHANGE:
            if cid == CID_FILTER_EDIT:
                self._refresh_records_list()
            elif cid in (CID_USERNAME, CID_EMAIL, CID_NOTES, CID_EDIT_ENDPOINT):
                self.action_count += 1
                self.last_action = f"text_edit:{cid}"
                self._update_status_labels()

    def _wndproc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_CREATE:
            return 0
        if msg == WM_COMMAND:
            cid = wparam & 0xFFFF
            code = (wparam >> 16) & 0xFFFF
            self._handle_command(cid, code)
            return 0
        if msg == WM_NOTIFY:
            if lparam:
                nmh = ctypes.cast(lparam, ctypes.POINTER(NMHDR)).contents
                if nmh.idFrom == CID_TAB and nmh.code == TCN_SELCHANGE:
                    sel = int(user32.SendMessageW(self.tab_hwnd, TCM_GETCURSEL, 0, 0))
                    self._switch_tab(sel, log_change=True)
                    return 0
        if msg == WM_CTLCOLORSTATIC or msg == WM_CTLCOLORBTN:
            hdc = wintypes.HDC(wparam)
            gdi32.SetBkMode(hdc, TRANSPARENT)
            gdi32.SetBkColor(hdc, 0x00F6F4F2)
            gdi32.SetTextColor(hdc, 0x001E1E1E)
            return self.bg_brush
        if msg == WM_APP_RESET:
            self._apply_defaults()
            self._switch_tab(0, log_change=False)
            return 0
        if msg == WM_APP_SET_TAB:
            self._switch_tab(int(wparam), log_change=True)
            return 0
        if msg == WM_APP_READ_STATE:
            self._snapshot_cache = self.read_state_direct()
            self._state_event.set()
            return 0
        if msg == WM_CLOSE:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            if self.hfont:
                gdi32.DeleteObject(self.hfont)
                self.hfont = 0
            if self.bg_brush:
                gdi32.DeleteObject(self.bg_brush)
                self.bg_brush = 0
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _start_http_server(self, port: int) -> http.server.ThreadingHTTPServer:
        app = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/health":
                    self._send_json(200, {"ok": True, "hwnd": int(app.hwnd), "pid": os.getpid()})
                elif parsed.path == "/state":
                    self._send_json(200, app.get_state_threadsafe())
                else:
                    self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                if parsed.path == "/reset":
                    user32.SendMessageW(app.hwnd, WM_APP_RESET, 0, 0)
                    self._send_json(200, {"ok": True, "state": app.get_state_threadsafe()})
                elif parsed.path == "/tab":
                    idx = int(qs.get("index", ["0"])[0])
                    user32.SendMessageW(app.hwnd, WM_APP_SET_TAB, idx, 0)
                    self._send_json(200, {"ok": True, "active_tab": idx})
                elif parsed.path == "/quit":
                    self._send_json(200, {"ok": True, "closing": True})
                    user32.PostMessageW(app.hwnd, WM_CLOSE, 0, 0)
                else:
                    self._send_json(404, {"error": "not_found"})

        server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
        server.daemon_threads = True
        self.http_port = int(server.server_address[1])
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        return server

    def run(self, port: int = 0) -> None:
        _set_dpi_aware()
        icc = INITCOMMONCONTROLSEX(ctypes.sizeof(INITCOMMONCONTROLSEX), ICC_TAB_CLASSES)
        comctl32.InitCommonControlsEx(ctypes.byref(icc))

        hinst = kernel32.GetModuleHandleW(None)
        cls_name = f"ShadowCUABenchFixture_{os.getpid()}"
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = 0x0003  # CS_HREDRAW | CS_VREDRAW
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.hCursor = user32.LoadCursorW(None, ctypes.cast(32512, wintypes.LPCWSTR))
        wc.hbrBackground = gdi32.CreateSolidBrush(0x00F6F4F2)
        wc.lpszClassName = cls_name
        user32.RegisterClassExW(ctypes.byref(wc))

        ex_style = WS_EX_NOACTIVATE if self.no_activate else 0
        self.hwnd = user32.CreateWindowExW(
            ex_style,
            cls_name,
            self.title,
            WS_OVERLAPPEDWINDOW | WS_CLIPCHILDREN,
            self.x, self.y, self.width, self.height,
            None, None, hinst, None,
        )
        if not self.hwnd:
            raise RuntimeError(f"CreateWindowExW failed: {ctypes.get_last_error()}")

        self._build_ui()

        # STRICT ZERO-INTERFERENCE: Show without activating and keep at HWND_BOTTOM
        user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
        user32.SetWindowPos(
            self.hwnd,
            HWND_BOTTOM,
            self.x, self.y, self.width, self.height,
            SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )
        user32.UpdateWindow(self.hwnd)

        server = self._start_http_server(port)
        ready_payload = {
            "ready": True,
            "hwnd": int(self.hwnd),
            "pid": os.getpid(),
            "port": self.http_port,
            "url": f"http://127.0.0.1:{self.http_port}",
            "title": self.title,
            "rect": _get_rect(self.hwnd),
        }
        print(json.dumps(ready_payload), flush=True)
        self.ready_event.set()

        msg = MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Shadow-CUA Win32 benchmark fixture app")
    parser.add_argument("--title", default="Shadow-CUA Win32 Benchmark")
    parser.add_argument("--x", type=int, default=80)
    parser.add_argument("--y", type=int, default=80)
    parser.add_argument("--width", type=int, default=780)
    parser.add_argument("--height", type=int, default=510)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-activate", action="store_true", default=True)
    parser.add_argument("--start-lowered", action="store_true", default=True)
    args = parser.parse_args()

    app = Win32FixtureApp(
        title=args.title,
        x=args.x,
        y=args.y,
        width=args.width,
        height=args.height,
        no_activate=bool(args.no_activate or args.start_lowered),
    )
    app.run(port=args.port)


if __name__ == "__main__":
    main()
