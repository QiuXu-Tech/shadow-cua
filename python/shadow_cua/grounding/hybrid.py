"""Quad-Anchor Grounder: semantic UIA/DOM matching, SoM ID resolution, OCR text matching,
visual template matching, and DPI-aware coordinates/ROI zoom.

Exports ``TripleAnchorGrounder`` (backwards-compatible) and ``QuadAnchorGrounder`` alias.
"""

from __future__ import annotations

import base64
import difflib
import io
import re
from typing import Any, Optional

from PIL import Image

from shadow_cua.grounding.visual import find_template
from shadow_cua.protocol import GroundingCandidate, Observation, UIElement

_SOM_RE = re.compile(r"^\s*(?:#|som:|\[)?\s*(\d+)\s*\]?\s*$", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_WS_RE = re.compile(r"\s+")
_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")

_TYPE_SYNONYMS: dict[str, set[str]] = {
    "button": {"button", "btn", "submit", "link"},
    "edit": {"edit", "input", "textbox", "text", "field", "textarea", "search"},
    "checkbox": {"checkbox", "check", "toggle", "switch"},
    "radiobutton": {"radio", "radiobutton"},
    "combobox": {"combobox", "combo", "dropdown", "select"},
    "listbox": {"listbox", "list"},
    "listitem": {"listitem", "option", "item"},
    "hyperlink": {"hyperlink", "link", "a", "url"},
    "tabitem": {"tab", "tabitem"},
    "menuitem": {"menu", "menuitem"},
}


def _tokens(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(text.lower()))


def _norm(text: Optional[str]) -> str:
    return " ".join((text or "").strip().lower().split())


def _compact(text: str) -> str:
    return _WS_RE.sub("", text)


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text))


def _extract_ocr_rects(
    item: dict[str, Any],
) -> tuple[Optional[tuple[int, int, int, int]], Optional[tuple[int, int, int, int]]]:
    """Return (screen_rect_ltrb, window_rel_rect_xywh) from an OCR word/line dict."""
    raw_rect = item.get("rect")
    raw_rel = item.get("window_rel_rect")
    rect: Optional[tuple[int, int, int, int]] = None
    rel: Optional[tuple[int, int, int, int]] = None

    if isinstance(raw_rect, (list, tuple)) and len(raw_rect) == 4:
        l, t, r, b = (int(round(float(v))) for v in raw_rect)
        rect = (l, t, r, b)
    if isinstance(raw_rel, (list, tuple)) and len(raw_rel) == 4:
        x, y, w, h = (int(round(float(v))) for v in raw_rel)
        rel = (x, y, w, h)

    if rect is None and rel is not None:
        x, y, w, h = rel
        rect = (x, y, x + w, y + h)
    elif rel is None and rect is not None:
        l, t, r, b = rect
        rel = (l, t, max(0, r - l), max(0, b - t))
    return rect, rel


def _expand_type_hint(hint: Optional[str]) -> set[str]:
    if not hint:
        return set()
    h = _norm(hint).replace("controltype", "").replace(" ", "")
    for key, vals in _TYPE_SYNONYMS.items():
        if h == key or h in vals:
            return vals | {key}
    return {h}


def crop_roi(
    image_b64: str,
    bbox: tuple[int, int, int, int],
    *,
    pad: int = 24,
    zoom: float = 2.0,
    image_format: str = "png",
) -> str:
    """Crop a region of interest around bbox and upscale for fine-grained VLM inspection."""
    img = Image.open(io.BytesIO(base64.b64decode(image_b64))).convert("RGB")
    w, h = img.size
    x0, y0, x1, y1 = bbox
    cx0 = max(0, x0 - pad)
    cy0 = max(0, y0 - pad)
    cx1 = min(w, max(cx0 + 1, x1 + pad))
    cy1 = min(h, max(cy0 + 1, y1 + pad))
    cropped = img.crop((cx0, cy0, cx1, cy1))
    if zoom > 1.0:
        nw = max(1, int(round(cropped.width * zoom)))
        nh = max(1, int(round(cropped.height * zoom)))
        cropped = cropped.resize((nw, nh), Image.Resampling.BICUBIC)
    buf = io.BytesIO()
    fmt = "JPEG" if image_format.lower() in ("jpg", "jpeg") else "PNG"
    cropped.save(buf, format=fmt)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def map_image_to_window_xy(
    obs: Observation,
    image_x: float,
    image_y: float,
) -> tuple[int, int]:
    """Convert pixel coordinates in a possibly downscaled observation screenshot to window-relative coords."""
    sx = obs.scale_x if obs.scale_x > 0 else 1.0
    sy = obs.scale_y if obs.scale_y > 0 else 1.0
    return (int(round(image_x / sx)), int(round(image_y / sy)))


