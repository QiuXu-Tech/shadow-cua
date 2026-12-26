"""Deterministic tri-state state verifier (`satisfied` | `unsatisfied` | `unknown`).

Never treats `unknown` or truncated absence checks as success.
Supports `stable_samples` consecutive passing observations within `timeout_ms`.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Literal, Optional

from pydantic import BaseModel, Field

from shadow_cua.protocol import Observation, UIElement

TriState = Literal["satisfied", "unsatisfied", "unknown"]


class PredicateResult(BaseModel):
    predicate: dict[str, Any]
    status: TriState
    detail: str = ""


class VerifyStateReport(BaseModel):
    status: TriState
    ok: bool
    samples_collected: int = 0
    stable_samples_achieved: int = 0
    elapsed_ms: float = 0.0
    predicates: list[PredicateResult] = Field(default_factory=list)
    final_observation: Optional[Observation] = None


def _matches_selector(el: UIElement, pred: dict[str, Any]) -> bool:
    role_filter = (pred.get("role") or "").strip().lower()
    if role_filter:
        el_role = (el.role or el.control_type or "").strip().lower()
        if role_filter not in el_role and el_role != role_filter:
            # Map common synonyms
            syn = {
                "textfield": ("edit", "textbox", "input"),
                "textbox": ("edit", "input"),
                "checkbox": ("checkbox",),
                "button": ("button", "splitbutton"),
                "menuitem": ("menuitem",),
                "listitem": ("listitem", "dataitem"),
            }
            accepted = syn.get(role_filter, (role_filter,))
            if not any(a in el_role for a in accepted):
                return False

    name_eq = pred.get("name")
    if name_eq is not None:
        if (el.name or "").strip().lower() != str(name_eq).strip().lower():
            return False

    label_contains = pred.get("label_contains")
    if label_contains:
        needle = str(label_contains).strip().lower()
        hay = f"{el.name or ''} {el.automation_id or ''}".lower()
        if needle not in hay:
            return False

    return True


def evaluate_predicate(
    pred: dict[str, Any],
    obs: Observation,
    *,
    window_rect: Optional[tuple[int, int, int, int]] = None,
    elements_complete: bool = True,
    prev_hash: Optional[str] = None,
) -> PredicateResult:
    """Evaluate one bounded predicate deterministically against an Observation."""
    # Support nested cua-driver style `{element: {selector: ..., ...}}` or flat predicate dicts
    if "element" in pred and isinstance(pred["element"], dict):
        ep = dict(pred["element"])
        sel = ep.pop("selector", {}) or {}
        flat = {**sel, **ep}
        return _eval_element_predicate(pred, flat, obs, elements_complete=elements_complete)

    if "window" in pred and isinstance(pred["window"], dict):
        return _eval_window_predicate(pred, pred["window"], obs, window_rect=window_rect)

    if "frame_changed" in pred:
        want = bool(pred["frame_changed"])
        if prev_hash is None and not obs.frame_hash:
            return PredicateResult(predicate=pred, status="unknown", detail="no frame hash available")
        changed = (obs.frame_hash != prev_hash) if prev_hash is not None else bool(obs.changed)
        return PredicateResult(
            predicate=pred,
            status="satisfied" if changed == want else "unsatisfied",
            detail=f"frame_changed={changed} expected={want}",
        )

    if "text" in pred and "role" not in pred and "name" not in pred and "label_contains" not in pred:
        needle = str(pred["text"]).strip().lower()
        want_gone = bool(pred.get("gone", False))
        all_rows = list(obs.elements)
        raw_obs = (obs.metadata or {}).get("observations") or []
        texts = [
            (el.name or "") + " " + (el.value or "")
            for el in all_rows
        ]
        for ro in raw_obs:
            if isinstance(ro, dict):
                texts.append(f"{ro.get('name', '')} {ro.get('value', '')}")
            elif isinstance(ro, UIElement):
                texts.append(f"{ro.name} {ro.value or ''}")
        if obs.som_manifest:
            texts.append(obs.som_manifest)
        found = any(needle in t.lower() for t in texts)
        if want_gone:
            if not found:
                if not elements_complete:
                    return PredicateResult(
                        predicate=pred,
                        status="unknown",
                        detail=f"text {pred['text']!r} absent in partial tree (elements_complete=False)",
                    )
                return PredicateResult(predicate=pred, status="satisfied", detail=f"text {pred['text']!r} gone")
            return PredicateResult(predicate=pred, status="unsatisfied", detail=f"text {pred['text']!r} still present")
        if found:
            return PredicateResult(predicate=pred, status="satisfied", detail=f"text {pred['text']!r} found")
        if not elements_complete:
            return PredicateResult(
                predicate=pred,
                status="unknown",
                detail=f"text {pred['text']!r} not in partial tree",
            )
        return PredicateResult(predicate=pred, status="unsatisfied", detail=f"text {pred['text']!r} not found")

    return _eval_element_predicate(pred, pred, obs, elements_complete=elements_complete)


def _eval_element_predicate(
    orig_pred: dict[str, Any],
    flat: dict[str, Any],
    obs: Observation,
    *,
    elements_complete: bool,
) -> PredicateResult:
    matches = [el for el in obs.elements if _matches_selector(el, flat)]
    # Also search observations for pure text existence when `text`, `name`, or `label_contains` specified
    role_filter = (flat.get("role") or "").strip().lower()
    if (
        not matches
        and (not role_filter or role_filter in ("text", "static", "label"))
        and (flat.get("text") or flat.get("name") or flat.get("label_contains"))
    ):
        needle = str(flat.get("text") or flat.get("name") or flat.get("label_contains")).strip().lower()
        for ro in (obs.metadata or {}).get("observations") or []:
            rn = (ro.get("name", "") if isinstance(ro, dict) else ro.name) or ""
            rv = (ro.get("value", "") if isinstance(ro, dict) else (ro.value or "")) or ""
            if needle in f"{rn} {rv}".lower():
                if isinstance(ro, dict):
                    matches.append(UIElement.model_validate(ro))
                else:
                    matches.append(ro)
                break

    if flat.get("gone") is True or flat.get("exists") is False:
        if not matches:
            if not elements_complete:
                return PredicateResult(
                    predicate=orig_pred,
                    status="unknown",
                    detail="absence cannot be proven on incomplete tree",
                )
            return PredicateResult(predicate=orig_pred, status="satisfied", detail="element absent")
        return PredicateResult(predicate=orig_pred, status="unsatisfied", detail=f"{len(matches)} matching element(s) remain")

    if not matches:
        if not elements_complete:
            return PredicateResult(
                predicate=orig_pred,
                status="unknown",
                detail="no match in incomplete tree",
            )
        return PredicateResult(predicate=orig_pred, status="unsatisfied", detail="no matching element found")

    el = matches[0]
    if flat.get("enabled") is not None:
        want = bool(flat["enabled"])
        if bool(el.enabled) != want:
            return PredicateResult(
                predicate=orig_pred,
                status="unsatisfied",
                detail=f"enabled={el.enabled} expected={want}",
            )
    if flat.get("selected") is not None:
        want = bool(flat["selected"])
        ts = (el.toggle_state or "").lower()
        is_sel = ts == "on" or bool(el.extra.get("selected", False))
        if ts == "" and "selected" not in el.extra:
            return PredicateResult(
                predicate=orig_pred,
                status="unknown",
                detail="element exposes no selection/toggle state",
            )
        if is_sel != want:
            return PredicateResult(
                predicate=orig_pred,
                status="unsatisfied",
                detail=f"selected={is_sel} expected={want}",
            )
    if flat.get("value_equals") is not None:
        want = str(flat["value_equals"])
        if el.value is None:
            return PredicateResult(predicate=orig_pred, status="unknown", detail="element value unavailable")
        if str(el.value) != want:
            return PredicateResult(
                predicate=orig_pred,
                status="unsatisfied",
                detail=f"value={el.value!r} expected={want!r}",
            )
    if flat.get("value_contains") is not None:
        want = str(flat["value_contains"])
        if el.value is None:
            return PredicateResult(predicate=orig_pred, status="unknown", detail="element value unavailable")
        if want not in str(el.value):
            return PredicateResult(
                predicate=orig_pred,
                status="unsatisfied",
                detail=f"value={el.value!r} missing substring {want!r}",
            )
    return PredicateResult(predicate=orig_pred, status="satisfied", detail=f"matched {el.ref_id} ({el.name!r})")


def _eval_window_predicate(
    orig_pred: dict[str, Any],
    wp: dict[str, Any],
    obs: Observation,
    *,
    window_rect: Optional[tuple[int, int, int, int]],
) -> PredicateResult:
    if wp.get("exists") is not None:
        want = bool(wp["exists"])
        exists = window_rect is not None or bool(obs.hwnd)
        if exists != want:
            return PredicateResult(predicate=orig_pred, status="unsatisfied", detail=f"window exists={exists} expected={want}")
    if "bounds" in wp and isinstance(wp["bounds"], dict):
        if window_rect is None:
            return PredicateResult(predicate=orig_pred, status="unknown", detail="window rect unavailable")
        b = wp["bounds"]
        tol = float(b.get("tolerance_px", 8))
        l, t, r, bot = window_rect
        aw, ah = r - l, bot - t
        checks = [
            ("x", l, float(b.get("x", l))),
            ("y", t, float(b.get("y", t))),
            ("width", aw, float(b.get("width", aw))),
            ("height", ah, float(b.get("height", ah))),
        ]
        for label, actual, expected in checks:
            if abs(actual - expected) > tol:
                return PredicateResult(
                    predicate=orig_pred,
                    status="unsatisfied",
                    detail=f"window {label}={actual} expected={expected} (tol={tol})",
                )
    return PredicateResult(predicate=orig_pred, status="satisfied", detail="window predicate satisfied")


async def verify_state_loop(
    observe_fn: Callable[[], Awaitable[tuple[Observation, Optional[tuple[int, int, int, int]], bool]]],
    predicates: list[dict[str, Any]],
    *,
    timeout_ms: int = 5000,
    stable_samples: int = 2,
    poll_ms: int = 120,
    prev_hash: Optional[str] = None,
) -> VerifyStateReport:
    """Poll `observe_fn` until all predicates are `satisfied` for `stable_samples` consecutive reads."""
    t0 = time.perf_counter()
    needed = max(1, min(int(stable_samples), 5))
    deadline = t0 + max(0, int(timeout_ms)) / 1000.0
    streak = 0
    samples = 0
    last_results: list[PredicateResult] = []
    last_obs: Optional[Observation] = None
    overall: TriState = "unknown"

    while True:
        obs, win_rect, complete = await observe_fn()
        samples += 1
        last_obs = obs
        last_results = [
            evaluate_predicate(
                p,
                obs,
                window_rect=win_rect,
                elements_complete=complete,
                prev_hash=prev_hash,
            )
            for p in predicates
        ]
        statuses = [r.status for r in last_results]
        if statuses and all(s == "satisfied" for s in statuses):
            streak += 1
            overall = "satisfied"
            if streak >= needed:
                break
        elif any(s == "unsatisfied" for s in statuses):
            streak = 0
            overall = "unsatisfied"
        else:
            streak = 0
            overall = "unknown"

        if timeout_ms <= 0 or time.perf_counter() >= deadline:
            break
        await asyncio.sleep(poll_ms / 1000.0)

    return VerifyStateReport(
        status=overall,
        ok=(overall == "satisfied" and streak >= needed),
        samples_collected=samples,
        stable_samples_achieved=streak,
        elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        predicates=last_results,
        final_observation=last_obs,
    )
