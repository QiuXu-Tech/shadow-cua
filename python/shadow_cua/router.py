"""4-tier Zero-Interference ActionRouter with closed-loop verification and macro batch execution."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

from shadow_cua.grounding.hybrid import TripleAnchorGrounder
from shadow_cua.grounding.som import render_som
from shadow_cua.native_client import NativeClient, NativeRPCError
from shadow_cua.protocol import (
    ActionResult,
    ActionSpec,
    BackendType,
    BatchActionSpec,
    InterferenceAudit,
    Observation,
    UIElement,
)
from shadow_cua.snapshot_store import SnapshotStore

logger = logging.getLogger("shadow_cua.router")

_UIA_PATTERN_ACTION_MAP: dict[str, tuple[str, tuple[str, ...]]] = {
    "click": ("invoke", ("invoke", "toggle", "selectionitem", "select", "expandcollapse", "expand_collapse")),
    "toggle": ("toggle", ("toggle", "invoke")),
    "select": ("select", ("selectionitem", "select", "value", "expandcollapse", "expand_collapse")),
    "expand": ("expand", ("expandcollapse", "expand_collapse")),
    "collapse": ("collapse", ("expandcollapse", "expand_collapse")),
    "set_value": ("set_value", ("value",)),
    "type_text": ("set_value", ("value",)),
    "scroll": ("scroll", ("scroll",)),
}


def _element_supports_uia_action(el: UIElement, action: str) -> Optional[str]:
    spec = _UIA_PATTERN_ACTION_MAP.get(action)
    if spec is None:
        return None
    uia_action, acceptable_patterns = spec
    avail = {p.lower() for p in el.patterns}
    if not avail:
        return None
    if uia_action == "invoke":
        if "invoke" in avail:
            return "invoke"
        if "toggle" in avail:
            return "toggle"
        if "selectionitem" in avail or "select" in avail:
            return "select"
        if "expandcollapse" in avail or "expand_collapse" in avail:
            return "expand"
        return None
    if uia_action == "toggle":
        return "toggle" if "toggle" in avail else ("invoke" if "invoke" in avail else None)
    if uia_action == "select":
        if "selectionitem" in avail or "select" in avail:
            return "select"
        if "value" in avail:
            return "set_value"
        return None
    if uia_action in ("expand", "collapse"):
        return uia_action if ("expandcollapse" in avail or "expand_collapse" in avail) else None
    if uia_action == "set_value":
        return "set_value" if "value" in avail else None
    if uia_action == "scroll":
        return "scroll" if "scroll" in avail else None
    return None if not any(p in avail for p in acceptable_patterns) else uia_action


def _coerce_elements(raw_list: list[Any]) -> list[UIElement]:
    out: list[UIElement] = []
    for item in raw_list:
        if isinstance(item, UIElement):
            out.append(item)
        elif isinstance(item, dict):
            out.append(UIElement.model_validate(item))
    return out


class ActionRouter:
    """Routes actions through CDP -> UIA native patterns -> Win32 bg_input -> WSL sandbox with zero interference."""

    def __init__(
        self,
        *,
        native_client: Optional[NativeClient] = None,
        cdp_backend: Any = None,
        wsl_backend: Any = None,
        grounder: Optional[TripleAnchorGrounder] = None,
        snapshot_store: Optional[SnapshotStore] = None,
    ) -> None:
        self.native = native_client or NativeClient()
        self.cdp = cdp_backend
        self.wsl = wsl_backend
        self.grounder = grounder or TripleAnchorGrounder()
        self.snapshots = snapshot_store or SnapshotStore()
        self._last_obs: dict[str, Observation] = {}

    def _choose_backend(self, requested: BackendType, *, hwnd: Optional[int] = None, ref_id: Optional[str] = None, url: Optional[str] = None) -> str:
        if requested != "auto":
            return requested
        if url or (ref_id and ref_id.startswith("cdp:")):
            return "cdp"
        if ref_id and ref_id.startswith("wsl:"):
            return "wsl_sandbox"
        if hwnd is not None and hwnd != 0:
            return "uia"
        if self.cdp is not None and getattr(self.cdp, "is_connected", True):
            return "cdp"
        if self.wsl is not None and getattr(self.wsl, "is_running", False):
            return "wsl_sandbox"
        return "uia"

    def _cache_obs(self, obs: Observation) -> Observation:
        key = f"hwnd:{obs.hwnd}" if obs.hwnd else obs.backend
        self._last_obs[key] = obs
        self._last_obs["latest"] = obs
        return obs

    async def observe(
        self,
        *,
        hwnd: Optional[int] = None,
        backend: BackendType = "auto",
        include_image: bool = True,
        include_som: bool = True,
        max_width: int = 1280,
        max_depth: int = 8,
        max_elements: int = 300,
        interactive_only: bool = True,
        image_format: str = "png",
        quality: int = 80,
        prefer_wgc: bool = True,
        timeout_ms: int = 1000,
        query: Optional[str] = None,
        since: Optional[str] = None,
        tree_format: str = "markdown",
        session: str = "default",
        prefer_fast_win32: bool = True,
        use_cache: bool = False,
    ) -> Observation:
        """Capture a unified Observation across native Windows, CDP browser, or WSL2 sandbox."""
        chosen = self._choose_backend(backend, hwnd=hwnd)

        if chosen == "cdp":
            if self.cdp is None:
                raise RuntimeError("CDP backend is not configured")
            obs = await self.cdp.observe(
                include_image=include_image,
                max_width=max_width,
            )
            if isinstance(obs, dict):
                obs = Observation.model_validate(obs)
            raw_els = list(obs.elements)
            total_el_count = len(raw_els)
            if query and query.strip():
                terms = [t.strip().lower() for t in query.split("|") if t.strip()]
                raw_els = [
                    el for el in raw_els
                    if any(
                        t in f"{el.name} {el.role or el.control_type} {el.automation_id} {el.value or ''}".lower()
                        for t in terms
                    )
                ]
            cap_id = None
            if include_image and obs.image_b64:
                cap_id = self.snapshots.register_capture(
                    "cdp:active",
                    scale_x=obs.scale_x,
                    scale_y=obs.scale_y,
                    orig_width=obs.orig_width,
                    orig_height=obs.orig_height,
                )
            snap_info = self.snapshots.record(
                "cdp:active",
                raw_els,
                session=session,
                prefix="p",
                title=obs.title or obs.url or "browser",
                query=query,
                max_elements=max_elements,
                max_depth=max_depth,
                since=since,
                elements_complete=True,
                total_element_count=total_el_count,
                capture_id=cap_id,
                scale_x=obs.scale_x,
                scale_y=obs.scale_y,
            )
            obs.elements = snap_info["elements"]
            obs.snapshot_id = snap_info["snapshot_id"]
            obs.ui_tree_revision = snap_info["ui_tree_revision"]
            obs.capture_id = cap_id
            obs.tree_markdown = snap_info["tree_markdown"]
            obs.metadata = {
                **(obs.metadata or {}),
                "tree_source": (obs.metadata or {}).get("tree_source") or "cdp",
                "tree_format": tree_format,
                "is_diff": snap_info["is_diff"],
                "since_status": snap_info["since_status"],
                "diff_summary": snap_info["diff_summary"],
                "elements_complete": True,
                "total_element_count": total_el_count,
                "returned_element_count": len(raw_els),
                "invalidated_snapshot_ids": snap_info["invalidated_snapshot_ids"],
            }
            if include_som and (not obs.som_manifest or (include_image and not obs.som_image_b64)):
                som = render_som(
                    obs.elements,
                    obs.image_b64 if include_image else None,
                    scale_x=obs.scale_x,
                    scale_y=obs.scale_y,
                    image_format=obs.image_format or image_format,
                )
                obs.elements = som.elements
                obs.som_manifest = som.manifest
                obs.som_image_b64 = som.image_b64
                obs.som_ms = som.som_ms
            return self._cache_obs(obs)

        if chosen == "wsl_sandbox":
            if self.wsl is None:
                raise RuntimeError("WSL sandbox backend is not configured")
            obs = await self.wsl.observe()
            if isinstance(obs, dict):
                obs = Observation.model_validate(obs)
            if include_som and obs.elements:
                som = render_som(
                    obs.elements,
                    obs.image_b64 if include_image else None,
                    scale_x=obs.scale_x,
                    scale_y=obs.scale_y,
                    image_format=obs.image_format or image_format,
                )
                obs.elements = som.elements
                obs.som_manifest = som.manifest
                obs.som_image_b64 = som.som_image_b64
                obs.som_ms = som.som_ms
            return self._cache_obs(obs)

        # Native Windows (uia / bg_input)
        if not hwnd:
            raise ValueError("hwnd is required for native Windows observation")

        tasks: list[Any] = [
            self.native.uia_tree(
                hwnd=hwnd,
                max_depth=max_depth,
                max_elements=max_elements,
                interactive_only=interactive_only,
                timeout_ms=timeout_ms,
                query=query,
                include_observations=True,
                prefer_fast_win32=prefer_fast_win32,
                use_cache=use_cache,
            )
        ]
        if include_image:
            tasks.append(
                self.native.capture_window(
                    hwnd=hwnd,
                    format=image_format,
                    quality=quality,
                    max_width=max_width,
                    prefer_wgc=prefer_wgc,
                )
            )
        results = await asyncio.gather(*tasks)
        tree_res = results[0]
        cap_res = results[1] if include_image else {}

        elements = _coerce_elements(tree_res.get("elements") or [])
        observations = _coerce_elements(tree_res.get("observations") or [])
        scale_x = float(cap_res.get("scale_x", 1.0) or 1.0)
        scale_y = float(cap_res.get("scale_y", 1.0) or 1.0)
        image_b64 = cap_res.get("image_b64") if include_image else None

        target_key = f"hwnd:{hwnd}"
        cap_id = None
        if include_image and image_b64:
            cap_id = self.snapshots.register_capture(
                target_key,
                scale_x=scale_x,
                scale_y=scale_y,
                orig_width=int(cap_res.get("orig_width", 0) or 0),
                orig_height=int(cap_res.get("orig_height", 0) or 0),
            )

        elements_complete = bool(tree_res.get("elements_complete", True))
        truncated = bool(tree_res.get("truncated", False))
        truncation_reason = tree_res.get("truncation_reason")
        total_el_count = int(tree_res.get("total_element_count", len(elements)))

        snap_info = self.snapshots.record(
            target_key,
            elements,
            session=session,
            prefix="s",
            observations=observations,
            query=query,
            max_elements=max_elements,
            max_depth=max_depth,
            since=since,
            elements_complete=elements_complete,
            truncated=truncated,
            truncation_reason=truncation_reason,
            total_element_count=total_el_count,
            capture_id=cap_id,
            scale_x=scale_x,
            scale_y=scale_y,
        )
        elements = snap_info["elements"]

        som_image_b64: Optional[str] = None
        som_manifest = ""
        som_ms = 0.0
        if include_som:
            som = render_som(
                elements,
                image_b64,
                scale_x=scale_x,
                scale_y=scale_y,
                image_format=image_format,
            )
            elements = som.elements
            som_image_b64 = som.image_b64
            som_manifest = som.manifest
            som_ms = som.som_ms

        obs = Observation(
            hwnd=hwnd,
            backend="uia",
            width=int(cap_res.get("width", 0) or 0),
            height=int(cap_res.get("height", 0) or 0),
            orig_width=int(cap_res.get("orig_width", 0) or 0),
            orig_height=int(cap_res.get("orig_height", 0) or 0),
            scale_x=scale_x,
            scale_y=scale_y,
            dpi=int(cap_res.get("dpi", 96) or 96),
            capture_backend=str(cap_res.get("backend", "")),
            frame_hash=str(cap_res.get("frame_hash", "")),
            changed=bool(cap_res.get("changed", True)),
            image_b64=image_b64,
            som_image_b64=som_image_b64,
            image_format=image_format,
            elements=elements,
            som_manifest=som_manifest,
            capture_ms=float(cap_res.get("capture_ms", 0.0) or 0.0),
            tree_ms=float(tree_res.get("tree_ms", 0.0) or 0.0),
            som_ms=som_ms,
            audit=self.native.last_audit,
            snapshot_id=snap_info["snapshot_id"],
            ui_tree_revision=snap_info["ui_tree_revision"],
            capture_id=cap_id,
            tree_markdown=snap_info["tree_markdown"],
            metadata={
                "tree_source": str(tree_res.get("tree_source") or "uia"),
                "tree_format": tree_format,
                "is_diff": snap_info["is_diff"],
                "since_status": snap_info["since_status"],
                "diff_summary": snap_info["diff_summary"],
                "elements_complete": elements_complete,
                "truncated": truncated,
                "truncation_reason": truncation_reason,
                "total_element_count": total_el_count,
                "returned_element_count": len(elements),
                "nodes_visited": int(tree_res.get("nodes_visited", 0)),
                "observations": [o.model_dump() for o in observations],
                "invalidated_snapshot_ids": snap_info["invalidated_snapshot_ids"],
            },
        )
        return self._cache_obs(obs)

    async def act(
        self,
        action: ActionSpec,
        obs: Optional[Observation] = None,
    ) -> ActionResult:
        """Execute a single ActionSpec using the highest zero-interference tier available."""
        t0 = time.perf_counter()

        # Pure wait / screenshot shortcuts
        if action.action == "wait":
            ms = max(0, int(action.wait_ms if action.wait_ms is not None else 200))
            await asyncio.sleep(ms / 1000.0)
            return ActionResult(
                ok=True,
                action="wait",
                backend_used="local",
                verified=True,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                audit=self.native.last_audit,
            )

        if action.action == "screenshot":
            new_obs = await self.observe(
                hwnd=action.hwnd,
                backend=action.backend,
                include_image=True,
                include_som=True,
            )
            return ActionResult(
                ok=True,
                action="screenshot",
                backend_used=new_obs.backend,
                verified=True,
                frame_hash=new_obs.frame_hash,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                audit=new_obs.audit,
                observation=new_obs,
            )

        chosen = self._choose_backend(
            action.backend,
            hwnd=action.hwnd,
            ref_id=action.ref_id,
            url=action.url,
        )

        # Pick cached observation for grounding if caller didn't pass one
        active_obs = obs
        if active_obs is None:
            key = f"hwnd:{action.hwnd}" if action.hwnd else chosen
            active_obs = self._last_obs.get(key) or self._last_obs.get("latest")

        # v2: Optimistic UI tree revision lock & single-use capture_id check
        target_key = f"hwnd:{action.hwnd}" if (chosen != "cdp" and action.hwnd) else "cdp:active"
        if action.ui_tree_revision is not None:
            rev_ok, rev_err = self.snapshots.validate_revision(target_key, action.ui_tree_revision)
            if not rev_ok:
                return ActionResult(
                    ok=False,
                    action=action.action,
                    backend_used=chosen,
                    error=rev_err,
                    error_code="STALE_REVISION",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )

        if action.capture_id is not None:
            cap_ok, cap_err, _cap_rec = self.snapshots.consume_capture(action.capture_id, target_key)
            if not cap_ok:
                return ActionResult(
                    ok=False,
                    action=action.action,
                    backend_used=chosen,
                    error=f"{cap_err}: {action.capture_id}",
                    error_code=cap_err,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )

        # v2: Resolve zoom-image coords back to window-relative coords
        if action.from_zoom and action.x is not None and action.y is not None:
            translated, z_err = self.snapshots.translate_from_zoom(target_key, action.x, action.y)
            if translated is None:
                return ActionResult(
                    ok=False,
                    action=action.action,
                    backend_used=chosen,
                    error=z_err,
                    error_code="ZOOM_CONTEXT_MISSING",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )
            action = action.model_copy(
                update={"x": translated[0], "y": translated[1], "coord_space": "window", "from_zoom": False}
            )

        # v2: Resolve element_token (<snapshot_id>:<index>) with 1-shot stale recovery
        if action.element_token and not action.ref_id:
            el_tok, _recov, tok_err = self.snapshots.resolve_token(
                action.element_token,
                current_elements=active_obs.elements if active_obs else None,
            )
            if el_tok is None:
                return ActionResult(
                    ok=False,
                    action=action.action,
                    backend_used=chosen,
                    error=tok_err,
                    error_code="STALE_TOKEN",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )
            action = action.model_copy(update={"ref_id": el_tok.ref_id})

        # Ground target/som_id if needed
        grounded_el: Optional[UIElement] = None
        if active_obs is not None and (action.ref_id or action.som_id is not None or action.target):
            cand = self.grounder.ground(
                active_obs,
                target=action.target,
                ref_id=action.ref_id,
                som_id=action.som_id,
            )
            if cand is not None:
                grounded_el = cand.element
                if not action.ref_id and cand.ref_id:
                    action = action.model_copy(update={"ref_id": cand.ref_id})
                if action.x is None and action.y is None and cand.window_rel_center is not None:
                    action = action.model_copy(
                        update={
                            "x": cand.window_rel_center[0],
                            "y": cand.window_rel_center[1],
                            "coord_space": "window",
                        }
                    )

        if chosen == "cdp":
            return await self._act_cdp(action, t0)

        if chosen == "wsl_sandbox":
            return await self._act_wsl(action, t0)

        # Native Windows tier: UIA -> bg_input escalation
        return await self._act_native(action, active_obs, grounded_el, t0)

    async def _act_cdp(self, action: ActionSpec, t0: float) -> ActionResult:
        if self.cdp is None:
            return ActionResult(
                ok=False,
                action=action.action,
                backend_used="cdp",
                error="CDP backend is not configured",
                error_code="CDP_UNAVAILABLE",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        try:
            res = await self.cdp.act(action)
            if isinstance(res, dict):
                res = ActionResult.model_validate(res)
            if not res.backend_used:
                res.backend_used = "cdp"
            if res.latency_ms <= 0:
                res.latency_ms = (time.perf_counter() - t0) * 1000.0
            return res
        except Exception as exc:
            return ActionResult(
                ok=False,
                action=action.action,
                backend_used="cdp",
                error=str(exc),
                error_code="CDP_ERROR",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

    async def _act_wsl(self, action: ActionSpec, t0: float) -> ActionResult:
        if self.wsl is None:
            return ActionResult(
                ok=False,
                action=action.action,
                backend_used="wsl_sandbox",
                error="WSL sandbox backend is not configured",
                error_code="WSL_UNAVAILABLE",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        try:
            res = await self.wsl.act(action)
            if isinstance(res, dict):
                res = ActionResult.model_validate(res)
            if not res.backend_used:
                res.backend_used = "wsl_sandbox"
            if res.latency_ms <= 0:
                res.latency_ms = (time.perf_counter() - t0) * 1000.0
            return res
        except Exception as exc:
            return ActionResult(
                ok=False,
                action=action.action,
                backend_used="wsl_sandbox",
                error=str(exc),
                error_code="WSL_ERROR",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

    async def _act_native(
        self,
        action: ActionSpec,
        obs: Optional[Observation],
        grounded_el: Optional[UIElement],
        t0: float,
    ) -> ActionResult:
        if not action.hwnd:
            return ActionResult(
                ok=False,
                action=action.action,
                backend_used="uia",
                error="hwnd is required for native Windows actions",
                error_code="MISSING_HWND",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        hwnd = int(action.hwnd)
        prev_hash = obs.frame_hash if obs and obs.frame_hash else None
        escalations: list[str] = []

        # Attempt Tier 2: UIA native pattern (zero cursor/focus/clipboard touch)
        try_uia = action.backend in ("auto", "uia") and bool(action.ref_id)
        if try_uia and action.backend == "auto" and grounded_el is not None:
            uia_op = _element_supports_uia_action(grounded_el, action.action)
            if uia_op is None:
                try_uia = False
                escalations.append(f"uia_skip:no_pattern_for_{action.action}")
        else:
            uia_op = _UIA_PATTERN_ACTION_MAP.get(action.action, (action.action, ()))[0]

        if try_uia and action.ref_id and uia_op in ("invoke", "set_value", "toggle", "select", "expand", "collapse", "scroll", "range_set"):
            val = action.value if action.value is not None else action.text
            try:
                uia_res = await self.native.uia_act(
                    hwnd=hwnd,
                    ref_id=action.ref_id,
                    action=uia_op,
                    value=val,
                    scroll_amount=action.scroll_amount,
                    scroll_axis=action.scroll_axis,
                    restore_focus_if_stolen=action.restore_focus_if_stolen,
                )
                acted = bool(uia_res.get("acted", False))
                if acted:
                    result = ActionResult(
                        ok=True,
                        action=action.action,
                        backend_used="uia",
                        escalations=escalations,
                        target_ref_id=action.ref_id,
                        target_hwnd=hwnd,
                        pattern_used=uia_res.get("pattern_used"),
                        new_value=uia_res.get("new_value"),
                        new_toggle_state=uia_res.get("new_toggle_state"),
                        verified=True,
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        audit=self.native.last_audit,
                    )
                    if action.verify:
                        result = await self._verify_native(hwnd, action, prev_hash, result)
                    return result
                escalations.append("uia_returned_false->bg_input")
            except NativeRPCError as exc:
                if action.backend == "uia":
                    return ActionResult(
                        ok=False,
                        action=action.action,
                        backend_used="uia",
                        escalations=escalations,
                        target_ref_id=action.ref_id,
                        error=exc.message,
                        error_code=exc.code,
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        audit=exc.audit or self.native.last_audit,
                    )
                escalations.append(f"uia_error({exc.code})->bg_input")

        if action.backend == "uia":
            return ActionResult(
                ok=False,
                action=action.action,
                backend_used="uia",
                escalations=escalations,
                error="UIA action requires a valid ref_id or supported native pattern",
                error_code="UIA_TARGET_REQUIRED",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                audit=self.native.last_audit,
            )

        # Tier 3: Win32 background PostMessage/SendMessageTimeoutW (no focus steal, no cursor move)
        bg_action = action.action
        bg_text = action.text if action.text is not None else action.value
        if bg_action == "set_value":
            bg_action = "set_text"
        elif bg_action in ("toggle", "select", "expand", "collapse"):
            bg_action = "click"
        elif bg_action == "hotkey":
            bg_action = "key"

        try:
            bg_res = await self.native.bg_input(
                hwnd=hwnd,
                action=bg_action,
                x=action.x,
                y=action.y,
                text=bg_text,
                key=action.key,
                modifiers=action.modifiers,
                delta=action.delta,
                coord_space=action.coord_space,
                to_x=action.to_x,
                to_y=action.to_y,
                steps=action.steps,
                step_delay_ms=action.step_delay_ms,
                points=action.points,
                target_class=action.target_class,
                delivery_mode=action.delivery_mode,
                allow_foreground=action.allow_foreground,
                uia_hit_test=action.uia_hit_test,
                force_post_message=action.force_post_message,
            )
            client_xy = bg_res.get("client_xy")
            delivery_used = str(bg_res.get("delivery_used") or "post_message")
            result = ActionResult(
                ok=True,
                action=action.action,
                backend_used="uia" if delivery_used == "uia_hit_test" else "bg_input",
                escalations=escalations,
                target_ref_id=action.ref_id,
                target_hwnd=int(bg_res.get("target_hwnd", hwnd) or hwnd),
                client_xy=(int(client_xy[0]), int(client_xy[1])) if client_xy and len(client_xy) == 2 else None,
                pattern_used=bg_res.get("pattern_used"),
                messages_sent=int(bg_res.get("messages_sent", 0) or 0),
                verified=True,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                audit=self.native.last_audit,
                delivery_used=delivery_used,
                human_preempted=bool(bg_res.get("human_preempted", False)),
            )
            if action.verify:
                result = await self._verify_native(hwnd, action, prev_hash, result)
            return result
        except NativeRPCError as exc:
            return ActionResult(
                ok=False,
                action=action.action,
                backend_used="bg_input",
                escalations=escalations,
                target_ref_id=action.ref_id,
                error=exc.message,
                error_code=exc.code,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                audit=exc.audit or self.native.last_audit,
            )

    async def _verify_native(
        self,
        hwnd: int,
        action: ActionSpec,
        prev_hash: Optional[str],
        result: ActionResult,
    ) -> ActionResult:
        tv = time.perf_counter()
        # Inline UIA assertions first (instant, zero visual wait needed when satisfied)
        if action.expect_value is not None and result.new_value is not None:
            if action.expect_value not in result.new_value:
                result.verified = False
                result.ok = False
                result.error = f"Expected value containing {action.expect_value!r}, got {result.new_value!r}"
        if action.expect_toggle_state is not None and result.new_toggle_state is not None:
            if action.expect_toggle_state.lower() != result.new_toggle_state.lower():
                result.verified = False
                result.ok = False
                result.error = f"Expected toggle_state {action.expect_toggle_state!r}, got {result.new_toggle_state!r}"

        # Visual settle check when hash available or caller requested expect_changed
        should_settle = bool(prev_hash) or action.expect_changed is not None
        if should_settle and not self.native.using_fallback:
            try:
                settle = await self.native.wait_visual_settle(
                    hwnd=hwnd,
                    prev_hash=prev_hash,
                    timeout_ms=max(100, int(action.settle_timeout_ms)),
                    settle_ms=80,
                    poll_ms=25,
                )
                result.settled = bool(settle.get("settled", False))
                result.visual_changed = bool(settle.get("changed", False))
                result.frame_hash = settle.get("frame_hash")
                if action.expect_changed is True and not result.visual_changed:
                    result.verified = False
            except NativeRPCError:
                pass

        result.verify_ms = (time.perf_counter() - tv) * 1000.0
        result.audit = self.native.last_audit or result.audit
        return result

    async def batch_act(
        self,
        batch: BatchActionSpec,
        obs: Optional[Observation] = None,
    ) -> ActionResult:
        """Execute a sequence of actions with inline verification and final assertions."""
        t0 = time.perf_counter()
        results: list[ActionResult] = []
        current_obs = obs
        all_ok = True
        last_error: Optional[str] = None
        last_audit: Optional[InterferenceAudit] = None

        for step_spec in batch.actions:
            spec = step_spec
            if spec.hwnd is None and batch.hwnd is not None:
                spec = spec.model_copy(update={"hwnd": batch.hwnd})
            if spec.backend == "auto" and batch.backend != "auto":
                spec = spec.model_copy(update={"backend": batch.backend})
            if not batch.verify_each:
                spec = spec.model_copy(update={"verify": False})

            res = await self.act(spec, obs=current_obs)
            results.append(res)
            last_audit = res.audit or last_audit
            if not res.ok:
                all_ok = False
                last_error = res.error or f"Batch step {spec.action} failed"
                if batch.stop_on_error:
                    break

        final_obs: Optional[Observation] = None
        if batch.verify_final and (batch.assert_text_present or batch.assert_element_count_min is not None or batch.hwnd):
            try:
                final_obs = await self.observe(
                    hwnd=batch.hwnd,
                    backend=batch.backend,
                    include_image=False,
                    include_som=True,
                )
                if batch.assert_element_count_min is not None and len(final_obs.elements) < batch.assert_element_count_min:
                    all_ok = False
                    last_error = f"Expected >= {batch.assert_element_count_min} elements, got {len(final_obs.elements)}"
                if batch.assert_text_present:
                    needle = batch.assert_text_present.lower()
                    found = any(
                        needle in (el.name or "").lower() or needle in (el.value or "").lower()
                        for el in final_obs.elements
                    )
                    if not found:
                        all_ok = False
                        last_error = f"Assertion failed: text {batch.assert_text_present!r} not found"
            except Exception as exc:
                all_ok = False
                last_error = str(exc)

        return ActionResult(
            ok=all_ok,
            action="batch_act",
            backend_used=batch.backend,
            verified=all_ok,
            error=last_error,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            audit=last_audit,
            observation=final_obs,
            batch_results=results,
        )
