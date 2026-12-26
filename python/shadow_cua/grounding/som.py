"""Ultra-fast Set-of-Mark (SoM) overlay renderer and compact LLM manifest builder."""

from __future__ import annotations

import base64
import io
import time
from dataclasses import dataclass, field
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

from shadow_cua.protocol import UIElement

_INTERACTIVE_TYPES = {
    "button",
    "edit",
    "textbox",
    "input",
    "textarea",
    "checkbox",
    "radiobutton",
    "radio",
    "combobox",
    "select",
    "listbox",
    "listitem",
    "menuitem",
    "menu",
    "tabitem",
    "tab",
    "hyperlink",
    "link",
    "a",
    "slider",
    "spinner",
    "treeitem",
    "switch",
    "toggle",
    "option",
    "datagrid",
    "dataitem",
    "scrollbar",
}

_PALETTE: dict[str, tuple[int, int, int]] = {
    "button": (56, 189, 248),      # cyan
    "edit": (74, 222, 128),        # green
    "textbox": (74, 222, 128),
    "input": (74, 222, 128),
    "textarea": (74, 222, 128),
    "checkbox": (251, 191, 36),    # amber
    "radiobutton": (251, 191, 36),
    "combobox": (167, 139, 250),   # violet
    "select": (167, 139, 250),
    "hyperlink": (244, 114, 182),  # pink
    "link": (244, 114, 182),
    "tabitem": (129, 140, 248),    # indigo
}
_DEFAULT_COLOR = (248, 113, 113)  # coral

_FONT_CACHE: Optional[ImageFont.ImageFont] = None


def _get_font() -> ImageFont.ImageFont:
    global _FONT_CACHE
    if _FONT_CACHE is not None:
        return _FONT_CACHE
    for candidate in ("arial.ttf", "segoeui.ttf", "DejaVuSans.ttf"):
        try:
            _FONT_CACHE = ImageFont.truetype(candidate, 12)
            return _FONT_CACHE
        except Exception:
            continue
    _FONT_CACHE = ImageFont.load_default()
    return _FONT_CACHE


def _norm_type(el: UIElement) -> str:
    raw = (el.control_type or el.role or "").strip().lower()
    if raw.startswith("uia_"):
        raw = raw[4:]
    return raw.replace(" ", "")


def is_interactive_element(el: UIElement) -> bool:
    """Return True if element should receive a Set-of-Mark badge."""
    if el.offscreen:
        return False
    x, y, w, h = el.window_rel_rect
    if w <= 2 or h <= 2:
        l, t, r, b = el.rect
        if r - l <= 2 or b - t <= 2:
            return False
    t = _norm_type(el)
    if t in _INTERACTIVE_TYPES:
        return True
    if any(p in ("invoke", "toggle", "value", "selection", "selectionitem", "expandcollapse", "rangevalue") for p in [p.lower() for p in el.patterns]):
        return True
    return False


