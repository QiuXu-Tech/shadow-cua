"""Live zero-interference proof: draw the Claude sunburst logo on an occluded native Win32 GDI Paint canvas.

Every single mark on the canvas is drawn stroke-by-stroke via ShadowCUA's background
`bg_input(action="stroke")` PostMessageW engine — zero cursor movement, zero focus
stealing, zero clipboard mutation.

Run:
    .venv\\Scripts\\python.exe examples\\draw_claude_win32_canvas.py
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from shadow_cua.sdk import ShadowCUA

OUTPUT_PNG = Path(__file__).resolve().parent / "claude_logo_win32_canvas.png"

# Iconic 12-ray asymmetric Claude starburst geometry: (angle_deg, length_ratio, half_width_deg)
CLAUDE_RAYS = [
    (0, 0.96, 2.7),
    (29, 0.78, 2.4),
    (58, 1.02, 2.9),
    (89, 0.80, 2.5),
    (119, 0.98, 2.8),
    (149, 0.76, 2.3),
    (180, 0.96, 2.7),
    (211, 0.81, 2.5),
    (241, 1.01, 2.9),
    (271, 0.79, 2.4),
    (301, 0.97, 2.8),
    (331, 0.81, 2.5),
]

WIN32_PAINT_SOURCE = r'''
import ctypes
from ctypes import wintypes
import os
import sys
import tempfile

# Per-Monitor DPI v2 so window coords match shadow-native.exe 1:1
try:
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    pass

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32

def RGB(r, g, b):
    return (r & 0xFF) | ((g & 0xFF) << 8) | ((b & 0xFF) << 16)

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.RegisterClassW.argtypes = [ctypes.c_void_p]
user32.RegisterClassW.restype = wintypes.ATOM
user32.GetMessageW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.DispatchMessageW.argtypes = [ctypes.c_void_p]
user32.TranslateMessage.argtypes = [ctypes.c_void_p]
user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.c_void_p]
user32.BeginPaint.restype = wintypes.HDC
user32.EndPaint.argtypes = [wintypes.HWND, ctypes.c_void_p]
user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.c_void_p, wintypes.BOOL]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.c_void_p]
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.FillRect.argtypes = [wintypes.HDC, ctypes.c_void_p, wintypes.HBRUSH]
user32.DrawTextW.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.c_void_p, wintypes.UINT]
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.COLORREF]
gdi32.CreatePen.restype = wintypes.HPEN
gdi32.ExtCreatePen.argtypes = [wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
gdi32.ExtCreatePen.restype = wintypes.HPEN
gdi32.MoveToEx.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
gdi32.LineTo.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.Ellipse.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
gdi32.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
gdi32.CreateFontW.restype = wintypes.HFONT
gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
gdi32.RoundRect.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]

class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HICON),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]

class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", wintypes.HDC),
        ("fErase", wintypes.BOOL),
        ("rcPaint", wintypes.RECT),
        ("fRestore", wintypes.BOOL),
        ("fIncUpdate", wintypes.BOOL),
        ("rgbReserved", ctypes.c_byte * 32),
    ]

class LOGBRUSH(ctypes.Structure):
    _fields_ = [
        ("lbStyle", wintypes.UINT),
        ("lbColor", wintypes.COLORREF),
        ("lbHatch", ctypes.c_size_t),
    ]

# Constants
WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_CLIPCHILDREN = 0x02000000
WM_PAINT = 0x000F
WM_DESTROY = 0x0002
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
SW_SHOWNOACTIVATE = 4
HWND_BOTTOM = wintypes.HWND(1)
SWP_NOACTIVATE = 0x0010
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SRCCOPY = 0x00CC0020
PS_GEOMETRIC = 0x00010000
PS_SOLID = 0
PS_ENDCAP_ROUND = 0x00000000
PS_JOIN_ROUND = 0x00000000
BS_SOLID = 0
DT_CENTER = 0x01
DT_VCENTER = 0x04
DT_SINGLELINE = 0x20
DT_LEFT = 0x00
DT_RIGHT = 0x02
TRANSPARENT = 1

BG_CREAM = RGB(250, 249, 245)
BAR_BG = RGB(240, 238, 230)
BORDER = RGB(224, 220, 208)
INK = RGB(20, 20, 19)
MUTED = RGB(120, 116, 106)
TERRA = RGB(217, 119, 87)
AMBER = RGB(229, 160, 75)
SLATE = RGB(90, 107, 124)

WIN_W, WIN_H = 1000, 760
BAR_H = 68

COLORS = [
    ("Black", RGB(38, 38, 36), RGB(255, 255, 255), (235, 16, 315, 52)),
    ("Terracotta", TERRA, RGB(255, 255, 255), (323, 16, 435, 52)),
    ("Amber", AMBER, INK, (443, 16, 523, 52)),
    ("Slate", SLATE, RGB(255, 255, 255), (531, 16, 603, 52)),
]

SIZES = [
    (8, "8px", (620, 16, 668, 52)),
    (18, "18px", (676, 16, 730, 52)),
    (28, "28px", (738, 16, 792, 52)),
]

state = {
    "color": RGB(38, 38, 36),
    "color_name": "#262624",
    "size": 18,
    "drawing": False,
    "last": None,
    "strokes": 0,
    "mem_dc": None,
    "mem_bm": None,
}

def color_hex(col):
    if col == TERRA:
        return "#D97757"
    if col == AMBER:
        return "#E5A04B"
    if col == SLATE:
        return "#5A6B7C"
    return "#262624"

font_brand = gdi32.CreateFontW(-21, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI")
font_btn = gdi32.CreateFontW(-15, 0, 0, 0, 600, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI")
font_status = gdi32.CreateFontW(-14, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI")

def ensure_canvas_dc(hwnd, w, h):
    if state["mem_dc"] is not None:
        return
    hdc = user32.GetDC(hwnd)
    mdc = gdi32.CreateCompatibleDC(hdc)
    mbm = gdi32.CreateCompatibleBitmap(hdc, w, h)
    gdi32.SelectObject(mdc, mbm)
    user32.ReleaseDC(hwnd, hdc)
    bg_br = gdi32.CreateSolidBrush(BG_CREAM)
    r = wintypes.RECT(0, 0, w, h)
    user32.FillRect(mdc, ctypes.byref(r), bg_br)
    gdi32.DeleteObject(bg_br)
    state["mem_dc"] = mdc
    state["mem_bm"] = mbm

def draw_dot(mdc, x, y, size, color):
    r = max(1, size // 2)
    br = gdi32.CreateSolidBrush(color)
    pen = gdi32.CreatePen(PS_SOLID, 1, color)
    old_b = gdi32.SelectObject(mdc, br)
    old_p = gdi32.SelectObject(mdc, pen)
    gdi32.Ellipse(mdc, x - r, y - r, x + r, y + r)
    gdi32.SelectObject(mdc, old_b)
    gdi32.SelectObject(mdc, old_p)
    gdi32.DeleteObject(br)
    gdi32.DeleteObject(pen)

def draw_seg(mdc, x0, y0, x1, y1, size, color):
    lb = LOGBRUSH(BS_SOLID, color, 0)
    pen = gdi32.ExtCreatePen(PS_GEOMETRIC | PS_SOLID | PS_ENDCAP_ROUND | PS_JOIN_ROUND, size, ctypes.byref(lb), 0, None)
    old_p = gdi32.SelectObject(mdc, pen)
    gdi32.MoveToEx(mdc, x0, y0, None)
    gdi32.LineTo(mdc, x1, y1)
    gdi32.SelectObject(mdc, old_p)
    gdi32.DeleteObject(pen)

def draw_toolbar(hdc, w):
    bar_br = gdi32.CreateSolidBrush(BAR_BG)
    r_bar = wintypes.RECT(0, 0, w, BAR_H)
    user32.FillRect(hdc, ctypes.byref(r_bar), bar_br)
    gdi32.DeleteObject(bar_br)

    # Bottom hairline border
    sep_br = gdi32.CreateSolidBrush(BORDER)
    r_sep = wintypes.RECT(0, BAR_H - 1, w, BAR_H)
    user32.FillRect(hdc, ctypes.byref(r_sep), sep_br)
    gdi32.DeleteObject(sep_br)

    gdi32.SetBkMode(hdc, TRANSPARENT)
    old_f = gdi32.SelectObject(hdc, font_brand)
    gdi32.SetTextColor(hdc, INK)
    r_title = wintypes.RECT(18, 0, 224, BAR_H)
    user32.DrawTextW(hdc, "ShadowCUA Paint", -1, ctypes.byref(r_title), DT_LEFT | DT_VCENTER | DT_SINGLELINE)

    gdi32.SelectObject(hdc, font_btn)
    for label, col, fg, (l, t, r, b) in COLORS:
        selected = state["color"] == col
        p_col = INK if selected else col
        pen = gdi32.CreatePen(PS_SOLID, 3 if selected else 1, p_col)
        br = gdi32.CreateSolidBrush(col)
        op = gdi32.SelectObject(hdc, pen)
        ob = gdi32.SelectObject(hdc, br)
        gdi32.RoundRect(hdc, l, t, r, b, 10, 10)
        gdi32.SelectObject(hdc, op)
        gdi32.SelectObject(hdc, ob)
        gdi32.DeleteObject(pen)
        gdi32.DeleteObject(br)
        gdi32.SetTextColor(hdc, fg)
        rt = wintypes.RECT(l, t, r, b)
        user32.DrawTextW(hdc, label, -1, ctypes.byref(rt), DT_CENTER | DT_VCENTER | DT_SINGLELINE)

    for sz, label, (l, t, r, b) in SIZES:
        selected = state["size"] == sz
        bg = INK if selected else BG_CREAM
        fg = BG_CREAM if selected else INK
        pen = gdi32.CreatePen(PS_SOLID, 1, INK if selected else BORDER)
        br = gdi32.CreateSolidBrush(bg)
        op = gdi32.SelectObject(hdc, pen)
        ob = gdi32.SelectObject(hdc, br)
        gdi32.RoundRect(hdc, l, t, r, b, 10, 10)
        gdi32.SelectObject(hdc, op)
        gdi32.SelectObject(hdc, ob)
        gdi32.DeleteObject(pen)
        gdi32.DeleteObject(br)
        gdi32.SetTextColor(hdc, fg)
        rt = wintypes.RECT(l, t, r, b)
        user32.DrawTextW(hdc, label, -1, ctypes.byref(rt), DT_CENTER | DT_VCENTER | DT_SINGLELINE)

    gdi32.SelectObject(hdc, font_status)
    gdi32.SetTextColor(hdc, MUTED)
    status = f"{color_hex(state['color'])} | {state['size']}px | {state['strokes']}"
    rs = wintypes.RECT(798, 0, w - 18, BAR_H)
    user32.DrawTextW(hdc, status, -1, ctypes.byref(rs), DT_RIGHT | DT_VCENTER | DT_SINGLELINE)
    gdi32.SelectObject(hdc, old_f)

def wnd_proc(hwnd, msg, wparam, lparam):
    try:
        return _wnd_proc_inner(hwnd, msg, wparam, lparam)
    except Exception:
        import traceback
        with open(os.path.join(tempfile.gettempdir(), "shadow_cua_win32_paint_err.log"), "a", encoding="utf-8") as f:
            traceback.print_exc(file=f)
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

def _wnd_proc_inner(hwnd, msg, wparam, lparam):
    if msg == WM_PAINT:
        ps = PAINTSTRUCT()
        hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
        rc = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(rc))
        cw, ch = max(1, rc.right), max(1, rc.bottom)
        ensure_canvas_dc(hwnd, cw, ch)
        # Render toolbar & footer onto an offscreen back buffer so WGC never sees a half-drawn frame
        hdc_tmp = gdi32.CreateCompatibleDC(hdc)
        bm_tmp = gdi32.CreateCompatibleBitmap(hdc, cw, ch)
        old_bm = gdi32.SelectObject(hdc_tmp, bm_tmp)
        gdi32.BitBlt(hdc_tmp, 0, BAR_H, cw, ch - BAR_H, state["mem_dc"], 0, BAR_H, SRCCOPY)
        draw_toolbar(hdc_tmp, cw)
        gdi32.SetBkMode(hdc_tmp, TRANSPARENT)
        old_f = gdi32.SelectObject(hdc_tmp, font_status)
        gdi32.SetTextColor(hdc_tmp, MUTED)
        rf = wintypes.RECT(0, ch - 34, cw, ch - 8)
        user32.DrawTextW(
            hdc_tmp,
            "Drawn in background via ShadowCUA PostMessageW · 0 focus / cursor / clipboard steals",
            -1,
            ctypes.byref(rf),
            DT_CENTER | DT_VCENTER | DT_SINGLELINE,
        )
        gdi32.SelectObject(hdc_tmp, old_f)
        gdi32.BitBlt(hdc, 0, 0, cw, ch, hdc_tmp, 0, 0, SRCCOPY)
        gdi32.SelectObject(hdc_tmp, old_bm)
        gdi32.DeleteObject(bm_tmp)
        gdi32.DeleteObject(hdc_tmp)
        user32.EndPaint(hwnd, ctypes.byref(ps))
        return 0

    if msg == WM_LBUTTONDOWN:
        x = ctypes.c_short(lparam & 0xFFFF).value
        y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
        if y < BAR_H:
            for label, col, _fg, (l, t, r, b) in COLORS:
                if l <= x <= r and t <= y <= b:
                    state["color"] = col
                    user32.InvalidateRect(hwnd, None, False)
                    return 0
            for sz, _label, (l, t, r, b) in SIZES:
                if l <= x <= r and t <= y <= b:
                    state["size"] = sz
                    user32.InvalidateRect(hwnd, None, False)
                    return 0
            return 0
        rc = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(rc))
        ensure_canvas_dc(hwnd, max(1, rc.right), max(1, rc.bottom))
        state["drawing"] = True
        state["last"] = (x, y)
        draw_dot(state["mem_dc"], x, y, state["size"], state["color"])
        user32.InvalidateRect(hwnd, None, False)
        return 0

    if msg == WM_MOUSEMOVE:
        if state["drawing"] and state["last"] is not None:
            x = ctypes.c_short(lparam & 0xFFFF).value
            y = max(BAR_H, ctypes.c_short((lparam >> 16) & 0xFFFF).value)
            x0, y0 = state["last"]
            draw_seg(state["mem_dc"], x0, y0, x, y, state["size"], state["color"])
            state["last"] = (x, y)
        return 0

    if msg == WM_LBUTTONUP:
        if state["drawing"]:
            x = ctypes.c_short(lparam & 0xFFFF).value
            y = max(BAR_H, ctypes.c_short((lparam >> 16) & 0xFFFF).value)
            if state["last"] is not None:
                x0, y0 = state["last"]
                draw_seg(state["mem_dc"], x0, y0, x, y, state["size"], state["color"])
            state["drawing"] = False
            state["last"] = None
            state["strokes"] += 1
            with open(os.path.join(tempfile.gettempdir(), "shadow_cua_win32_paint_state.txt"), "w", encoding="utf-8") as sf:
                sf.write(f"strokes={state['strokes']} color={color_hex(state['color'])}")
            user32.InvalidateRect(hwnd, None, False)
        return 0

    if msg == WM_DESTROY:
        user32.PostQuitMessage(0)
        return 0

    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

proc_cb = WNDPROC(wnd_proc)
hinst = kernel32.GetModuleHandleW(None)
cls_name = "ShadowCUAWin32Paint"
wc = WNDCLASSW()
wc.lpfnWndProc = proc_cb
wc.hInstance = hinst
wc.lpszClassName = cls_name
wc.hbrBackground = gdi32.CreateSolidBrush(BG_CREAM)
user32.RegisterClassW(ctypes.byref(wc))

hwnd = user32.CreateWindowExW(
    0,
    cls_name,
    "ShadowCUA Win32 Paint Canvas",
    WS_OVERLAPPEDWINDOW | WS_CLIPCHILDREN,
    120, 80, WIN_W, WIN_H,
    None, None, hinst, None,
)
user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
user32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE)

class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]

msg = MSG()
while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
    user32.TranslateMessage(ctypes.byref(msg))
    user32.DispatchMessageW(ctypes.byref(msg))
'''


def build_claude_strokes(cx: float, cy: float, radius: float) -> list[list[tuple[int, int]]]:
    """Generate tapered organic multi-pass strokes for the iconic Claude sunburst logo."""
    strokes: list[list[tuple[int, int]]] = []

    # 1. Solid organic center hub (filled completely, zero pinhole)
    hub_r = radius * 0.22
    strokes.append([(round(cx - 2), round(cy)), (round(cx + 2), round(cy))])
    strokes.append([(round(cx), round(cy - 2)), (round(cx), round(cy + 2))])
    for frac in (0.20, 0.42, 0.65, 0.85, 1.0):
        rr = hub_r * frac
        pts: list[tuple[int, int]] = []
        n = 20
        for i in range(n + 1):
            a = 2.0 * math.pi * (i / n)
            pts.append((round(cx + math.cos(a) * rr), round(cy + math.sin(a) * rr)))
        strokes.append(pts)

    # 2. 12 asymmetric organic tapered rays (fan of 5 smooth strokes per ray)
    for angle_deg, len_ratio, half_w_deg in CLAUDE_RAYS:
        rad = math.radians(angle_deg)
        ray_len = radius * len_ratio
        bend_dir = 1.0 if (angle_deg % 58 < 29) else -1.0
        for pass_idx in (-1.0, -0.5, 0.0, 0.5, 1.0):
            base_ang = rad + math.radians(pass_idx * half_w_deg * 2.2)
            tip_ang = rad + math.radians(pass_idx * half_w_deg * 0.55)
            r_start = radius * (0.04 if abs(pass_idx) < 0.8 else 0.12)
            r_end = ray_len * (1.0 - 0.04 * abs(pass_idx))
            pts = []
            segs = 10
            for s in range(segs + 1):
                t = s / segs
                rr = r_start + (r_end - r_start) * t
                ang = base_ang + (tip_ang - base_ang) * t + bend_dir * 0.012 * math.sin(math.pi * t)
                pts.append((round(cx + math.cos(ang) * rr), round(cy + math.sin(ang) * rr)))
            strokes.append(pts)

    return strokes


def pct(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * q))))
    return s[idx]


async def main() -> None:
    app_script = Path(tempfile.gettempdir()) / "shadow_cua_win32_gdi_paint.py"
    app_script.write_text(WIN32_PAINT_SOURCE, encoding="utf-8")

    async with ShadowCUA(auto_start_native=True) as cua:
        spawn = await cua.native.spawn_background(
            exe=sys.executable,
            args=[str(app_script)],
            timeout_ms=8000,
            x=120,
            y=80,
            width=1000,
            height=760,
            send_to_back=True,
        )
        pid = int(spawn["pid"])
        hwnd = int(spawn["hwnd"])
        print(f"Spawned background Win32 GDI Paint: pid={pid} hwnd={hwnd} rect={spawn['rect']}")

        try:
            await asyncio.sleep(0.45)
            cap0 = await cua.native.capture_window(hwnd, format="png", max_width=1280, prefer_wgc=True)
            print(f"Cold capture: backend={cap0['backend']} {cap0['orig_width']}x{cap0['orig_height']} {cap0['capture_ms']:.2f}ms")

            # Click "Terracotta" button (client rect 323..435, 16..52) using background PostMessageW
            r_col = await cua.native.bg_input(hwnd, action="click", x=379, y=34, coord_space="client")
            print(f"Selected Terracotta (#D97757) via bg_input click: {r_col}")
            await asyncio.sleep(0.08)

            # Draw Claude sunburst logo centered in the canvas client area (0..984, 68..680)
            cx = 492.0
            cy = 382.0
            radius = 242.0
            strokes = build_claude_strokes(cx, cy, radius)

            t_draw0 = time.perf_counter()
            stroke_latencies: list[float] = []
            total_msgs = 0
            for pts in strokes:
                ts = time.perf_counter()
                res = await cua.native.bg_input(
                    hwnd=hwnd,
                    action="stroke",
                    points=pts,
                    step_delay_ms=0,
                    coord_space="client",
                )
                stroke_latencies.append((time.perf_counter() - ts) * 1000.0)
                total_msgs += int(res.get("messages_sent", 0))
                # Brief yield so the background Win32 app's message queue drains every stroke cleanly
                await asyncio.sleep(0.008)
            draw_total_ms = (time.perf_counter() - t_draw0) * 1000.0

            await asyncio.sleep(0.4)
            state_file = Path(tempfile.gettempdir()) / "shadow_cua_win32_paint_state.txt"
            app_state = state_file.read_text(encoding="utf-8").strip() if state_file.exists() else "missing"
            # v2: capture_window(prefer_wgc=True) automatically probes PrintWindow when an action
            # mutated an occluded Win32 GDI window, guaranteeing 0 stale frames.
            cap1 = await cua.native.capture_window(hwnd, format="png", max_width=1280, prefer_wgc=True)
            OUTPUT_PNG.write_bytes(base64.b64decode(cap1["image_b64"]))

            summary = cua.native.interference_summary()
            cursor_moved = any(a.cursor_moved for a in cua.native.audit_history)
            report = {
                "backend": "win32_gdi_bg_input_postmessage",
                "output_png": str(OUTPUT_PNG),
                "app_state": app_state,
                "capture_backend": cap1["backend"],
                "capture_hot_ms": round(cap1["capture_ms"], 2),
                "strokes": len(strokes),
                "messages_sent": total_msgs,
                "stroke_p50_ms": round(pct(stroke_latencies, 0.50), 2),
                "stroke_p95_ms": round(pct(stroke_latencies, 0.95), 2),
                "stroke_mean_ms": round(statistics.mean(stroke_latencies), 2),
                "draw_total_ms": round(draw_total_ms, 2),
                "interference": {**summary, "cursor_moved": cursor_moved},
            }
            print("REPORT:", json.dumps(report, indent=2))
        finally:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            except Exception:
                pass
            try:
                app_script.unlink(missing_ok=True)
            except Exception:
                pass


if __name__ == "__main__":
    asyncio.run(main())
