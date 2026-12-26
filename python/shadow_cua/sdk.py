"""Ergonomic async and sync facade for Shadow-CUA.

Manages the full lifecycle of the native zero-interference Windows engine,
direct Chrome/Edge CDP backend, WSL2 isolated desktop sandbox, safety policy,
interrupt controller, action router, grounder, and autonomous agent loop.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from shadow_cua.agent.loop import AutonomousAgent
from shadow_cua.backends.cdp import CdpBrowserBackend
from shadow_cua.backends.wsl_sandbox import WslSandboxBackend
from shadow_cua.backends.wsl_sandbox.manager import DEFAULT_DISTRO
from shadow_cua.grounding.hybrid import QuadAnchorGrounder
from shadow_cua.grounding.som import render_som
from shadow_cua.grounding.visual import (
    find_color_region as _visual_find_color_region,
    find_template as _visual_find_template,
)
from shadow_cua.native_client import NativeClient, win32_audit_snapshot
from shadow_cua.orchestrator import MacroEngine, ParallelOrchestrator, WindowWatcher
from shadow_cua.protocol import (
    ActionResult,
    ActionSpec,
    BackendType,
    BatchActionSpec,
    GroundingCandidate,
    InterferenceAudit,
    Observation,
    SafetyDecision,
    TaskResult,
    UIElement,
    WindowInfo,
)
from shadow_cua.router import ActionRouter
from shadow_cua.recorder import TrajectoryRecorder, find_ffmpeg
from shadow_cua.safety import InterruptController, SafetyPolicy
from shadow_cua.snapshot_store import SnapshotStore
from shadow_cua.steps_engine import ScriptRunner, StepsEngine
from shadow_cua.verifier import VerifyStateReport, verify_state_loop
from shadow_cua.vlm.base import BaseVLMProvider
from shadow_cua.vlm.providers import build_provider

logger = logging.getLogger("shadow_cua.sdk")

# Legacy screenshot+VLM+foreground baseline timings (ms) for HUD comparison telemetry.
LEGACY_BASELINE_MS = {
    "capture": 380.0,
    "tree": 0.0,
    "som": 120.0,
    "ground": 1650.0,
    "act": 220.0,
    "verify": 420.0,
    "total": 2790.0,
}


def _find_native_binary() -> str | None:
    """Locate crates/shadow-native/target/release/shadow-native.exe if present."""
    env_path = os.environ.get("SHADOW_NATIVE_PATH")
    if env_path and Path(env_path).is_file():
        return env_path

    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        repo_root / "crates" / "shadow-native" / "target" / "release" / "shadow-native.exe",
        repo_root / "crates" / "shadow-native" / "target" / "debug" / "shadow-native.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def _to_action_spec(action: ActionSpec | dict[str, Any], hwnd: int | None = None) -> ActionSpec:
    if isinstance(action, ActionSpec):
        if hwnd is not None and action.hwnd is None:
            return action.model_copy(update={"hwnd": hwnd})
        return action

    payload = dict(action)
    if "action" not in payload and "kind" in payload:
        payload["action"] = payload.pop("kind")
    if hwnd is not None and payload.get("hwnd") is None:
        payload["hwnd"] = hwnd
    return ActionSpec.model_validate(payload)


def _to_batch_spec(
    batch: BatchActionSpec | dict[str, Any] | list[ActionSpec | dict[str, Any]],
    *,
    hwnd: int | None = None,
    stop_on_error: bool = True,
) -> BatchActionSpec:
    if isinstance(batch, BatchActionSpec):
        if hwnd is not None and batch.hwnd is None:
            return batch.model_copy(update={"hwnd": hwnd})
        return batch
    if isinstance(batch, list):
        actions = [_to_action_spec(a, hwnd=hwnd) for a in batch]
        return BatchActionSpec(actions=actions, hwnd=hwnd, stop_on_error=stop_on_error)
    payload = dict(batch)
    raw_actions = payload.get("actions") or []
    payload["actions"] = [_to_action_spec(a, hwnd=hwnd or payload.get("hwnd")) for a in raw_actions]
    if hwnd is not None and payload.get("hwnd") is None:
        payload["hwnd"] = hwnd
    return BatchActionSpec.model_validate(payload)


class ShadowCUA:
    """Unified async facade for zero-interference universal computer use."""

    def __init__(
        self,
        *,
        native_exe: str | None = None,
        headless_browser: bool = True,
        wsl_distro: str = DEFAULT_DISTRO,
        vlm_provider: BaseVLMProvider | str | None = None,
        require_approval_for_high_risk: bool = True,
        approval_callback: Callable[[SafetyDecision, ActionSpec], Awaitable[bool]] | None = None,
        on_approval_event: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
        auto_start_native: bool = True,
    ) -> None:
        self.native_exe = native_exe or _find_native_binary()
        self.headless_browser = headless_browser
        self.wsl_distro = wsl_distro
        self.require_approval_for_high_risk = require_approval_for_high_risk
        self.approval_callback = approval_callback
        self._on_approval_event = on_approval_event
        self.auto_start_native = auto_start_native

        self.native = NativeClient(
            exe_path=self.native_exe,
            allow_fallback=True,
        )
        self.cdp = CdpBrowserBackend()
        self.wsl = WslSandboxBackend(distro=self.wsl_distro)
        self.grounder = QuadAnchorGrounder()
        self.safety = SafetyPolicy(
            require_approval_for_high_risk=require_approval_for_high_risk,
            on_approval_event=on_approval_event,
        )
        self.interrupt = InterruptController()
        if isinstance(vlm_provider, BaseVLMProvider):
            self.vlm: BaseVLMProvider = vlm_provider
        else:
            self.vlm = build_provider(vlm_provider or "auto")

        self.router = ActionRouter(
            native_client=self.native,
            cdp_backend=self.cdp,
            wsl_backend=self.wsl,
            grounder=self.grounder,
        )
        self.snapshots: SnapshotStore = self.router.snapshots
        self.steps_engine = StepsEngine(self, self.snapshots)
        self.script_runner = ScriptRunner(self)
        self.recorder = TrajectoryRecorder()
        self.orchestrator = ParallelOrchestrator(self)
        self.watcher = WindowWatcher(self)
        self.macros = MacroEngine(self)
        self.agent = AutonomousAgent(
            self.router,
            provider=self.vlm,
            safety=self.safety,
            interrupts=self.interrupt,
            grounder=self.grounder,
            event_callback=self._emit,
        )

        self._started = False
        self._closed = False
        self._active_hwnd: int | None = None
        self._last_observation: Observation | None = None
        self._last_tree_source: str = ""
        self._last_ocr_ms: float = 0.0
        self._health_cache_ts: float = 0.0
        self._health_cache_val: dict[str, Any] | None = None
        self._health_cache_ttl_s: float = 10.0
        self._health_lock = asyncio.Lock()

        # Telemetry & interference audit tracking
        self._total_actions = 0
        self._interfered_count = 0
        self._focus_steals = 0
        self._clipboard_mutations = 0
        self._cursor_moves = 0
        self._by_backend: dict[str, int] = {}
        self._recent_audits: deque[dict[str, Any]] = deque(maxlen=200)
        self._recent_traces: deque[dict[str, Any]] = deque(maxlen=200)
        self._latency_samples: dict[str, deque[float]] = {
            "capture": deque(maxlen=100),
            "tree": deque(maxlen=100),
            "som": deque(maxlen=100),
            "ground": deque(maxlen=100),
            "act": deque(maxlen=100),
            "verify": deque(maxlen=100),
            "total": deque(maxlen=100),
        }
        self._event_listeners: list[Callable[[dict[str, Any]], Any]] = []

    async def __aenter__(self) -> ShadowCUA:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    def add_event_listener(self, listener: Callable[[dict[str, Any]], Any]) -> None:
        self._event_listeners.append(listener)

    def remove_event_listener(self, listener: Callable[[dict[str, Any]], Any]) -> None:
        if listener in self._event_listeners:
            self._event_listeners.remove(listener)

    async def _emit(self, event: dict[str, Any]) -> None:
        # Mirror observation/action/step telemetry if emitted by AutonomousAgent.
        etype = event.get("type")
        if etype == "step_done" and isinstance(event.get("step_trace"), dict):
            st = event["step_trace"]
            self._record_latency("ground", st.get("ground_ms"))
            self._record_latency("act", st.get("act_ms"))
            self._record_latency("verify", st.get("verify_ms"))
            self._record_latency("total", st.get("total_ms"))
        for listener in list(self._event_listeners):
            try:
                res = listener(event)
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:
                logger.debug("event listener error: %s", exc)

    async def start(self) -> None:
        """Start the native engine client idempotently."""
        if self._started and not self._closed:
            return
        self._closed = False
        if self.auto_start_native and self.native.is_available:
            try:
                await self.native.start()
            except Exception as exc:
                logger.warning("native client start failed (read-only fallback active): %s", exc)
        self._started = True

    async def _ensure_started(self) -> None:
        if not self._started or self._closed:
            await self.start()

    async def close(self) -> None:
        """Cleanly terminate all child processes (agent, CDP browser, WSL, native)."""
        if self._closed:
            return
        self._closed = True

        self.interrupt.abort("ShadowCUA closing")

        # Close backends and native engine cleanly in reverse dependency order.
        for label, obj in (("cdp", self.cdp), ("wsl", self.wsl), ("native", self.native)):
            try:
                await obj.close()
            except Exception as exc:
                logger.debug("error closing %s: %s", label, exc)

        self._started = False

    def _record_latency(self, stage: str, ms: float | None) -> None:
        if ms is None:
            return
        if stage in self._latency_samples and ms >= 0:
            self._latency_samples[stage].append(float(ms))

    def record_audit(
        self,
        audit: InterferenceAudit | dict[str, Any] | None,
        *,
        backend: str = "unknown",
        action_kind: str = "",
        ok: bool = True,
        latency_ms: float = 0.0,
        detail: str = "",
    ) -> InterferenceAudit | None:
        parsed: InterferenceAudit | None = None
        if isinstance(audit, InterferenceAudit):
            parsed = audit
        elif isinstance(audit, dict):
            try:
                parsed = InterferenceAudit.model_validate(audit)
            except Exception:
                parsed = None

        self._total_actions += 1
        self._by_backend[backend] = self._by_backend.get(backend, 0) + 1

        cursor_moved = False
        if parsed is not None:
            if parsed.interfered:
                self._interfered_count += 1
            if parsed.agent_stole_focus:
                self._focus_steals += 1
            if parsed.clipboard_mutated:
                self._clipboard_mutations += 1
            if parsed.cursor_moved:
                cursor_moved = True
                self._cursor_moves += 1
            self._recent_audits.append(
                {
                    "ts": time.time(),
                    "backend": backend,
                    "action": action_kind,
                    "ok": ok,
                    "latency_ms": round(latency_ms, 2),
                    "audit": parsed.model_dump(),
                }
            )

        self._recent_traces.append(
            {
                "ts": time.time(),
                "backend": backend,
                "action": action_kind,
                "ok": ok,
                "latency_ms": round(latency_ms, 2),
                "interfered": bool(parsed.interfered) if parsed else False,
                "cursor_moved": cursor_moved,
                "detail": detail,
            }
        )
        return parsed

    # ------------------------------------------------------------------
    # Native & inspection helpers
    # ------------------------------------------------------------------

    async def ping(self) -> dict[str, Any]:
        await self._ensure_started()
        try:
            res = await self.native.ping()
            return {"ok": True, "using_native_exe": self.native.is_available, **res}
        except Exception as exc:
            return {"ok": False, "using_native_exe": self.native.is_available, "error": str(exc)}

    async def audit_state(self) -> dict[str, Any]:
        await self._ensure_started()
        try:
            return await self.native.audit_state()
        except Exception:
            cursor, fg, clip_seq = win32_audit_snapshot()
            return {"cursor": list(cursor), "foreground_hwnd": fg, "clipboard_seq": clip_seq}

    async def list_windows(self, include_hidden: bool = False) -> list[WindowInfo]:
        await self._ensure_started()
        return await self.native.list_windows(include_hidden=include_hidden)

    async def spawn_background(
        self,
        exe: str,
        args: list[str] | None = None,
        *,
        cwd: str | None = None,
        timeout_ms: int = 5000,
        x: int | None = None,
        y: int | None = None,
        width: int | None = None,
        height: int | None = None,
        send_to_back: bool = True,
    ) -> dict[str, Any]:
        await self._ensure_started()
        res = await self.native.spawn_background(
            exe,
            args=args or [],
            cwd=cwd,
            timeout_ms=timeout_ms,
            x=x,
            y=y,
            width=width,
            height=height,
            send_to_back=send_to_back,
        )
        if isinstance(res, dict) and res.get("hwnd"):
            self._active_hwnd = int(res["hwnd"])
        return res

    # ------------------------------------------------------------------
    # Observation & grounding
    # ------------------------------------------------------------------

    async def observe(
        self,
        hwnd: int | None = None,
        *,
        backend: BackendType = "auto",
        include_som: bool = True,
        include_image: bool = True,
        max_depth: int = 8,
        max_elements: int = 300,
        interactive_only: bool = True,
        prefer_wgc: bool = True,
        image_format: str = "jpeg",
        quality: int = 80,
        max_width: int = 1280,
        timeout_ms: int = 1000,
        query: str | None = None,
        since: str | None = None,
        tree_format: str = "markdown",
        prefer_fast_win32: bool = True,
        use_cache: bool = False,
    ) -> Observation:
        await self._ensure_started()
        target_hwnd = hwnd if hwnd is not None else self._active_hwnd
        if backend != "cdp" and backend != "wsl_sandbox" and target_hwnd is None:
            windows = await self.list_windows()
            if not windows:
                raise RuntimeError("No visible windows found to observe.")
            target_hwnd = windows[0].hwnd
        if target_hwnd is not None:
            self._active_hwnd = int(target_hwnd)

        t0 = time.perf_counter()
        obs = await self.router.observe(
            hwnd=target_hwnd,
            backend=backend,
            include_image=include_image,
            include_som=include_som,
            max_width=max_width,
            max_depth=max_depth,
            max_elements=max_elements,
            interactive_only=interactive_only,
            image_format=image_format,
            quality=quality,
            prefer_wgc=prefer_wgc,
            timeout_ms=timeout_ms,
            query=query,
            since=since,
            tree_format=tree_format,
            prefer_fast_win32=prefer_fast_win32,
            use_cache=use_cache,
        )
        total_ms = (time.perf_counter() - t0) * 1000.0
        self._record_latency("capture", obs.capture_ms)
        self._record_latency("tree", obs.tree_ms)
        self._record_latency("som", obs.som_ms)
        self._record_latency("total", total_ms)
        self._last_observation = obs
        self._last_tree_source = str((obs.metadata or {}).get("tree_source") or obs.backend or "")
        await self._emit({"type": "observation", "observation": obs.model_dump()})
        return obs

    async def ground(
        self,
        target: str,
        observation: Observation | None = None,
        *,
        hwnd: int | None = None,
        use_browser: bool = False,
        som_id: int | None = None,
        ref_id: str | None = None,
        x: float | None = None,
        y: float | None = None,
        top_k: int = 5,
    ) -> list[GroundingCandidate]:
        await self._ensure_started()
        t0 = time.perf_counter()
        obs = observation
        if obs is None:
            if use_browser:
                obs = await self.browser_observe(include_som=False, include_image=False)
            elif hwnd is not None or self._active_hwnd is not None:
                obs = await self.observe(hwnd, include_som=False, include_image=False)
            else:
                obs = self._last_observation
        if obs is None:
            raise RuntimeError("No observation available to ground against.")

        candidates: list[GroundingCandidate] = []
        if som_id is not None or ref_id is not None or (x is not None and y is not None):
            best = self.grounder.ground(
                obs,
                target=target or None,
                ref_id=ref_id,
                som_id=som_id,
                x=x,
                y=y,
            )
            if best is not None:
                candidates.append(best)
        elif target:
            candidates = self.grounder.rank_semantic(obs, target, top_k=top_k)

        self._record_latency("ground", (time.perf_counter() - t0) * 1000.0)
        return candidates

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    async def act(
        self,
        action: ActionSpec | dict[str, Any],
        *,
        hwnd: int | None = None,
        observation: Observation | None = None,
        require_approval: bool | None = None,
    ) -> ActionResult:
        await self._ensure_started()
        spec = _to_action_spec(action, hwnd=hwnd)
        do_approve = (
            self.require_approval_for_high_risk
            if require_approval is None
            else require_approval
        )

        if do_approve:
            decision = self.safety.evaluate(spec)
            if decision.requires_approval:
                if self.approval_callback is not None:
                    approved = await self.approval_callback(decision, spec)
                else:
                    approved = await self.safety.request_approval(decision)
                if not approved:
                    result = ActionResult(
                        ok=False,
                        action=spec.action,
                        backend_used=spec.backend,
                        error="SAFETY_REJECTED_BY_USER",
                        error_code="SAFETY_REJECTED",
                    )
                    self.record_audit(
                        None,
                        backend=spec.backend,
                        action_kind=spec.action,
                        ok=False,
                        latency_ms=0.0,
                        detail="SAFETY_REJECTED_BY_USER",
                    )
                    return result

        t0 = time.perf_counter()
        result = await self.router.act(spec, obs=observation or self._last_observation)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latency_ms = float(result.latency_ms or elapsed_ms)

        self._record_latency("act", latency_ms)
        self._record_latency("verify", result.verify_ms)
        self.record_audit(
            result.audit,
            backend=result.backend_used,
            action_kind=result.action,
            ok=result.ok,
            latency_ms=latency_ms,
            detail=result.error or result.pattern_used or "",
        )
        if self.recorder.get_state().active:
            self.recorder.record_turn(
                action=spec.model_dump(exclude_none=True),
                result=result.model_dump(exclude={"observation"}),
                image_b64=(self._last_observation.image_b64 if self._last_observation else None),
            )
        await self._emit({"type": "action", "result": result.model_dump()})
        return result

    async def batch_act(
        self,
        batch: BatchActionSpec | dict[str, Any] | list[ActionSpec | dict[str, Any]],
        *,
        hwnd: int | None = None,
        stop_on_error: bool = True,
        observation: Observation | None = None,
        require_approval: bool | None = None,
    ) -> ActionResult:
        await self._ensure_started()
        batch_spec = _to_batch_spec(batch, hwnd=hwnd, stop_on_error=stop_on_error)
        do_approve = (
            self.require_approval_for_high_risk
            if require_approval is None
            else require_approval
        )

        if do_approve:
            for item in batch_spec.actions:
                decision = self.safety.evaluate(item)
                if decision.requires_approval:
                    approved = (
                        await self.approval_callback(decision, item)
                        if self.approval_callback is not None
                        else await self.safety.request_approval(decision)
                    )
                    if not approved:
                        return ActionResult(
                            ok=False,
                            action=item.action,
                            backend_used=batch_spec.backend,
                            error="SAFETY_REJECTED_BY_USER",
                            error_code="SAFETY_REJECTED",
                        )

        t0 = time.perf_counter()
        res = await self.router.batch_act(batch_spec, obs=observation or self._last_observation)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        sub_results = res.batch_results or [res]
        for r in sub_results:
            self.record_audit(
                r.audit,
                backend=r.backend_used,
                action_kind=r.action,
                ok=r.ok,
                latency_ms=float(r.latency_ms or (elapsed_ms / max(len(sub_results), 1))),
                detail=r.error or r.pattern_used or "",
            )
        await self._emit({"type": "action", "result": res.model_dump()})
        return res

    # ------------------------------------------------------------------
    # Direct CDP browser backend
    # ------------------------------------------------------------------

    async def browser_open(
        self,
        url: str = "about:blank",
        *,
        headless: bool | None = None,
        width: int = 1280,
        height: int = 800,
        attach_url: str | None = None,
    ) -> dict[str, Any]:
        await self._ensure_started()
        if attach_url:
            res = await self.cdp.attach(attach_url)
            if url and url != "about:blank":
                await self.cdp.navigate(url)
            return {"ok": True, "attached": True, "url": self.cdp.last_url or url, **(res if isinstance(res, dict) else {})}

        if not self.cdp.is_running:
            res = await self.cdp.launch_isolated(
                url=url,
                width=width,
                height=height,
                headless=self.headless_browser if headless is None else headless,
            )
            return {"ok": True, "url": self.cdp.last_url or url, "pid": self.cdp.browser_pid, "port": self.cdp.debug_port, **(res if isinstance(res, dict) else {})}

        if url and url != "about:blank":
            await self.cdp.navigate(url)
        return {"ok": True, "url": self.cdp.last_url or url, "pid": self.cdp.browser_pid, "port": self.cdp.debug_port}

    async def browser_observe(
        self,
        *,
        include_som: bool = True,
        include_image: bool = True,
        max_elements: int = 200,
        include_ax: bool = False,
        prefer_hot_frame: bool = True,
        image_format: str = "jpeg",
        quality: int = 80,
        since: str | None = None,
        query: str | None = None,
        tree_format: str = "markdown",
    ) -> Observation:
        await self._ensure_started()
        t0 = time.perf_counter()
        obs = await self.cdp.observe(
            max_elements=max_elements,
            include_screenshot=include_image,
            include_ax=include_ax,
            prefer_hot_frame=prefer_hot_frame,
            image_format=image_format,
            quality=quality,
        )
        raw_els = list(obs.elements)
        total_count = len(raw_els)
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
            prefix="p",
            title=obs.title or obs.url or "browser",
            query=query,
            max_elements=max_elements,
            since=since,
            elements_complete=True,
            total_element_count=total_count,
            capture_id=cap_id,
            scale_x=obs.scale_x,
            scale_y=obs.scale_y,
        )
        obs = obs.model_copy(
            update={
                "elements": snap_info["elements"],
                "snapshot_id": snap_info["snapshot_id"],
                "ui_tree_revision": snap_info["ui_tree_revision"],
                "capture_id": cap_id,
                "tree_markdown": snap_info["tree_markdown"],
                "metadata": {
                    **(obs.metadata or {}),
                    "tree_format": tree_format,
                    "is_diff": snap_info["is_diff"],
                    "since_status": snap_info["since_status"],
                    "diff_summary": snap_info["diff_summary"],
                    "elements_complete": True,
                    "total_element_count": total_count,
                    "returned_element_count": len(raw_els),
                },
            }
        )
        if include_som and obs.elements:
            som_res = render_som(
                obs.elements,
                image_b64=obs.image_b64 if include_image else None,
                scale_x=obs.scale_x,
                scale_y=obs.scale_y,
                image_format=obs.image_format or image_format,
            )
            obs = obs.model_copy(
                update={
                    "elements": som_res.elements,
                    "som_image_b64": som_res.image_b64,
                    "som_manifest": som_res.manifest,
                    "som_ms": som_res.som_ms,
                }
            )
            self._record_latency("som", som_res.som_ms)

        total_ms = (time.perf_counter() - t0) * 1000.0
        self._record_latency("capture", obs.capture_ms)
        self._record_latency("tree", obs.tree_ms)
        self._record_latency("total", total_ms)
        self._last_observation = obs
        await self._emit({"type": "observation", "observation": obs.model_dump()})
        return obs

    async def browser_act(
        self,
        action: ActionSpec | dict[str, Any],
        *,
        settle_timeout_ms: int = 1200,
    ) -> ActionResult:
        await self._ensure_started()
        spec = _to_action_spec(action)
        if spec.backend == "auto":
            spec = spec.model_copy(update={"backend": "cdp"})

        t0 = time.perf_counter()
        res = await self.cdp.act(spec, settle_timeout_ms=settle_timeout_ms)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latency_ms = float(res.latency_ms or elapsed_ms)
        self._record_latency("act", latency_ms)
        self._record_latency("verify", res.verify_ms)
        self.record_audit(
            res.audit,
            backend="cdp",
            action_kind=res.action,
            ok=res.ok,
            latency_ms=latency_ms,
            detail=res.error or "",
        )
        await self._emit({"type": "action", "result": res.model_dump()})
        return res

    # ------------------------------------------------------------------
    # WSL2 isolated sandbox
    # ------------------------------------------------------------------

    async def sandbox_doctor(self, distro: str | None = None) -> dict[str, Any]:
        backend = self.wsl if (distro is None or distro == self.wsl_distro) else WslSandboxBackend(distro=distro)
        res = await backend.doctor()
        return res if isinstance(res, dict) else {"result": res}

    # ------------------------------------------------------------------
    # v2 Capabilities (parity + superiority over cua-driver)
    # ------------------------------------------------------------------

    async def health_report(self, *, force_refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if (
            not force_refresh
            and self._health_cache_val is not None
            and (now - self._health_cache_ts) < self._health_cache_ttl_s
        ):
            return {
                **self._health_cache_val,
                "browser_connected": self.cdp.is_running,
                "zero_interference": self.interference_summary()["zero_interference"],
                "cached": True,
            }

        async with self._health_lock:
            now = time.monotonic()
            if (
                not force_refresh
                and self._health_cache_val is not None
                and (now - self._health_cache_ts) < self._health_cache_ttl_s
            ):
                return {
                    **self._health_cache_val,
                    "browser_connected": self.cdp.is_running,
                    "zero_interference": self.interference_summary()["zero_interference"],
                    "cached": True,
                }

            await self._ensure_started()
            t0 = time.perf_counter()
            from shadow_cua.backends.cdp.manager import discover_browser

            async def _probe_native() -> tuple[dict[str, Any], float]:
                nt0 = time.perf_counter()
                res = await self.ping()
                return res, round((time.perf_counter() - nt0) * 1000.0, 2)

            native_res, screen_res, wsl_res, browser_res, ffmpeg_res = await asyncio.gather(
                _probe_native(),
                self.native.get_screen_size(),
                self.sandbox_doctor(),
                asyncio.to_thread(discover_browser),
                asyncio.to_thread(find_ffmpeg),
                return_exceptions=True,
            )

            if isinstance(native_res, Exception):
                ping: dict[str, Any] = {"ok": False, "error": str(native_res)}
                ping_ms = 0.0
            else:
                ping, ping_ms = native_res

            screen: dict[str, Any] = {} if isinstance(screen_res, Exception) else dict(screen_res or {})
            wsl: dict[str, Any] = {} if isinstance(wsl_res, Exception) else dict(wsl_res or {})
            browser = None if isinstance(browser_res, Exception) else browser_res
            ffmpeg_path = None if isinstance(ffmpeg_res, Exception) else ffmpeg_res
            probe_ms = round((time.perf_counter() - t0) * 1000.0, 2)

            report = {
                "ok": bool(ping.get("ok")),
                "version": "2.0.0",
                "apex_version": "3.0.0",
                "native_version": ping.get("version"),
                "native_ping_ms": ping_ms,
                "probe_ms": probe_ms,
                "dpi_aware": ping.get("dpi_aware"),
                "wgc_available": ping.get("wgc_available"),
                "uia_ready": ping.get("uia_ready"),
                "screen": screen,
                "browser_binary": browser,
                "browser_connected": self.cdp.is_running,
                "wsl_sandbox": {
                    "distro": wsl.get("distro"),
                    "ready": wsl.get("ready"),
                    "missing": wsl.get("missing", []),
                },
                "ffmpeg_path": ffmpeg_path,
                "zero_interference": self.interference_summary()["zero_interference"],
                "cached": False,
            }
            self._health_cache_val = dict(report)
            self._health_cache_ts = time.monotonic()
            return report

    async def launch_app(self, exe: str, args: list[str] | None = None, **kwargs: Any) -> dict[str, Any]:
        await self._ensure_started()
        res = await self.native.launch_app(exe, args=args, **kwargs)
        if res.get("hwnd"):
            self._active_hwnd = int(res["hwnd"])
        return res

    async def kill_app(self, *, pid: int | None = None, hwnd: int | None = None, force: bool = False) -> dict[str, Any]:
        await self._ensure_started()
        return await self.native.kill_app(pid=pid, hwnd=hwnd, force=force)

    async def set_window_frame(
        self,
        hwnd: int,
        *,
        x: int | None = None,
        y: int | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> dict[str, Any]:
        await self._ensure_started()
        return await self.native.set_window_frame(hwnd, x=x, y=y, width=width, height=height)

    async def get_screen_size(self) -> dict[str, Any]:
        await self._ensure_started()
        return await self.native.get_screen_size()

    async def capture_desktop(self, *, format: str = "png", quality: int = 80, max_width: int = 1920) -> dict[str, Any]:
        await self._ensure_started()
        return await self.native.capture_desktop(format=format, quality=quality, max_width=max_width)

    async def debug_window_info(self, *, hwnd: int | None = None, pid: int | None = None) -> dict[str, Any]:
        await self._ensure_started()
        return await self.native.debug_window_info(hwnd=hwnd, pid=pid)

    async def detect_bg_capability(
        self,
        hwnd: int,
        *,
        x: int | None = None,
        y: int | None = None,
        coord_space: str = "window",
    ) -> dict[str, Any]:
        await self._ensure_started()
        return await self.native.detect_bg_capability(hwnd, x=x, y=y, coord_space=coord_space)

    async def zoom(
        self,
        hwnd: int,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        padding: float = 0.20,
        format: str = "png",
        quality: int = 90,
    ) -> dict[str, Any]:
        await self._ensure_started()
        # Convert from last scaled screenshot coords to original pixel space if an observation exists
        sx, sy = 1.0, 1.0
        if self._last_observation and self._last_observation.hwnd == hwnd:
            sx = float(self._last_observation.scale_x or 1.0)
            sy = float(self._last_observation.scale_y or 1.0)
        res = await self.native.zoom_region(
            hwnd=hwnd,
            x1=int(round(x1 * sx)),
            y1=int(round(y1 * sy)),
            x2=int(round(x2 * sx)),
            y2=int(round(y2 * sy)),
            padding=padding,
            format=format,
            quality=quality,
        )
        crop = tuple(int(v) for v in res["crop_rect_orig"])
        self.snapshots.set_zoom_context(
            f"hwnd:{hwnd}",
            crop_rect_orig=(crop[0], crop[1], crop[2], crop[3]),
            width=int(res["width"]),
            height=int(res["height"]),
            orig_width=int(res["orig_width"]),
            orig_height=int(res["orig_height"]),
        )
        return res

    async def run_steps(
        self,
        steps: list[dict[str, Any]],
        **kwargs: Any,
    ) -> dict[str, Any]:
        await self._ensure_started()
        return await self.steps_engine.run_steps(steps, **kwargs)

    async def verify_state(
        self,
        hwnd: int | None,
        expect: list[dict[str, Any]],
        *,
        backend: BackendType = "auto",
        timeout_ms: int = 5000,
        stable_samples: int = 2,
        include_screenshot: bool = False,
    ) -> VerifyStateReport:
        await self._ensure_started()

        async def _obs_cb():
            if backend == "cdp" or (not hwnd and self.cdp.is_running):
                o = await self.browser_observe(include_image=include_screenshot, include_som=False)
                return o, None, True
            if not hwnd:
                raise ValueError("hwnd required for native verify_state")
            o = await self.observe(hwnd, include_image=include_screenshot, include_som=False, tree_format="markdown")
            rect = None
            try:
                wins = await self.list_windows()
                w = next((item for item in wins if item.hwnd == hwnd), None)
                rect = w.rect if w else None
            except Exception:
                pass
            complete = bool((o.metadata or {}).get("elements_complete", True))
            return o, rect, complete

        return await verify_state_loop(
            _obs_cb,
            expect,
            timeout_ms=timeout_ms,
            stable_samples=stable_samples,
            poll_ms=120,
        )

    async def invoke_menu(self, hwnd: int, path: list[str]) -> dict[str, Any]:
        await self._ensure_started()
        return await self.steps_engine.invoke_menu(hwnd, path)

    async def run_script(self, script: str, *, max_calls: int = 40, timeout_ms: int = 30000) -> dict[str, Any]:
        await self._ensure_started()
        return await self.script_runner.run(script, max_calls=max_calls, timeout_ms=timeout_ms)

    async def clipboard_read(self, *, include_text: bool = False) -> dict[str, Any]:
        await self._ensure_started()
        return await self.native.clipboard_read(include_text=include_text)

    async def clipboard_write(self, text: str) -> dict[str, Any]:
        await self._ensure_started()
        return await self.native.clipboard_write(text)

    def start_recording(self, output_dir: str, *, redact_values: bool = True, record_video: bool = False) -> dict[str, Any]:
        return self.recorder.start(output_dir, redact_values=redact_values, record_video=record_video).model_dump()

    def stop_recording(self) -> dict[str, Any]:
        return self.recorder.stop().model_dump()

    def get_recording_state(self) -> dict[str, Any]:
        return self.recorder.get_state().model_dump()

    async def browser_prepare(self, **kwargs: Any) -> dict[str, Any]:
        await self._ensure_started()
        return await self.cdp.browser_prepare(**kwargs)

    async def browser_tabs(self, action: str = "list", *, url: str = "about:blank", tab_id: str | None = None) -> dict[str, Any]:
        await self._ensure_started()
        a = action.strip().lower()
        if a == "list":
            tabs = await self.cdp.list_tabs()
            return {"ok": True, "tabs": tabs, "count": len(tabs)}
        if a == "new":
            return await self.cdp.new_tab(url=url)
        if a == "switch" and tab_id:
            return await self.cdp.switch_tab(tab_id)
        if a == "close" and tab_id:
            return await self.cdp.close_tab(tab_id)
        return {"ok": False, "error": f"Invalid browser_tabs action={action!r} tab_id={tab_id!r}"}

    async def browser_dialog(self, action: str = "inspect", *, prompt_text: str | None = None) -> dict[str, Any]:
        await self._ensure_started()
        return await self.cdp.browser_dialog(action, prompt_text=prompt_text)

    async def browser_set_input_files(self, ref_id: str, files: list[str]) -> dict[str, Any]:
        await self._ensure_started()
        return await self.cdp.browser_set_input_files(ref_id, files)

    async def browser_download(self, ref_id: str, destination_root: str, *, timeout_s: float = 15.0) -> dict[str, Any]:
        await self._ensure_started()
        return await self.cdp.browser_download(ref_id, destination_root, timeout_s=timeout_s)

    async def browser_motion_policy(self, mode: str = "reduce") -> dict[str, Any]:
        await self._ensure_started()
        return await self.cdp.browser_motion_policy(mode)

    # ------------------------------------------------------------------
    # v3 Apex Capabilities (OCR, visual grounding, orchestration, CDP+)
    # ------------------------------------------------------------------

    async def _resolve_native_hwnd(self, hwnd: int | None) -> int:
        target_hwnd = hwnd if hwnd is not None else self._active_hwnd
        if target_hwnd is None:
            windows = await self.list_windows()
            if not windows:
                raise RuntimeError("No visible windows found.")
            target_hwnd = windows[0].hwnd
        target_hwnd = int(target_hwnd)
        if hwnd is not None or self._active_hwnd is None:
            self._active_hwnd = target_hwnd
        return target_hwnd

    async def _capture_frame_b64(
        self,
        *,
        hwnd: int | None = None,
        backend: BackendType = "auto",
        image_format: str = "png",
    ) -> tuple[str | None, int | None, str, float, float]:
        use_cdp = backend == "cdp" or (backend == "auto" and hwnd is None and self.cdp.is_running)
        if use_cdp:
            obs = await self.browser_observe(
                include_som=False,
                include_image=True,
                image_format=image_format,
            )
            return obs.image_b64, None, "cdp", float(obs.scale_x or 1.0), float(obs.scale_y or 1.0)
        target_hwnd = await self._resolve_native_hwnd(hwnd)
        cap = await self.native.capture_window(
            target_hwnd,
            format=image_format,
            quality=95,
            max_width=1280,
            prefer_wgc=True,
        )
        return (
            cap.get("image_b64"),
            target_hwnd,
            str(cap.get("backend") or "uia"),
            float(cap.get("scale_x", 1.0) or 1.0),
            float(cap.get("scale_y", 1.0) or 1.0),
        )

    async def ocr_window(
        self,
        hwnd: int | None = None,
        *,
        region: list[int] | tuple[int, int, int, int] | None = None,
        lang: str = "auto",
        prefer_wgc: bool = True,
    ) -> dict[str, Any]:
        await self._ensure_started()
        target_hwnd = await self._resolve_native_hwnd(hwnd)
        res = await self.native.ocr_window(
            target_hwnd,
            region=region,
            lang=lang,
            prefer_wgc=prefer_wgc,
        )
        self._last_ocr_ms = float(res.get("ocr_ms", 0.0) or 0.0)
        return res

    async def click_text(
        self,
        text: str,
        *,
        hwnd: int | None = None,
        backend: BackendType = "auto",
        lang: str = "auto",
        region: list[int] | tuple[int, int, int, int] | None = None,
        delivery_mode: str = "background",
        allow_foreground: bool = False,
        min_score: float = 0.55,
    ) -> dict[str, Any]:
        await self._ensure_started()
        use_cdp = backend == "cdp" or (backend == "auto" and hwnd is None and self.cdp.is_running)
        if use_cdp:
            obs = await self.browser_observe(include_som=False, include_image=False)
            ocr_items: list[dict[str, Any]] = []
            for el in obs.elements:
                label = el.name or el.value or ""
                if not label.strip():
                    continue
                ocr_items.append(
                    {
                        "text": label,
                        "rect": list(el.rect),
                        "window_rel_rect": list(el.window_rel_rect),
                    }
                )
            ocr_ms = round(float(obs.tree_ms or 0.0), 2)
            target_hwnd: int | None = None
        else:
            target_hwnd = await self._resolve_native_hwnd(hwnd)
            ocr_res = await self.ocr_window(target_hwnd, region=region, lang=lang)
            ocr_items = list(ocr_res.get("lines") or ocr_res.get("words") or [])
            ocr_ms = float(ocr_res.get("ocr_ms", 0.0) or 0.0)

        ranked = self.grounder.rank_ocr(ocr_items, text, top_k=5)
        best = ranked[0] if ranked else None
        if best is None or best.score < min_score:
            return {
                "ok": False,
                "error_code": "TEXT_NOT_FOUND",
                "error": f"Text {text!r} not found (min_score={min_score})",
                "match": best.model_dump() if best is not None else None,
                "action_result": None,
                "ocr_ms": ocr_ms,
            }

        pt = best.window_rel_center or best.center
        if pt is None:
            return {
                "ok": False,
                "error_code": "TEXT_NOT_FOUND",
                "error": f"Matched text {text!r} lacked coordinates",
                "match": best.model_dump(),
                "action_result": None,
                "ocr_ms": ocr_ms,
            }

        action_res = await self.act(
            {
                "action": "click",
                "backend": "cdp" if use_cdp else backend,
                "hwnd": target_hwnd,
                "x": int(pt[0]),
                "y": int(pt[1]),
                "coord_space": "window",
                "delivery_mode": delivery_mode,
                "allow_foreground": allow_foreground,
            }
        )
        return {
            "ok": bool(action_res.ok),
            "match": best.model_dump(),
            "action_result": action_res.model_dump(),
            "ocr_ms": ocr_ms,
        }

    async def find_template(
        self,
        template_b64: str,
        *,
        hwnd: int | None = None,
        backend: BackendType = "auto",
        threshold: float = 0.80,
        scales: tuple[float, ...] | list[float] = (1.0, 0.85, 1.15),
        max_matches: int = 5,
    ) -> dict[str, Any]:
        await self._ensure_started()
        t0 = time.perf_counter()
        img_b64, target_hwnd, used_backend, sx, sy = await self._capture_frame_b64(
            hwnd=hwnd,
            backend=backend,
            image_format="png",
        )
        if not img_b64:
            return {
                "ok": False,
                "error": "Failed to capture frame for template matching",
                "matches": [],
                "count": 0,
                "hwnd": target_hwnd,
                "backend": used_backend,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        matches = await asyncio.to_thread(
            _visual_find_template,
            img_b64,
            template_b64,
            threshold=threshold,
            scales=tuple(float(s) for s in scales),
            max_matches=max_matches,
        )
        return {
            "ok": True,
            "matches": matches,
            "count": len(matches),
            "hwnd": target_hwnd,
            "backend": used_backend,
            "scale_x": sx,
            "scale_y": sy,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    async def find_color_region(
        self,
        rgb: tuple[int, int, int] | list[int],
        *,
        hwnd: int | None = None,
        backend: BackendType = "auto",
        tolerance: int = 20,
        min_pixels: int = 25,
        max_regions: int = 10,
    ) -> dict[str, Any]:
        await self._ensure_started()
        if len(rgb) != 3:
            raise ValueError("rgb must be a 3-element [r, g, b] sequence")
        t0 = time.perf_counter()
        img_b64, target_hwnd, used_backend, sx, sy = await self._capture_frame_b64(
            hwnd=hwnd,
            backend=backend,
            image_format="png",
        )
        if not img_b64:
            return {
                "ok": False,
                "error": "Failed to capture frame for color region search",
                "regions": [],
                "count": 0,
                "hwnd": target_hwnd,
                "backend": used_backend,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        color = (int(rgb[0]), int(rgb[1]), int(rgb[2]))
        regions = await asyncio.to_thread(
            _visual_find_color_region,
            img_b64,
            color,
            tolerance=tolerance,
            min_pixels=min_pixels,
            max_regions=max_regions,
        )
        return {
            "ok": True,
            "regions": regions,
            "count": len(regions),
            "hwnd": target_hwnd,
            "backend": used_backend,
            "scale_x": sx,
            "scale_y": sy,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    async def parallel_steps(
        self,
        jobs: list[dict[str, Any]],
        *,
        max_concurrency: int = 6,
    ) -> dict[str, Any]:
        await self._ensure_started()
        return await self.orchestrator.run_parallel(jobs, max_concurrency=max_concurrency)

    async def watch_changes(
        self,
        *,
        hwnd: int | None = None,
        backend: BackendType = "auto",
        watch_visual: bool = True,
        watch_text: str | None = None,
        watch_gone: bool = False,
        timeout_ms: int = 5000,
        poll_ms: int = 25,
    ) -> dict[str, Any]:
        await self._ensure_started()
        return await self.watcher.watch_changes(
            hwnd=hwnd,
            backend=backend,
            watch_visual=watch_visual,
            watch_text=watch_text,
            watch_gone=watch_gone,
            timeout_ms=timeout_ms,
            poll_ms=poll_ms,
        )

    def compile_macro(
        self,
        name: str,
        steps_or_recording: list[dict[str, Any]] | dict[str, Any],
        *,
        params: list[str] | None = None,
    ) -> dict[str, Any]:
        return self.macros.compile_macro(name, steps_or_recording, params=params)

    async def replay_macro(
        self,
        macro: dict[str, Any],
        *,
        hwnd: int | None = None,
        backend: BackendType = "auto",
        params: dict[str, Any] | None = None,
        self_heal: bool = True,
    ) -> dict[str, Any]:
        await self._ensure_started()
        return await self.macros.replay_macro(
            macro,
            hwnd=hwnd,
            backend=backend,
            params=params,
            self_heal=self_heal,
        )

    async def browser_console_log(
        self,
        *,
        clear: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        await self._ensure_started()
        logs = await self.cdp.get_console_logs(clear=clear, limit=limit)
        return {"ok": True, "logs": logs, "count": len(logs)}

    async def browser_network_log(
        self,
        *,
        clear: bool = False,
        limit: int = 50,
        url_contains: str | None = None,
    ) -> dict[str, Any]:
        await self._ensure_started()
        logs = await self.cdp.get_network_logs(clear=clear, limit=limit, url_contains=url_contains)
        return {"ok": True, "logs": logs, "count": len(logs)}

    async def browser_storage_state(
        self,
        *,
        state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        await self._ensure_started()
        if state is None:
            exported = await self.cdp.export_storage_state()
            return {"ok": True, "mode": "export", **exported}
        imported = await self.cdp.import_storage_state(state)
        return {"ok": True, "mode": "import", **imported}

    async def browser_pdf(
        self,
        *,
        landscape: bool = False,
        print_background: bool = True,
    ) -> dict[str, Any]:
        await self._ensure_started()
        res = await self.cdp.export_pdf(landscape=landscape, print_background=print_background)
        return {"ok": True, **res}

    # ------------------------------------------------------------------
    # Autonomous agent loop
    # ------------------------------------------------------------------

    async def run_task(
        self,
        goal: str,
        *,
        hwnd: int | None = None,
        backend: BackendType = "auto",
        max_steps: int = 20,
        include_image: bool = True,
        include_som: bool = True,
        on_event: Callable[[dict[str, Any]], Any] | None = None,
    ) -> TaskResult:
        await self._ensure_started()
        if on_event is not None:
            self.add_event_listener(on_event)
        try:
            task_res = await self.agent.run(
                goal,
                hwnd=hwnd if hwnd is not None else self._active_hwnd,
                backend=backend,
                max_steps=max_steps,
                include_image=include_image,
                include_som=include_som,
            )
            # Fold step-level audits into SDK telemetry summary.
            for st in task_res.steps:
                if st.result is not None:
                    self.record_audit(
                        st.result.audit,
                        backend=st.result.backend_used,
                        action_kind=st.result.action,
                        ok=st.result.ok,
                        latency_ms=st.result.latency_ms,
                        detail=st.result.error or st.instruction,
                    )
            await self._emit({"type": "task_done", "result": task_res.model_dump()})
            return task_res
        finally:
            if on_event is not None:
                self.remove_event_listener(on_event)

    # ------------------------------------------------------------------
    # Sentinel & HUD telemetry
    # ------------------------------------------------------------------

    def latency_summary(self) -> dict[str, Any]:
        """Return per-stage p50/mean/latest ms alongside legacy CUA baseline."""
        stages: dict[str, dict[str, float]] = {}
        for name, samples in self._latency_samples.items():
            if samples:
                ordered = sorted(samples)
                p50 = ordered[len(ordered) // 2]
                mean = sum(ordered) / len(ordered)
                latest = samples[-1]
            else:
                p50 = mean = latest = 0.0
            stages[name] = {
                "latest_ms": round(latest, 2),
                "p50_ms": round(p50, 2),
                "mean_ms": round(mean, 2),
                "baseline_ms": LEGACY_BASELINE_MS.get(name, 0.0),
                "samples": len(samples),
            }
        return {"stages": stages, "baseline": LEGACY_BASELINE_MS}

    def interference_summary(self) -> dict[str, Any]:
        """Summarize zero-interference metrics across all executed actions."""
        return {
            "total_actions": self._total_actions,
            "interfered_count": self._interfered_count,
            "focus_steals": self._focus_steals,
            "clipboard_mutations": self._clipboard_mutations,
            "cursor_moves_observed": self._cursor_moves,
            "zero_interference": (
                self._focus_steals == 0 and self._clipboard_mutations == 0
            ),
            "by_backend": dict(self._by_backend),
            "recent_audits": list(self._recent_audits)[-20:],
            "recent_traces": list(self._recent_traces)[-30:],
        }


class ShadowCUASync:
    """Thread-safe synchronous wrapper around `ShadowCUA`."""

    def __init__(self, **kwargs: Any) -> None:
        self._cua = ShadowCUA(**kwargs)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever,
            name="shadow-cua-sync-loop",
            daemon=True,
        )
        self._thread.start()
        self._run(self._cua.start())

    def _run(self, coro: Awaitable[Any]) -> Any:
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result()

    def __enter__(self) -> ShadowCUASync:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        try:
            self._run(self._cua.close())
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=3.0)

    def ping(self) -> dict[str, Any]:
        return self._run(self._cua.ping())

    def list_windows(self, include_hidden: bool = False) -> list[WindowInfo]:
        return self._run(self._cua.list_windows(include_hidden=include_hidden))

    def spawn_background(self, exe: str, args: list[str] | None = None, **kwargs: Any) -> dict[str, Any]:
        return self._run(self._cua.spawn_background(exe, args=args, **kwargs))

    def observe(self, hwnd: int | None = None, **kwargs: Any) -> Observation:
        return self._run(self._cua.observe(hwnd, **kwargs))

    def ground(self, target: str, observation: Observation | None = None, **kwargs: Any) -> list[GroundingCandidate]:
        return self._run(self._cua.ground(target, observation=observation, **kwargs))

    def act(self, action: ActionSpec | dict[str, Any], **kwargs: Any) -> ActionResult:
        return self._run(self._cua.act(action, **kwargs))

    def batch_act(self, batch: BatchActionSpec | dict[str, Any] | list[Any], **kwargs: Any) -> ActionResult:
        return self._run(self._cua.batch_act(batch, **kwargs))

    def browser_open(self, url: str = "about:blank", **kwargs: Any) -> dict[str, Any]:
        return self._run(self._cua.browser_open(url, **kwargs))

    def browser_observe(self, **kwargs: Any) -> Observation:
        return self._run(self._cua.browser_observe(**kwargs))

    def browser_act(self, action: ActionSpec | dict[str, Any]) -> ActionResult:
        return self._run(self._cua.browser_act(action))

    def sandbox_doctor(self, distro: str | None = None) -> dict[str, Any]:
        return self._run(self._cua.sandbox_doctor(distro=distro))

    def run_task(self, goal: str, **kwargs: Any) -> TaskResult:
        return self._run(self._cua.run_task(goal, **kwargs))

    def interference_summary(self) -> dict[str, Any]:
        return self._cua.interference_summary()

    def health_report(self, *, force_refresh: bool = False) -> dict[str, Any]:
        return self._run(self._cua.health_report(force_refresh=force_refresh))

    def ocr_window(
        self,
        hwnd: int | None = None,
        *,
        region: list[int] | tuple[int, int, int, int] | None = None,
        lang: str = "auto",
        prefer_wgc: bool = True,
    ) -> dict[str, Any]:
        return self._run(
            self._cua.ocr_window(hwnd, region=region, lang=lang, prefer_wgc=prefer_wgc)
        )

    def click_text(
        self,
        text: str,
        *,
        hwnd: int | None = None,
        backend: BackendType = "auto",
        lang: str = "auto",
        region: list[int] | tuple[int, int, int, int] | None = None,
        delivery_mode: str = "background",
        allow_foreground: bool = False,
        min_score: float = 0.55,
    ) -> dict[str, Any]:
        return self._run(
            self._cua.click_text(
                text,
                hwnd=hwnd,
                backend=backend,
                lang=lang,
                region=region,
                delivery_mode=delivery_mode,
                allow_foreground=allow_foreground,
                min_score=min_score,
            )
        )

    def find_template(
        self,
        template_b64: str,
        *,
        hwnd: int | None = None,
        backend: BackendType = "auto",
        threshold: float = 0.80,
        scales: tuple[float, ...] | list[float] = (1.0, 0.85, 1.15),
        max_matches: int = 5,
    ) -> dict[str, Any]:
        return self._run(
            self._cua.find_template(
                template_b64,
                hwnd=hwnd,
                backend=backend,
                threshold=threshold,
                scales=scales,
                max_matches=max_matches,
            )
        )

    def find_color_region(
        self,
        rgb: tuple[int, int, int] | list[int],
        *,
        hwnd: int | None = None,
        backend: BackendType = "auto",
        tolerance: int = 20,
        min_pixels: int = 25,
        max_regions: int = 10,
    ) -> dict[str, Any]:
        return self._run(
            self._cua.find_color_region(
                rgb,
                hwnd=hwnd,
                backend=backend,
                tolerance=tolerance,
                min_pixels=min_pixels,
                max_regions=max_regions,
            )
        )

    def parallel_steps(
        self,
        jobs: list[dict[str, Any]],
        *,
        max_concurrency: int = 6,
    ) -> dict[str, Any]:
        return self._run(self._cua.parallel_steps(jobs, max_concurrency=max_concurrency))

    def watch_changes(
        self,
        *,
        hwnd: int | None = None,
        backend: BackendType = "auto",
        watch_visual: bool = True,
        watch_text: str | None = None,
        watch_gone: bool = False,
        timeout_ms: int = 5000,
        poll_ms: int = 25,
    ) -> dict[str, Any]:
        return self._run(
            self._cua.watch_changes(
                hwnd=hwnd,
                backend=backend,
                watch_visual=watch_visual,
                watch_text=watch_text,
                watch_gone=watch_gone,
                timeout_ms=timeout_ms,
                poll_ms=poll_ms,
            )
        )

    def compile_macro(
        self,
        name: str,
        steps_or_recording: list[dict[str, Any]] | dict[str, Any],
        *,
        params: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._cua.compile_macro(name, steps_or_recording, params=params)

    def replay_macro(
        self,
        macro: dict[str, Any],
        *,
        hwnd: int | None = None,
        backend: BackendType = "auto",
        params: dict[str, Any] | None = None,
        self_heal: bool = True,
    ) -> dict[str, Any]:
        return self._run(
            self._cua.replay_macro(
                macro,
                hwnd=hwnd,
                backend=backend,
                params=params,
                self_heal=self_heal,
            )
        )

    def browser_console_log(self, *, clear: bool = False, limit: int = 50) -> dict[str, Any]:
        return self._run(self._cua.browser_console_log(clear=clear, limit=limit))

    def browser_network_log(
        self,
        *,
        clear: bool = False,
        limit: int = 50,
        url_contains: str | None = None,
    ) -> dict[str, Any]:
        return self._run(
            self._cua.browser_network_log(clear=clear, limit=limit, url_contains=url_contains)
        )

    def browser_storage_state(self, *, state: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._run(self._cua.browser_storage_state(state=state))

    def browser_pdf(self, *, landscape: bool = False, print_background: bool = True) -> dict[str, Any]:
        return self._run(self._cua.browser_pdf(landscape=landscape, print_background=print_background))