def _intersects(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return not (a[2] <= b[0] or a[0] >= b[2] or a[3] <= b[1] or a[1] >= b[3])


def _place_badge(
    box: tuple[int, int, int, int],
    badge_w: int,
    badge_h: int,
    img_w: int,
    img_h: int,
    occupied: list[tuple[int, int, int, int]],
) -> tuple[int, int, int, int]:
    """Place a small numbered badge near box while minimizing overlap."""
    x0, y0, x1, y1 = box
    candidates = [
        (x0, max(0, y0 - badge_h)),
        (x0, y0),
        (max(0, x1 - badge_w), max(0, y0 - badge_h)),
        (max(0, x1 - badge_w), y0),
        (x0, min(max(0, img_h - badge_h), y1)),
        (min(max(0, img_w - badge_w), x1), y0),
    ]
    for cx, cy in candidates:
        cx = max(0, min(img_w - badge_w, cx))
        cy = max(0, min(img_h - badge_h, cy))
        rect = (cx, cy, cx + badge_w, cy + badge_h)
        if not any(_intersects(rect, prev) for prev in occupied):
            return rect
    # Fallback: top-left clamped inside image
    cx = max(0, min(img_w - badge_w, x0))
    cy = max(0, min(img_h - badge_h, y0))
    return (cx, cy, cx + badge_w, cy + badge_h)


@dataclass
class SomResult:
    """Output of Set-of-Mark annotation."""

    image_b64: Optional[str]
    elements: list[UIElement] = field(default_factory=list)
    manifest: str = ""
    som_ms: float = 0.0
    width: int = 0
    height: int = 0


def build_compact_manifest(elements: list[UIElement], max_items: int = 120) -> str:
    """Build a token-compact LLM element manifest (60-80% smaller than raw JSON)."""
    lines: list[str] = []
    for el in elements[:max_items]:
        sid = el.som_id
        if sid is None:
            continue
        kind = (el.control_type or el.role or "el").replace("ControlType", "")
        parts = [f"[{sid}] {kind}"]
        label = (el.name or "").strip().replace("\n", " ")
        if label:
            if len(label) > 48:
                label = label[:45] + "..."
            parts.append(f'"{label}"')
        if el.automation_id:
            parts.append(f"#{el.automation_id}")
        if el.value is not None and el.value != "":
            val = el.value.replace("\n", " ")
            if len(val) > 28:
                val = val[:25] + "..."
            parts.append(f'val="{val}"')
        if el.toggle_state:
            parts.append(f"chk={el.toggle_state}")
        if not el.enabled:
            parts.append("disabled")
        lines.append(" ".join(parts))
    return "\n".join(lines)


def render_som(
    elements: list[UIElement],
    image_b64: Optional[str] = None,
    *,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    max_marks: int = 120,
    interactive_only: bool = True,
    image_format: str = "png",
) -> SomResult:
    """Annotate elements with sequential SoM IDs, draw crisp overlay if image supplied, and build manifest."""
    t0 = time.perf_counter()
    sx = scale_x if scale_x > 0 else 1.0
    sy = scale_y if scale_y > 0 else 1.0

    annotated: list[UIElement] = []
    next_id = 1
    for el in elements:
        if next_id > max_marks:
            annotated.append(el)
            continue
        if interactive_only and not is_interactive_element(el):
            annotated.append(el)
            continue
        cloned = el.model_copy(update={"som_id": next_id})
        annotated.append(cloned)
        next_id += 1

    manifest = build_compact_manifest(annotated, max_items=max_marks)
    out_b64: Optional[str] = None
    width = 0
    height = 0

    if image_b64:
        raw = base64.b64decode(image_b64)
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        width, height = img.size
        draw = ImageDraw.Draw(img)
        font = _get_font()
        occupied: list[tuple[int, int, int, int]] = []

        for el in annotated:
            if el.som_id is None:
                continue
            wx, wy, ww, wh = el.window_rel_rect
            if ww <= 0 or wh <= 0:
                continue
            x0 = max(0, min(width - 1, int(round(wx * sx))))
            y0 = max(0, min(height - 1, int(round(wy * sy))))
            x1 = max(x0 + 1, min(width - 1, int(round((wx + ww) * sx))))
            y1 = max(y0 + 1, min(height - 1, int(round((wy + wh) * sy))))

            color = _PALETTE.get(_norm_type(el), _DEFAULT_COLOR)
            draw.rectangle((x0, y0, x1, y1), outline=color, width=2)

            label = str(el.som_id)
            bbox_text = draw.textbbox((0, 0), label, font=font)
            tw = max(8, bbox_text[2] - bbox_text[0])
            th = max(10, bbox_text[3] - bbox_text[1])
            badge_w = tw + 6
            badge_h = th + 4
            bx0, by0, bx1, by1 = _place_badge((x0, y0, x1, y1), badge_w, badge_h, width, height, occupied)
            occupied.append((bx0, by0, bx1, by1))

            draw.rectangle((bx0, by0, bx1, by1), fill=color)
            draw.text((bx0 + 3, by0 + 1), label, fill=(10, 14, 20), font=font)

        buf = io.BytesIO()
        fmt = "JPEG" if image_format.lower() in ("jpg", "jpeg") else "PNG"
        save_kwargs = {"quality": 82} if fmt == "JPEG" else {"compress_level": 1}
        img.save(buf, format=fmt, **save_kwargs)
        out_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    som_ms = (time.perf_counter() - t0) * 1000.0
    return SomResult(
        image_b64=out_b64,
        elements=annotated,
        manifest=manifest,
        som_ms=som_ms,
        width=width,
        height=height,
    )
