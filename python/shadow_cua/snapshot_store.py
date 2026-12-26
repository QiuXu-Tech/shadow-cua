"""Per-session snapshot, diff, revision-lock, and zoom-coordinate store.

Provides:
- Monotonic `snapshot_id` (`s00000001` for Win32, `p00000001` for CDP) and `element_token`.
- Monotonic `ui_tree_revision` per target (only increments when normalized element rows change).
- Compact Markdown rendering cutting LLM token usage dramatically vs raw JSON.
- Structural diffing (`since="latest"` or explicit `<snapshot_id>`) emitting `+`, `~`, `-` rows
  or `no change since <id>` with explicit `since_status`.
- `ZoomContext` mapping zoomed image pixel clicks (`from_zoom=True`) back to window coordinates.
- Stale-token 1-shot recovery matching unique `(role/control_type, name)`.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Optional

from shadow_cua.protocol import UIElement


def _norm_role(el: UIElement) -> str:
    return (el.role or el.control_type or "element").strip()


def _element_signature(el: UIElement) -> tuple[Any, ...]:
    return (
        _norm_role(el).lower(),
        (el.name or "").strip(),
        (el.automation_id or "").strip(),
        (el.value if el.value is not None else ""),
        (el.toggle_state if el.toggle_state is not None else ""),
        bool(el.enabled),
        bool(el.offscreen),
        tuple(sorted(p.lower() for p in (el.patterns or []))),
    )


def _format_row(idx: int, el: UIElement, *, prefix: str = "", include_rect: bool = True) -> str:
    role = _norm_role(el)
    name = (el.name or "").replace("\n", " ").strip()
    if len(name) > 80:
        name = name[:77] + "..."
    parts = [f"{prefix}[{idx}] {role}"]
    if name:
        parts.append(f'"{name}"')
    if el.extra.get("is_password"):
        parts.append("password")
    elif el.value is not None and str(el.value) != "":
        val = str(el.value).replace("\n", " ")
        if len(val) > 60:
            val = val[:57] + "..."
        parts.append(f'val="{val}"')
    if el.toggle_state:
        parts.append(f"state={el.toggle_state}")
    if not el.enabled:
        parts.append("disabled")
    if el.patterns:
        parts.append(f"({','.join(el.patterns[:4])})")
    if include_rect:
        x, y, w, h = el.window_rel_rect
        if w > 0 or h > 0:
            parts.append(f"@({x},{y},{w}x{h})")
        elif el.rect != (0, 0, 0, 0):
            l, t, r, b = el.rect
            parts.append(f"@({l},{t},{max(0, r - l)}x{max(0, b - t)})")
    indent = "  " * min(max(0, int(el.depth or 0)), 4)
    if prefix:
        return " ".join(parts)
    return f"{indent}{' '.join(parts)}"


def format_elements_markdown(
    elements: list[UIElement],
    *,
    snapshot_id: str,
    ui_tree_revision: int,
    title: str = "",
    observations: Optional[list[UIElement]] = None,
    truncated: bool = False,
    truncation_reason: Optional[str] = None,
    total_count: Optional[int] = None,
    query: Optional[str] = None,
) -> str:
    header_parts = [f"snapshot_id={snapshot_id}", f"ui_tree_revision={ui_tree_revision}"]
    if title:
        header_parts.append(f'title="{title[:60]}"')
    total = total_count if total_count is not None else len(elements)
    if query:
        header_parts.append(f"query={query!r} matched={len(elements)}/{total}")
    else:
        header_parts.append(f"elements={len(elements)}")
    lines = [" | ".join(header_parts)]
    if truncated:
        lines.append(
            f"Tree truncated ({truncation_reason or 'budget'}) at {total} elements; raise max_elements or pass query."
        )
    if query and not elements:
        lines.append(f"0 of {total} elements match {query!r}")
    for el in elements:
        idx = int(el.extra.get("index") or el.som_id or 0)
        lines.append(_format_row(idx, el))
    if observations:
        obs_texts: list[str] = []
        for o in observations[:20]:
            txt = (o.name or o.value or "").replace("\n", " ").strip()
            if txt:
                obs_texts.append(txt[:60])
        if obs_texts:
            lines.append("text: " + " | ".join(obs_texts))
    return "\n".join(lines)


@dataclass
class SnapshotEntry:
    snapshot_id: str
    target_key: str
    session: str
    created_ms: float
    revision: int
    elements: list[UIElement]
    observations: list[UIElement]
    index_map: dict[int, UIElement]
    sig_list: list[tuple[Any, ...]]
    scope_key: tuple[Optional[str], Optional[int], Optional[int]]
    elements_complete: bool = True
    truncated: bool = False
    truncation_reason: Optional[str] = None
    total_element_count: int = 0
    capture_id: Optional[str] = None
    scale_x: float = 1.0
    scale_y: float = 1.0


@dataclass
class ZoomContext:
    target_key: str
    crop_rect_orig: tuple[int, int, int, int]
    width: int
    height: int
    orig_width: int
    orig_height: int
    created_ms: float = field(default_factory=lambda: time.time() * 1000.0)


@dataclass
class RegisteredCapture:
    capture_id: str
    target_key: str
    scale_x: float
    scale_y: float
    orig_width: int
    orig_height: int
    consumed: bool = False


class SnapshotStore:
    """Thread/async-loop-local snapshot, diff, revision lock, and zoom context registry."""

    def __init__(self, *, max_history_per_target: int = 16) -> None:
        self._max_history = max_history_per_target
        self._win_counter = 0
        self._cdp_counter = 0
        self._cap_counter = 0
        self._snapshots: dict[str, SnapshotEntry] = {}
        self._target_history: dict[tuple[str, str], list[str]] = {}
        self._target_revision: dict[tuple[str, str], int] = {}
        self._target_last_sig: dict[tuple[str, str], tuple[tuple[Any, ...], ...]] = {}
        self._zoom_ctx: dict[tuple[str, str], ZoomContext] = {}
        self._captures: dict[str, RegisteredCapture] = {}

    def _next_snapshot_id(self, prefix: str = "s") -> str:
        if prefix == "p":
            self._cdp_counter += 1
            return f"p{self._cdp_counter:08x}"
        self._win_counter += 1
        return f"s{self._win_counter:08x}"

    def register_capture(
        self,
        target_key: str,
        *,
        scale_x: float = 1.0,
        scale_y: float = 1.0,
        orig_width: int = 0,
        orig_height: int = 0,
    ) -> str:
        self._cap_counter += 1
        cid = f"c{self._cap_counter:08x}"
        self._captures[cid] = RegisteredCapture(
            capture_id=cid,
            target_key=target_key,
            scale_x=scale_x or 1.0,
            scale_y=scale_y or 1.0,
            orig_width=orig_width,
            orig_height=orig_height,
        )
        # Keep bounded
        if len(self._captures) > 256:
            oldest = next(iter(self._captures))
            self._captures.pop(oldest, None)
        return cid

    def consume_capture(self, capture_id: str, target_key: str) -> tuple[bool, Optional[str], Optional[RegisteredCapture]]:
        cap = self._captures.get(capture_id)
        if cap is None:
            return False, "CAPTURE_ID_MISSING", None
        if cap.target_key != target_key:
            return False, "CAPTURE_ID_TARGET_MISMATCH", None
        if cap.consumed:
            return False, "CAPTURE_ID_CONSUMED", None
        cap.consumed = True
        return True, None, cap

    def record(
        self,
        target_key: str,
        elements: list[UIElement],
        *,
        session: str = "default",
        prefix: str = "s",
        title: str = "",
        observations: Optional[list[UIElement]] = None,
        query: Optional[str] = None,
        max_elements: Optional[int] = None,
        max_depth: Optional[int] = None,
        since: Optional[str] = None,
        elements_complete: bool = True,
        truncated: bool = False,
        truncation_reason: Optional[str] = None,
        total_element_count: Optional[int] = None,
        capture_id: Optional[str] = None,
        scale_x: float = 1.0,
        scale_y: float = 1.0,
    ) -> dict[str, Any]:
        """Store a new snapshot, update `ui_tree_revision`, and build Markdown (full or diff)."""
        key = (session, target_key)
        scope_key = (query.strip().lower() if query else None, max_elements, max_depth)
        obs_list = list(observations or [])

        # Assign 1-based index if missing & stamp snapshot metadata
        indexed_elements: list[UIElement] = []
        index_map: dict[int, UIElement] = {}
        for i, el in enumerate(elements, start=1):
            idx = int(el.extra.get("index") or 0) or i
            snap_id_placeholder = ""
            extra = dict(el.extra or {})
            extra["index"] = idx
            el_copy = el.model_copy(update={"extra": extra})
            indexed_elements.append(el_copy)
            index_map[idx] = el_copy

        obs_sig = tuple(
            (_norm_role(o), (o.name or "").strip(), (o.value or "").strip())
            for o in obs_list
            if (o.name or "").strip() or (o.value or "").strip()
        )
        sig_tuple = (tuple(_element_signature(e) for e in indexed_elements), obs_sig)
        prev_sig = self._target_last_sig.get(key)
        if prev_sig is None:
            rev = 1
        elif sig_tuple != prev_sig:
            rev = self._target_revision.get(key, 1) + 1
        else:
            rev = self._target_revision.get(key, 1)
        self._target_revision[key] = rev
        self._target_last_sig[key] = sig_tuple

        snapshot_id = self._next_snapshot_id(prefix=prefix)
        # Stamp element_token onto each element's extra dict
        final_elements: list[UIElement] = []
        index_map = {}
        for el in indexed_elements:
            idx = int(el.extra["index"])
            token = f"{snapshot_id}:{idx}"
            extra = dict(el.extra)
            extra["element_token"] = token
            el_stamped = el.model_copy(update={"extra": extra})
            final_elements.append(el_stamped)
            index_map[idx] = el_stamped

        history = self._target_history.setdefault(key, [])
        invalidated = list(history)
        entry = SnapshotEntry(
            snapshot_id=snapshot_id,
            target_key=target_key,
            session=session,
            created_ms=time.time() * 1000.0,
            revision=rev,
            elements=final_elements,
            observations=obs_list,
            index_map=index_map,
            sig_list=list(sig_tuple),
            scope_key=scope_key,
            elements_complete=elements_complete,
            truncated=truncated,
            truncation_reason=truncation_reason,
            total_element_count=total_element_count if total_element_count is not None else len(final_elements),
            capture_id=capture_id,
            scale_x=scale_x,
            scale_y=scale_y,
        )
        self._snapshots[snapshot_id] = entry
        history.append(snapshot_id)
        while len(history) > self._max_history:
            old_id = history.pop(0)
            self._snapshots.pop(old_id, None)

        # Compute diff if `since` requested
        since_status: Optional[str] = None
        is_diff = False
        tree_markdown: str
        diff_summary: Optional[dict[str, Any]] = None

        if since:
            base_entry: Optional[SnapshotEntry] = None
            if since == "latest":
                # Pick most recent prior snapshot with matching scope
                for cand_id in reversed(history[:-1]):
                    cand = self._snapshots.get(cand_id)
                    if cand is not None and cand.scope_key == scope_key:
                        base_entry = cand
                        break
                if base_entry is None:
                    since_status = "no_prior_matching_scope"
            else:
                cand = self._snapshots.get(since)
                if cand is None:
                    since_status = "unknown_or_expired"
                elif cand.target_key != target_key or cand.session != session:
                    since_status = "different_target"
                elif cand.scope_key != scope_key:
                    since_status = "different_scope"
                else:
                    base_entry = cand

            if base_entry is not None:
                is_diff = True
                since_status = "ok"
                tree_markdown, diff_summary = self._render_diff(base_entry, entry, title=title)
            else:
                tree_markdown = format_elements_markdown(
                    final_elements,
                    snapshot_id=snapshot_id,
                    ui_tree_revision=rev,
                    title=title,
                    observations=obs_list,
                    truncated=truncated,
                    truncation_reason=truncation_reason,
                    total_count=entry.total_element_count,
                    query=query,
                )
        else:
            tree_markdown = format_elements_markdown(
                final_elements,
                snapshot_id=snapshot_id,
                ui_tree_revision=rev,
                title=title,
                observations=obs_list,
                truncated=truncated,
                truncation_reason=truncation_reason,
                total_count=entry.total_element_count,
                query=query,
            )

        return {
            "snapshot_id": snapshot_id,
            "ui_tree_revision": rev,
            "elements": final_elements,
            "tree_markdown": tree_markdown,
            "is_diff": is_diff,
            "since_status": since_status,
            "diff_summary": diff_summary,
            "invalidated_snapshot_ids": invalidated[-3:],
        }

    def _render_diff(
        self,
        base: SnapshotEntry,
        curr: SnapshotEntry,
        *,
        title: str = "",
    ) -> tuple[str, dict[str, Any]]:
        added: list[str] = []
        changed: list[str] = []
        removed: list[str] = []

        base_keys = set(base.index_map.keys())
        curr_keys = set(curr.index_map.keys())

        for idx in sorted(curr_keys - base_keys):
            added.append(_format_row(idx, curr.index_map[idx], prefix="+ "))
        for idx in sorted(curr_keys & base_keys):
            b_el = base.index_map[idx]
            c_el = curr.index_map[idx]
            if _element_signature(b_el) != _element_signature(c_el):
                changed.append(_format_row(idx, c_el, prefix="~ "))
        for idx in sorted(base_keys - curr_keys):
            removed.append(_format_row(idx, base.index_map[idx], prefix="- ", include_rect=False))

        # Include display-only observation texts (e.g., Win32 Static labels like "Counter: 1")
        base_obs_texts = [
            f'{_norm_role(o)} "{((o.name or o.value or "").replace(chr(10), " ").strip())}"'
            for o in base.observations
            if (o.name or "").strip() or (o.value or "").strip()
        ]
        curr_obs_texts = [
            f'{_norm_role(o)} "{((o.name or o.value or "").replace(chr(10), " ").strip())}"'
            for o in curr.observations
            if (o.name or "").strip() or (o.value or "").strip()
        ]
        base_obs_set = set(base_obs_texts)
        curr_obs_set = set(curr_obs_texts)
        for txt in curr_obs_texts:
            if txt not in base_obs_set:
                added.append(f"+ {txt}")
        for txt in base_obs_texts:
            if txt not in curr_obs_set:
                removed.append(f"- {txt}")

        header = (
            f"snapshot_id={curr.snapshot_id} | ui_tree_revision={curr.revision} "
            f"| since={base.snapshot_id}"
        )
        if title:
            header += f' | title="{title[:60]}"'

        lines = [header]
        if not added and not changed and not removed:
            lines.append(f"no change since {base.snapshot_id}")
        else:
            lines.extend(added)
            lines.extend(changed)
            lines.extend(removed)

        summary = {
            "base_snapshot_id": base.snapshot_id,
            "added": len(added),
            "changed": len(changed),
            "removed": len(removed),
            "unchanged": not (added or changed or removed),
        }
        return "\n".join(lines), summary

    def get_revision(self, target_key: str, session: str = "default") -> int:
        return self._target_revision.get((session, target_key), 0)

    def get_snapshot(self, snapshot_id: str) -> Optional[SnapshotEntry]:
        return self._snapshots.get(snapshot_id)

    def get_latest(self, target_key: str, session: str = "default") -> Optional[SnapshotEntry]:
        history = self._target_history.get((session, target_key))
        if not history:
            return None
        return self._snapshots.get(history[-1])

    def validate_revision(
        self,
        target_key: str,
        expected_revision: Optional[int],
        *,
        session: str = "default",
    ) -> tuple[bool, Optional[str]]:
        if expected_revision is None:
            return True, None
        current = self._target_revision.get((session, target_key), 0)
        if current == 0:
            return False, f"No revision recorded for target {target_key}; observe first."
        if current != int(expected_revision):
            return (
                False,
                f"STALE_REVISION: expected ui_tree_revision={expected_revision}, current is {current}",
            )
        return True, None

    def resolve_token(
        self,
        token: str,
        *,
        current_elements: Optional[list[UIElement]] = None,
    ) -> tuple[Optional[UIElement], bool, Optional[str]]:
        """Resolve `<snapshot_id>:<index>` to a UIElement, with 1-shot unique (role, name) recovery.

        Returns `(element, recovered_from_stale, error_message)`.
        """
        if not token or ":" not in token:
            return None, False, f"Invalid element_token format: {token!r}"
        snap_id, idx_str = token.rsplit(":", 1)
        if not idx_str.isdigit():
            return None, False, f"Invalid element_token index: {token!r}"
        idx = int(idx_str)
        snap = self._snapshots.get(snap_id)
        if snap is None:
            return None, False, f"Snapshot {snap_id!r} expired or unknown"
        old_el = snap.index_map.get(idx)
        if old_el is None:
            return None, False, f"Element [{idx}] not found in snapshot {snap_id!r}"

        # If caller supplied live elements (or latest snapshot exists), check freshness
        latest = self.get_latest(snap.target_key, session=snap.session)
        if current_elements is None and (latest is None or latest.snapshot_id == snap_id):
            return old_el, False, None

        live = current_elements if current_elements is not None else (latest.elements if latest else [])
        # Exact ref_id still present
        for el in live:
            if el.ref_id == old_el.ref_id:
                return el, False, None

        # 1-shot unique (role, name) recovery for stale snapshot
        old_role = _norm_role(old_el).lower()
        old_name = (old_el.name or "").strip().lower()
        if old_name:
            matches = [
                el
                for el in live
                if _norm_role(el).lower() == old_role and (el.name or "").strip().lower() == old_name
            ]
            if len(matches) == 1:
                return matches[0], True, None
        return old_el, False, None

    def set_zoom_context(
        self,
        target_key: str,
        *,
        crop_rect_orig: tuple[int, int, int, int],
        width: int,
        height: int,
        orig_width: int,
        orig_height: int,
        session: str = "default",
    ) -> ZoomContext:
        ctx = ZoomContext(
            target_key=target_key,
            crop_rect_orig=crop_rect_orig,
            width=max(1, width),
            height=max(1, height),
            orig_width=max(1, orig_width),
            orig_height=max(1, orig_height),
        )
        self._zoom_ctx[(session, target_key)] = ctx
        return ctx

    def translate_from_zoom(
        self,
        target_key: str,
        zx: float,
        zy: float,
        *,
        session: str = "default",
    ) -> tuple[Optional[tuple[int, int]], Optional[str]]:
        ctx = self._zoom_ctx.get((session, target_key))
        if ctx is None:
            return None, "ZOOM_CONTEXT_MISSING: call zoom() first on this target"
        cl, ct, cr, cb = ctx.crop_rect_orig
        cw = max(1, cr - cl)
        ch = max(1, cb - ct)
        ox = cl + (float(zx) * cw) / ctx.width
        oy = ct + (float(zy) * ch) / ctx.height
        return (int(round(ox)), int(round(oy))), None
