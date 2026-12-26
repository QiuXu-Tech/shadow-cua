"""v2 Orchestration engines: `run_steps`, `invoke_menu`, and AST-audited `run_script`."""

from __future__ import annotations

import ast
import asyncio
import time
from typing import Any, Awaitable, Callable, Optional

from shadow_cua.protocol import (
    ActionResult,
    ActionSpec,
    Observation,
    UIElement,
)
from shadow_cua.snapshot_store import SnapshotStore
from shadow_cua.verifier import VerifyStateReport, evaluate_predicate, verify_state_loop

_ROLE_SYNONYMS: dict[str, tuple[str, ...]] = {
    "button": ("button", "splitbutton", "togglebutton"),
    "textfield": ("edit", "textbox", "input", "textarea"),
    "textbox": ("edit", "input", "textarea"),
    "edit": ("edit", "textbox", "input", "textarea"),
    "checkbox": ("checkbox",),
    "radio": ("radiobutton", "radio"),
    "radiobutton": ("radiobutton", "radio"),
    "link": ("hyperlink", "link", "a"),
    "menuitem": ("menuitem",),
    "menu": ("menu", "menubar", "menuitem"),
    "listitem": ("listitem", "dataitem", "option"),
    "combobox": ("combobox", "select"),
    "tab": ("tabitem", "tab"),
    "tabitem": ("tabitem", "tab"),
    "slider": ("slider",),
}


def _match_elements(
    elements: list[UIElement],
    *,
    role: Optional[str] = None,
    name: Optional[str] = None,
) -> list[UIElement]:
    role_low = (role or "").strip().lower()
    name_low = (name or "").strip().lower()
    accepted_roles = _ROLE_SYNONYMS.get(role_low, (role_low,)) if role_low else ()

    exact_matches: list[UIElement] = []
    sub_matches: list[UIElement] = []

    for el in elements:
        el_role = (el.role or el.control_type or "").strip().lower()
        if accepted_roles and not any(r in el_role or el_role == r for r in accepted_roles):
            continue
        el_name = (el.name or "").strip().lower()
        if not name_low:
            exact_matches.append(el)
        elif el_name == name_low:
            exact_matches.append(el)
        elif name_low in el_name or name_low in (el.automation_id or "").strip().lower():
            sub_matches.append(el)

    return exact_matches if exact_matches else sub_matches