class TripleAnchorGrounder:
    """Four-tier hybrid grounder: semantic UIA/DOM, SoM ID, OCR text, visual template, and DPI-aware coordinates."""

    def __init__(self, min_fuzzy_score: float = 0.45) -> None:
        self.min_fuzzy_score = min_fuzzy_score

    def resolve_som(self, obs: Observation, som_id: int) -> Optional[GroundingCandidate]:
        """Anchor 2: Direct Set-of-Mark ID lookup."""
        el = obs.get_element_by_som(som_id)
        if el is None:
            return None
        return GroundingCandidate(
            element=el,
            ref_id=el.ref_id,
            som_id=el.som_id,
            method="som_id",
            score=1.0,
            center=el.center,
            window_rel_center=el.window_rel_center,
            reason=f"Matched SoM [{som_id}] ({el.control_type} {el.name!r})",
        )

    def resolve_coord(
        self,
        obs: Observation,
        x: float,
        y: float,
        *,
        from_image_space: bool = False,
    ) -> GroundingCandidate:
        """Anchor 3: DPI-aware coordinate grounding with optional element hit-test."""
        if from_image_space:
            wx, wy = map_image_to_window_xy(obs, x, y)
        else:
            wx, wy = int(round(x)), int(round(y))

        hit: Optional[UIElement] = None
        best_area = float("inf")
        for el in obs.elements:
            if el.offscreen:
                continue
            ex, ey, ew, eh = el.window_rel_rect
            if ew <= 0 or eh <= 0:
                continue
            if ex <= wx <= ex + ew and ey <= wy <= ey + eh:
                area = ew * eh
                if area < best_area:
                    best_area = area
                    hit = el

        if hit is not None:
            return GroundingCandidate(
                element=hit,
                ref_id=hit.ref_id,
                som_id=hit.som_id,
                method="coord",
                score=0.95,
                center=hit.center,
                window_rel_center=(wx, wy),
                reason=f"Coord ({wx},{wy}) hit element {hit.ref_id}",
            )
        return GroundingCandidate(
            element=None,
            ref_id=None,
            som_id=None,
            method="coord",
            score=0.8,
            center=(wx, wy),
            window_rel_center=(wx, wy),
            reason=f"Raw window coordinate ({wx},{wy})",
        )

    def rank_semantic(
        self,
        obs: Observation,
        query: str,
        *,
        control_type_hint: Optional[str] = None,
        top_k: int = 5,
    ) -> list[GroundingCandidate]:
        """Anchor 1: Fast exact + fuzzy semantic matching across UIA/DOM elements."""
        q = _norm(query)
        if not q:
            return []
        q_tokens = _tokens(q)
        type_hints = _expand_type_hint(control_type_hint)
        scored: list[GroundingCandidate] = []

        for el in obs.elements:
            name_n = _norm(el.name)
            aid_n = _norm(el.automation_id)
            ref_n = _norm(el.ref_id)
            sel_n = _norm(el.selector)
            ct_n = _norm(el.control_type or el.role).replace("controltype", "").replace(" ", "")

            score = 0.0
            method = "semantic_fuzzy"
            reason = ""

            # Exact identifier matches
            if q == ref_n or q == aid_n or (sel_n and q == sel_n):
                score = 1.0
                method = "semantic_exact"
                reason = f"Exact id match ({el.ref_id})"
            elif name_n and q == name_n:
                score = 0.99
                method = "semantic_exact"
                reason = f"Exact name match ({el.name!r})"
            else:
                best_text_score = 0.0
                best_reason = ""
                for label_kind, cand in (
                    ("name", name_n),
                    ("automation_id", aid_n),
                    ("selector", sel_n),
                ):
                    if not cand:
                        continue
                    if cand.startswith(q):
                        s = 0.88 + 0.08 * (len(q) / max(1, len(cand)))
                        r = f"Prefix {label_kind} match ({cand!r})"
                    elif q in cand:
                        s = 0.78 + 0.10 * (len(q) / max(1, len(cand)))
                        r = f"Substring {label_kind} match ({cand!r})"
                    elif len(cand) >= 3 and cand in q:
                        s = 0.70 + 0.10 * (len(cand) / max(1, len(q)))
                        r = f"Contained {label_kind} match ({cand!r})"
                    else:
                        c_tokens = _tokens(cand)
                        jaccard = len(q_tokens & c_tokens) / max(1, len(q_tokens | c_tokens)) if (q_tokens and c_tokens) else 0.0
                        seq = difflib.SequenceMatcher(None, q, cand).ratio()
                        s = max(jaccard * 0.90, seq * 0.82)
                        r = f"Fuzzy {label_kind} match ({s:.2f})"
                    if s > best_text_score:
                        best_text_score = s
                        best_reason = r
                score = best_text_score
                reason = best_reason

            if score < self.min_fuzzy_score:
                continue

            # Boosts / penalties
            if type_hints:
                if ct_n in type_hints or any(h in ct_n for h in type_hints):
                    score = min(1.0, score + 0.08)
                else:
                    score -= 0.10
            if not el.enabled:
                score -= 0.05
            if el.offscreen:
                score -= 0.12

            if score >= self.min_fuzzy_score:
                scored.append(
                    GroundingCandidate(
                        element=el,
                        ref_id=el.ref_id,
                        som_id=el.som_id,
                        method=method,  # type: ignore[arg-type]
                        score=round(max(0.0, min(1.0, score)), 4),
                        center=el.center,
                        window_rel_center=el.window_rel_center,
                        reason=reason,
                    )
                )

        scored.sort(key=lambda c: c.score, reverse=True)
        return scored[:top_k]

    def rank_ocr(
        self,
        ocr_words: list[dict[str, Any]],
        query: str,
        *,
        top_k: int = 5,
    ) -> list[GroundingCandidate]:
        """Anchor 3: Rank OCR word/line dicts with English and CJK text matching."""
        q = _norm(query)
        if not q or not ocr_words or top_k <= 0:
            return []
        q_compact = _compact(q)
        q_is_cjk = _has_cjk(q)
        q_tokens = _tokens(q)

        # Flatten line dicts and their optional nested word dicts while preserving exact coords.
        entries: list[tuple[dict[str, Any], int]] = []
        seq = 0
        for item in ocr_words:
            if not isinstance(item, dict):
                continue
            entries.append((item, seq))
            seq += 1
            nested = item.get("words")
            if isinstance(nested, list):
                for word in nested:
                    if isinstance(word, dict):
                        entries.append((word, seq))
                        seq += 1

        scored: list[tuple[float, int, int, GroundingCandidate]] = []
        for item, idx in entries:
            raw_text = item.get("text")
            if not raw_text:
                continue
            cand = _norm(str(raw_text))
            if not cand:
                continue
            rect, rel = _extract_ocr_rects(item)
            if rect is None or rel is None:
                continue

            c_compact = _compact(cand)
            c_is_cjk = _has_cjk(cand)
            match_compact = q_is_cjk or c_is_cjk
            q_cmp = q_compact if match_compact else q
            c_cmp = c_compact if match_compact else cand

            score = 0.0
            method = "semantic_fuzzy"
            reason = ""

            if q == cand or (match_compact and q_compact == c_compact):
                score = 0.96
                method = "semantic_exact"
                reason = f"OCR exact match ({raw_text!r})"
            elif c_cmp.startswith(q_cmp):
                score = 0.87 + 0.07 * (len(q_cmp) / max(1, len(c_cmp)))
                reason = f"OCR prefix match ({raw_text!r})"
            elif q_cmp in c_cmp:
                score = 0.78 + 0.09 * (len(q_cmp) / max(1, len(c_cmp)))
                reason = f"OCR substring match ({raw_text!r})"
            elif len(c_cmp) >= (2 if match_compact else 3) and c_cmp in q_cmp:
                score = 0.68 + 0.10 * (len(c_cmp) / max(1, len(q_cmp)))
                reason = f"OCR contained match ({raw_text!r})"
            else:
                c_tokens = _tokens(cand)
                jaccard = (
                    len(q_tokens & c_tokens) / max(1, len(q_tokens | c_tokens))
                    if (q_tokens and c_tokens)
                    else 0.0
                )
                seq_ratio = difflib.SequenceMatcher(None, q_cmp, c_cmp).ratio()
                score = max(jaccard * 0.88, seq_ratio * 0.84)
                reason = f"OCR fuzzy match ({raw_text!r}, {score:.2f})"

            if score < self.min_fuzzy_score:
                continue

            l, t, r, b = rect
            wx, wy, ww, wh = rel
            center = ((l + r) // 2, (t + b) // 2)
            w_center = (wx + ww // 2, wy + wh // 2)
            area = max(0, ww) * max(0, wh)
            scored.append(
                (
                    round(max(0.0, min(1.0, score)), 4),
                    area,
                    idx,
                    GroundingCandidate(
                        element=None,
                        ref_id=None,
                        som_id=None,
                        method=method,  # type: ignore[arg-type]
                        score=round(max(0.0, min(1.0, score)), 4),
                        center=center,
                        window_rel_center=w_center,
                        reason=reason,
                    ),
                )
            )

        scored.sort(key=lambda t: (-t[0], t[1], t[2]))
        return [c for _, _, _, c in scored[:top_k]]

    def ground(
        self,
        obs: Observation,
        *,
        target: Optional[str] = None,
        ref_id: Optional[str] = None,
        som_id: Optional[int] = None,
        x: Optional[float] = None,
        y: Optional[float] = None,
        control_type_hint: Optional[str] = None,
        from_image_space: bool = False,
        ocr_words: Optional[list[dict[str, Any]]] = None,
        template_b64: Optional[str] = None,
        template_threshold: float = 0.80,
    ) -> Optional[GroundingCandidate]:
        """Unified grounding entry point:
        ref_id -> som_id -> target (SoM numeric / semantic UIA/DOM) -> OCR words -> visual template -> coord.
        """
        if ref_id:
            el = obs.get_element_by_ref(ref_id)
            if el is not None:
                return GroundingCandidate(
                    element=el,
                    ref_id=el.ref_id,
                    som_id=el.som_id,
                    method="semantic_exact",
                    score=1.0,
                    center=el.center,
                    window_rel_center=el.window_rel_center,
                    reason=f"Direct ref_id lookup ({ref_id})",
                )

        if som_id is not None:
            cand = self.resolve_som(obs, som_id)
            if cand is not None:
                return cand

        if target:
            m = _SOM_RE.match(target)
            if m:
                cand = self.resolve_som(obs, int(m.group(1)))
                if cand is not None:
                    return cand
            matches = self.rank_semantic(obs, target, control_type_hint=control_type_hint, top_k=1)
            if matches and matches[0].score >= 0.75:
                return matches[0]
            if ocr_words:
                ocr_matches = self.rank_ocr(ocr_words, target, top_k=1)
                if ocr_matches:
                    if not matches or ocr_matches[0].score > matches[0].score:
                        return ocr_matches[0]
            if matches:
                return matches[0]

        if template_b64 and obs.image_b64:
            t_matches = find_template(
                obs.image_b64,
                template_b64,
                threshold=template_threshold,
                max_matches=1,
            )
            if t_matches:
                best = t_matches[0]
                wx, wy = map_image_to_window_xy(obs, best["center_x"], best["center_y"])
                return GroundingCandidate(
                    element=None,
                    ref_id=None,
                    som_id=None,
                    method="roi_zoom",
                    score=best["score"],
                    center=(wx, wy),
                    window_rel_center=(wx, wy),
                    reason=(
                        f"Visual template match (score={best['score']:.4f}, "
                        f"scale={best['scale']})"
                    ),
                )

        if x is not None and y is not None:
            return self.resolve_coord(obs, x, y, from_image_space=from_image_space)

        return None

    def roi_zoom(
        self,
        obs: Observation,
        candidate: GroundingCandidate,
        *,
        pad: int = 24,
        zoom: float = 2.0,
    ) -> Optional[str]:
        """Generate an upscaled ROI crop around a grounded candidate if screenshot is present."""
        if not obs.image_b64 or candidate.element is None:
            return None
        wx, wy, ww, wh = candidate.element.window_rel_rect
        sx = obs.scale_x if obs.scale_x > 0 else 1.0
        sy = obs.scale_y if obs.scale_y > 0 else 1.0
        bbox = (
            int(round(wx * sx)),
            int(round(wy * sy)),
            int(round((wx + ww) * sx)),
            int(round((wy + wh) * sy)),
        )
        return crop_roi(obs.image_b64, bbox, pad=pad, zoom=zoom, image_format=obs.image_format)


QuadAnchorGrounder = TripleAnchorGrounder