def _normalize_step(raw: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Support `{tool, args}`, `{tool, ...fields}`, `{<tool>: args}`, or check-only steps."""
    meta = {
        "wait_for": raw.get("wait_for"),
        "expect": raw.get("expect"),
        "timeout_ms": int(raw.get("timeout_ms") or 3000),
    }
    if "tool" in raw and raw["tool"]:
        tool = str(raw["tool"])
        if isinstance(raw.get("args"), dict):
            args = dict(raw["args"])
        else:
            args = {
                k: v
                for k, v in raw.items()
                if k not in ("tool", "args", "wait_for", "expect", "timeout_ms")
            }
        return tool, args, meta

    known_tools = {
        "click",
        "double_click",
        "right_click",
        "mouse_down",
        "mouse_up",
        "drag",
        "stroke",
        "set_value",
        "type_text",
        "press_key",
        "key",
        "hotkey",
        "scroll",
        "toggle",
        "select",
        "expand",
        "collapse",
        "navigate",
        "wait",
        "screenshot",
    }
    for k, v in raw.items():
        if k in known_tools and isinstance(v, dict):
            return k, dict(v), meta

    if meta["wait_for"] or meta["expect"]:
        return "__check_only__", {}, meta
    raise ValueError(f"Unrecognized step format: {raw!r}")


class StepsEngine:
    """Runs multi-step named/token batches with `wait_for`, `expect`, stale-token retry, and diff observe."""

    def __init__(self, sdk: Any, snapshots: SnapshotStore) -> None:
        self.sdk = sdk
        self.snapshots = snapshots

    async def _resolve_window(
        self,
        *,
        hwnd: Optional[int],
        pid: Optional[int],
        app: Optional[str],
        window_title: Optional[str],
    ) -> Optional[int]:
        if hwnd:
            return int(hwnd)
        if not pid and not app and not window_title:
            return None
        wins = await self.sdk.list_windows()
        app_low = (app or "").strip().lower()
        win_low = (window_title or "").strip().lower()
        for w in wins:
            if not w.visible:
                continue
            if pid and w.pid != pid:
                continue
            if app_low and app_low not in (w.process_name or "").lower() and app_low not in (w.title or "").lower():
                continue
            if win_low and win_low not in (w.title or "").lower():
                continue
            return w.hwnd
        return None

    async def _observe_raw(
        self,
        *,
        hwnd: Optional[int],
        backend: str,
        include_image: bool = False,
        since: Optional[str] = None,
        query: Optional[str] = None,
        max_elements: int = 300,
    ) -> Observation:
        if backend == "cdp" or (not hwnd and self.sdk.cdp.is_running):
            return await self.sdk.browser_observe(
                include_image=include_image,
                include_som=False,
                since=since,
                query=query,
                tree_format="markdown",
            )
        if not hwnd:
            raise ValueError("No target window (hwnd/app/window) or active browser session")
        return await self.sdk.observe(
            hwnd=hwnd,
            backend="uia",
            include_image=include_image,
            include_som=False,
            max_elements=max_elements,
            since=since,
            query=query,
            tree_format="markdown",
        )

    async def run_steps(
        self,
        steps: list[dict[str, Any]],
        *,
        hwnd: Optional[int] = None,
        pid: Optional[int] = None,
        app: Optional[str] = None,
        window: Optional[str] = None,
        backend: str = "auto",
        delay_ms: int = 0,
        delivery_mode: str = "background",
        foreground_fallback: bool = False,
        observe: Optional[dict[str, Any]] = None,
        session: str = "default",
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not steps:
            return {"ok": False, "error": "steps must be non-empty", "results": []}
        if len(steps) > 64:
            return {"ok": False, "error": "at most 64 steps allowed per call", "results": []}

        cur_hwnd = await self._resolve_window(hwnd=hwnd, pid=pid, app=app, window_title=window)
        cur_backend = backend
        if cur_backend == "auto" and cur_hwnd is None and self.sdk.cdp.is_running:
            cur_backend = "cdp"

        step_reports: list[dict[str, Any]] = []
        all_ok = True
        failed_step: Optional[int] = None
        failed_phase: Optional[str] = None
        last_error: Optional[str] = None
        last_obs: Optional[Observation] = None
        initial_snap_ids: dict[str, str] = {}
        if cur_hwnd is not None:
            pre = self.snapshots.get_latest(f"hwnd:{cur_hwnd}", session=session)
            if pre is not None:
                initial_snap_ids[f"hwnd:{cur_hwnd}"] = pre.snapshot_id
        elif cur_backend == "cdp":
            pre = self.snapshots.get_latest("cdp:active", session=session)
            if pre is not None:
                initial_snap_ids["cdp:active"] = pre.snapshot_id

        for idx, raw_step in enumerate(steps):
            st0 = time.perf_counter()
            try:
                tool, args, meta = _normalize_step(raw_step)
            except Exception as exc:
                all_ok = False
                failed_step = idx
                failed_phase = "parse"
                last_error = str(exc)
                step_reports.append({"step": idx, "ok": False, "phase": "parse", "error": str(exc)})
                break

            step_hwnd = args.get("hwnd")
            step_pid = args.get("pid")
            step_app = args.get("app")
            step_win = args.get("window")
            if step_hwnd or step_pid or step_app or step_win:
                resolved = await self._resolve_window(
                    hwnd=step_hwnd,
                    pid=step_pid,
                    app=step_app,
                    window_title=step_win,
                )
                if resolved:
                    cur_hwnd = resolved
            eff_hwnd = step_hwnd or args.get("window_id") or cur_hwnd
            eff_backend = str(args.get("backend") or cur_backend)
            tkey = "cdp:active" if eff_backend == "cdp" else (f"hwnd:{eff_hwnd}" if eff_hwnd else "")
            if tkey and tkey not in initial_snap_ids:
                pre_t = self.snapshots.get_latest(tkey, session=session)
                if pre_t is not None:
                    initial_snap_ids[tkey] = pre_t.snapshot_id

            # 1. Pre-condition wait_for
            wait_for = meta.get("wait_for")
            if wait_for:
                preds = wait_for if isinstance(wait_for, list) else [wait_for]
                w_timeout = int(
                    max((p.get("timeout_ms", 5000) for p in preds if isinstance(p, dict)), default=5000)
                )

                async def _obs_cb():
                    o = await self._observe_raw(hwnd=eff_hwnd, backend=eff_backend, include_image=False)
                    return o, None, bool((o.metadata or {}).get("elements_complete", True))

                w_rep = await verify_state_loop(
                    _obs_cb,
                    preds,
                    timeout_ms=w_timeout,
                    stable_samples=1,
                    poll_ms=100,
                )
                if not w_rep.ok:
                    all_ok = False
                    failed_step = idx
                    failed_phase = "wait_for"
                    last_error = f"wait_for failed ({w_rep.status}): {[p.detail for p in w_rep.predicates]}"
                    step_reports.append(
                        {"step": idx, "tool": tool, "ok": False, "phase": "wait_for", "error": last_error}
                    )
                    break
                last_obs = w_rep.final_observation

            if tool == "__check_only__":
                expect_raw = meta.get("expect")
                if expect_raw:
                    preds = expect_raw if isinstance(expect_raw, list) else [expect_raw]
                    e_timeout = int(
                        max((p.get("timeout_ms", 2000) for p in preds if isinstance(p, dict)), default=2000)
                    )

                    async def _obs_cb2():
                        o = await self._observe_raw(hwnd=eff_hwnd, backend=eff_backend, include_image=False)
                        return o, None, bool((o.metadata or {}).get("elements_complete", True))

                    e_rep = await verify_state_loop(
                        _obs_cb2, preds, timeout_ms=e_timeout, stable_samples=1, poll_ms=100
                    )
                    if not e_rep.ok:
                        all_ok = False
                        failed_step = idx
                        failed_phase = "expect"
                        last_error = f"expect failed ({e_rep.status}): {[p.detail for p in e_rep.predicates]}"
                        step_reports.append(
                            {"step": idx, "tool": tool, "ok": False, "phase": "expect", "error": last_error}
                        )
                        break
                    last_obs = e_rep.final_observation
                step_reports.append(
                    {
                        "step": idx,
                        "tool": tool,
                        "ok": True,
                        "elapsed_ms": round((time.perf_counter() - st0) * 1000.0, 2),
                    }
                )
                continue

            # Map cua-driver tool aliases cleanly
            action_name = "key" if tool == "press_key" else tool
            ref_id = args.get("ref_id")
            element_token = args.get("element_token")
            recovered_stale = False

            # Resolve element_token with 1-shot unique (role, name) recovery
            if element_token and not ref_id:
                obs_live = last_obs
                if obs_live is None:
                    obs_live = await self._observe_raw(hwnd=eff_hwnd, backend=eff_backend, include_image=False)
                    last_obs = obs_live
                el_found, recovered_stale, err = self.snapshots.resolve_token(
                    str(element_token),
                    current_elements=obs_live.elements if obs_live else None,
                )
                if el_found is None:
                    all_ok = False
                    failed_step = idx
                    failed_phase = "find"
                    last_error = err or f"Token not found: {element_token}"
                    step_reports.append(
                        {"step": idx, "tool": tool, "ok": False, "phase": "find", "error": last_error}
                    )
                    break
                ref_id = el_found.ref_id

            # Resolve target by role / name (with polling up to step timeout_ms!)
            role = args.get("role")
            name = args.get("name")
            nth = int(args.get("nth") or 0)
            if (role or name) and not ref_id:
                deadline = time.perf_counter() + max(0.0, meta["timeout_ms"] / 1000.0)
                matched: list[UIElement] = []
                while True:
                    obs_live = await self._observe_raw(hwnd=eff_hwnd, backend=eff_backend, include_image=False)
                    last_obs = obs_live
                    matched = _match_elements(obs_live.elements, role=role, name=name)
                    if matched:
                        break
                    if time.perf_counter() >= deadline:
                        break
                    await asyncio.sleep(0.12)

                if not matched:
                    all_ok = False
                    failed_step = idx
                    failed_phase = "find"
                    last_error = f"Target not found: role={role!r} name={name!r}"
                    step_reports.append(
                        {"step": idx, "tool": tool, "ok": False, "phase": "find", "error": last_error}
                    )
                    break
                if len(matched) > 1 and "nth" not in args:
                    cands = [
                        f"[{e.extra.get('index', '?')}] {e.control_type} {e.name!r}"
                        for e in matched[:6]
                    ]
                    all_ok = False
                    failed_step = idx
                    failed_phase = "find"
                    last_error = f"Ambiguous target ({len(matched)} matches): {cands}; pass nth"
                    step_reports.append(
                        {"step": idx, "tool": tool, "ok": False, "phase": "find", "error": last_error}
                    )
                    break
                chosen = matched[min(nth, len(matched) - 1)]
                ref_id = chosen.ref_id

            # Build ActionSpec
            eff_delivery = str(args.get("delivery_mode") or delivery_mode)
            allow_fg = bool(args.get("allow_foreground", foreground_fallback or eff_delivery == "foreground"))
            spec_kwargs: dict[str, Any] = {
                "action": action_name,
                "backend": "cdp" if eff_backend == "cdp" else ("auto" if eff_backend == "auto" else eff_backend),
                "hwnd": eff_hwnd if eff_backend != "cdp" else None,
                "ref_id": ref_id,
                "som_id": args.get("som_id"),
                "target": args.get("target"),
                "x": int(round(args["x"])) if args.get("x") is not None else (int(round(args["from_x"])) if args.get("from_x") is not None else None),
                "y": int(round(args["y"])) if args.get("y") is not None else (int(round(args["from_y"])) if args.get("from_y") is not None else None),
                "to_x": int(round(args["to_x"])) if args.get("to_x") is not None else None,
                "to_y": int(round(args["to_y"])) if args.get("to_y") is not None else None,
                "steps": args.get("steps"),
                "step_delay_ms": args.get("step_delay_ms"),
                "points": args.get("points"),
                "text": args.get("text"),
                "value": args.get("value"),
                "key": args.get("key") or ("+".join(args["keys"]) if isinstance(args.get("keys"), list) else None),
                "modifiers": args.get("modifiers") or args.get("modifier") or [],
                "delta": args.get("delta") or args.get("amount"),
                "url": args.get("url"),
                "from_zoom": bool(args.get("from_zoom", False)),
                "ui_tree_revision": args.get("ui_tree_revision"),
                "capture_id": args.get("capture_id"),
                "delivery_mode": eff_delivery,
                "allow_foreground": allow_fg,
                "verify": False,  # StepsEngine verifies via `expect` or end-of-batch `observe`
            }
            spec = ActionSpec.model_validate({k: v for k, v in spec_kwargs.items() if v is not None})
            res: ActionResult = await self.sdk.act(spec, hwnd=eff_hwnd)

            # Optional 1-shot foreground fallback on BACKGROUND_UNAVAILABLE
            if (
                not res.ok
                and foreground_fallback
                and res.error_code == "BACKGROUND_UNAVAILABLE"
                and spec.delivery_mode != "foreground"
            ):
                fg_spec = spec.model_copy(
                    update={"delivery_mode": "foreground", "allow_foreground": True}
                )
                res = await self.sdk.act(fg_spec, hwnd=eff_hwnd)

            if not res.ok:
                all_ok = False
                failed_step = idx
                failed_phase = "action"
                last_error = res.error or f"{res.error_code}: action failed"
                step_reports.append(
                    {
                        "step": idx,
                        "tool": tool,
                        "ok": False,
                        "phase": "action",
                        "error_code": res.error_code,
                        "error": last_error,
                        "recovered_stale": recovered_stale,
                        "elapsed_ms": round((time.perf_counter() - st0) * 1000.0, 2),
                    }
                )
                break

            # Post-condition expect (up to 4 checks)
            expect_raw = meta.get("expect")
            if expect_raw:
                preds = (expect_raw if isinstance(expect_raw, list) else [expect_raw])[:4]
                e_timeout = int(
                    max((p.get("timeout_ms", 2000) for p in preds if isinstance(p, dict)), default=2000)
                )

                async def _obs_cb_exp():
                    o = await self._observe_raw(hwnd=eff_hwnd, backend=eff_backend, include_image=False)
                    return o, None, bool((o.metadata or {}).get("elements_complete", True))

                e_rep: VerifyStateReport = await verify_state_loop(
                    _obs_cb_exp, preds, timeout_ms=e_timeout, stable_samples=1, poll_ms=100
                )
                if not e_rep.ok:
                    all_ok = False
                    failed_step = idx
                    failed_phase = "expect"
                    last_error = f"expect failed ({e_rep.status}): {[p.detail for p in e_rep.predicates]}"
                    step_reports.append(
                        {
                            "step": idx,
                            "tool": tool,
                            "ok": False,
                            "phase": "expect",
                            "error": last_error,
                            "elapsed_ms": round((time.perf_counter() - st0) * 1000.0, 2),
                        }
                    )
                    break
                last_obs = e_rep.final_observation

            step_reports.append(
                {
                    "step": idx,
                    "tool": tool,
                    "ok": True,
                    "backend_used": res.backend_used,
                    "pattern_used": res.pattern_used,
                    "recovered_stale": recovered_stale,
                    "latency_ms": round(res.latency_ms, 2),
                    "elapsed_ms": round((time.perf_counter() - st0) * 1000.0, 2),
                }
            )

            if delay_ms > 0 and idx < len(steps) - 1:
                await asyncio.sleep(min(delay_ms, 2000) / 1000.0)

        end_obs: Optional[dict[str, Any]] = None
        if observe is not None:
            o_hwnd = observe.get("hwnd") or cur_hwnd
            o_backend = str(observe.get("backend") or cur_backend)
            o_since = observe.get("since", "latest")
            o_tkey = "cdp:active" if o_backend == "cdp" else (f"hwnd:{o_hwnd}" if o_hwnd else "")
            if o_since == "latest" and o_tkey in initial_snap_ids:
                o_since = initial_snap_ids[o_tkey]
            o_img = bool(observe.get("include_screenshot", False) or observe.get("include_image", False))
            o_query = observe.get("query")
            if "max_elements" in observe:
                o_max = int(observe["max_elements"])
            else:
                base_snap = self.snapshots.get_snapshot(initial_snap_ids[o_tkey]) if o_tkey in initial_snap_ids else None
                o_max = int(base_snap.scope_key[1]) if (base_snap is not None and base_snap.scope_key[1] is not None) else 300
            try:
                obs_obj = await self._observe_raw(
                    hwnd=o_hwnd,
                    backend=o_backend,
                    include_image=o_img,
                    since=o_since,
                    query=o_query,
                    max_elements=o_max,
                )
                d = obs_obj.model_dump()
                if not o_img:
                    d.pop("image_b64", None)
                    d.pop("som_image_b64", None)
                d["element_count"] = len(d.get("elements") or [])
                # Keep response compact in diff mode
                if d.get("metadata", {}).get("is_diff"):
                    d.pop("elements", None)
                end_obs = d
            except Exception as exc:
                end_obs = {"error": str(exc)}

        return {
            "ok": all_ok,
            "steps_executed": len(step_reports),
            "steps_total": len(steps),
            "failed_step": failed_step,
            "failed_phase": failed_phase,
            "error": last_error,
            "total_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "results": step_reports,
            "observe": end_obs,
        }

    async def invoke_menu(self, hwnd: int, path: list[str]) -> dict[str, Any]:
        """Resolve an exact native menu path one level at a time via UIA ExpandCollapse/Invoke."""
        if not path:
            return {"ok": False, "error": "menu path must be non-empty", "steps": []}

        steps_log: list[dict[str, Any]] = []
        for idx, segment in enumerate(path):
            is_last = idx == len(path) - 1
            tree = await self.sdk.native.uia_tree(
                hwnd=hwnd,
                max_depth=10,
                max_elements=400,
                interactive_only=True,
                query=segment,
            )
            raw_els = tree.get("elements") or []
            els = [UIElement.model_validate(e) for e in raw_els]
            matches = _match_elements(els, role="menuitem", name=segment)
            if not matches:
                matches = _match_elements(els, name=segment)
            if not matches:
                return {
                    "ok": False,
                    "error": f"Menu item {segment!r} not found at depth {idx}",
                    "steps": steps_log,
                }
            if len(matches) > 1:
                exact = [m for m in matches if m.name.strip().lower() == segment.strip().lower()]
                if len(exact) == 1:
                    matches = exact
                else:
                    return {
                        "ok": False,
                        "error": f"Ambiguous menu item {segment!r}: {[m.name for m in matches[:5]]}",
                        "steps": steps_log,
                    }
            target = matches[0]
            action = "invoke" if is_last else ("expand" if "expand_collapse" in target.patterns else "invoke")
            res = await self.sdk.native.uia_act(hwnd=hwnd, ref_id=target.ref_id, action=action)
            steps_log.append({"segment": segment, "action": action, "pattern": res.get("pattern_used")})
            if not is_last:
                await asyncio.sleep(0.15)

        return {"ok": True, "path": path, "steps": steps_log}


_FORBIDDEN_CALL_NAMES = {
    "open",
    "exec",
    "eval",
    "compile",
    "__import__",
    "getattr",
    "setattr",
    "delattr",
    "globals",
    "locals",
    "vars",
    "input",
    "breakpoint",
}


class _SandboxValidator(ast.NodeVisitor):
    def visit_Import(self, node: ast.Import) -> None:
        raise ValueError("Imports are forbidden in run_script sandbox")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        raise ValueError("Imports are forbidden in run_script sandbox")

    def visit_Global(self, node: ast.Global) -> None:
        raise ValueError("global is forbidden in run_script sandbox")

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        raise ValueError("nonlocal is forbidden in run_script sandbox")

    def visit_Delete(self, node: ast.Delete) -> None:
        raise ValueError("del is forbidden in run_script sandbox")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr.startswith("_"):
            raise ValueError(f"Private/dunder attribute access forbidden: {node.attr!r}")
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id.startswith("__") or node.id in _FORBIDDEN_CALL_NAMES:
            raise ValueError(f"Forbidden identifier in run_script sandbox: {node.id!r}")
        self.generic_visit(node)


class _ScopedCuaProxy:
    """Bounded async proxy exposed as `cua` inside `run_script`."""

    _ALLOWED = {
        "list_windows",
        "observe",
        "ground",
        "act",
        "batch_act",
        "run_steps",
        "verify_state",
        "zoom",
        "invoke_menu",
        "browser_open",
        "browser_observe",
        "browser_act",
        "browser_tabs",
        "browser_dialog",
        "set_window_frame",
        "detect_bg_capability",
        "health_report",
    }

    def __init__(self, sdk: Any, max_calls: int) -> None:
        self._sdk = sdk
        self._max_calls = max(1, min(int(max_calls), 200))
        self.calls_made = 0

    def __getattr__(self, name: str) -> Any:
        if name not in self._ALLOWED:
            raise PermissionError(f"cua.{name} is not exposed in run_script")
        target = getattr(self._sdk, name)

        async def _wrapped(*args: Any, **kwargs: Any) -> Any:
            self.calls_made += 1
            if self.calls_made > self._max_calls:
                raise RuntimeError(f"run_script exceeded max_calls={self._max_calls}")
            return await target(*args, **kwargs)

        return _wrapped


class ScriptRunner:
    """AST-audited sandboxed async Python script runner for multi-step loops/branches."""

    def __init__(self, sdk: Any) -> None:
        self.sdk = sdk

    async def run(
        self,
        script: str,
        *,
        max_calls: int = 40,
        timeout_ms: int = 30000,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not script or not script.strip():
            return {"ok": False, "error": "script must be non-empty", "calls_made": 0}

        indented = "\n".join(f"    {line}" for line in script.splitlines())
        wrapped = f"async def __shadow_script_main__(cua):\n{indented}\n"
        try:
            tree = ast.parse(wrapped, mode="exec")
            # Validate body statements (skip synthetic wrapper def name)
            validator = _SandboxValidator()
            for stmt in tree.body[0].body:  # type: ignore[attr-defined]
                validator.visit(stmt)
        except Exception as exc:
            return {
                "ok": False,
                "error_code": "SANDBOX_REJECTED",
                "error": str(exc),
                "calls_made": 0,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        safe_builtins = {
            "len": len,
            "range": range,
            "enumerate": enumerate,
            "zip": zip,
            "min": min,
            "max": max,
            "sum": sum,
            "abs": abs,
            "round": round,
            "str": str,
            "int": int,
            "float": float,
            "bool": bool,
            "list": list,
            "dict": dict,
            "tuple": tuple,
            "set": set,
            "sorted": sorted,
            "any": any,
            "all": all,
            "isinstance": isinstance,
            "None": None,
            "True": True,
            "False": False,
        }
        ns: dict[str, Any] = {"__builtins__": safe_builtins}
        exec(compile(tree, "<shadow_script>", "exec"), ns, ns)  # noqa: S102
        fn = ns["__shadow_script_main__"]
        proxy = _ScopedCuaProxy(self.sdk, max_calls=max_calls)

        try:
            ret = await asyncio.wait_for(fn(proxy), timeout=max(0.1, timeout_ms / 1000.0))
            if hasattr(ret, "model_dump"):
                ret = ret.model_dump()
            return {
                "ok": True,
                "result": ret,
                "calls_made": proxy.calls_made,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        except asyncio.TimeoutError:
            return {
                "ok": False,
                "error_code": "SCRIPT_TIMEOUT",
                "error": f"run_script timed out after {timeout_ms}ms",
                "calls_made": proxy.calls_made,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        except Exception as exc:
            return {
                "ok": False,
                "error_code": "SCRIPT_ERROR",
                "error": f"{type(exc).__name__}: {exc}",
                "calls_made": proxy.calls_made,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
