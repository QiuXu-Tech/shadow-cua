"""Skydive-style continuous agent loop with live steering, safety gating, and telemetry."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Optional

from shadow_cua.grounding.hybrid import TripleAnchorGrounder
from shadow_cua.protocol import (
    AgentStepTrace,
    BackendType,
    Observation,
    TaskResult,
)
from shadow_cua.router import ActionRouter
from shadow_cua.safety import InterruptController, SafetyPolicy
from shadow_cua.vlm.base import BaseVLMProvider
from shadow_cua.vlm.providers import build_provider

EventCallback = Callable[[dict[str, Any]], Awaitable[None] | None]


class AutonomousAgent:
    """Dual-system autonomous computer-use loop with real-time HUD streaming and zero-interference auditing."""

    def __init__(
        self,
        router: ActionRouter,
        *,
        provider: Optional[BaseVLMProvider] = None,
        safety: Optional[SafetyPolicy] = None,
        interrupts: Optional[InterruptController] = None,
        grounder: Optional[TripleAnchorGrounder] = None,
        event_callback: Optional[EventCallback] = None,
        max_steps: int = 20,
    ) -> None:
        self.router = router
        self.provider = provider or build_provider("auto")
        self.safety = safety or SafetyPolicy()
        self.interrupts = interrupts or InterruptController()
        self.grounder = grounder or router.grounder
        self.event_callback = event_callback
        self.max_steps = max_steps

    async def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.event_callback is None:
            return
        msg = {"type": event_type, "timestamp_ms": time.time() * 1000.0, **payload}
        try:
            res = self.event_callback(msg)
            if asyncio.iscoroutine(res):
                await res
        except Exception:
            pass

    async def run(
        self,
        task: str,
        *,
        hwnd: Optional[int] = None,
        backend: BackendType = "auto",
        max_steps: Optional[int] = None,
        include_image: bool = True,
        include_som: bool = True,
        approval_timeout_s: float = 120.0,
    ) -> TaskResult:
        """Execute a task loop until completion, abort, or max_steps."""
        t_start = time.perf_counter()
        limit = max_steps if max_steps is not None else self.max_steps
        self.interrupts.reset()

        steps: list[AgentStepTrace] = []
        interfered_count = 0
        focus_steals = 0
        clipboard_mutations = 0
        cursor_steals = 0
        final_obs: Optional[Observation] = None
        summary = ""
        error: Optional[str] = None
        ok = False
        aborted = False

        await self._emit("task_started", {"task": task, "hwnd": hwnd, "backend": backend, "provider": self.provider.name})

        for step_idx in range(1, limit + 1):
            step_t0 = time.perf_counter()
            if not await self.interrupts.wait_if_paused():
                aborted = True
                error = self.interrupts.abort_reason or "Aborted by user"
                await self._emit("task_aborted", {"step": step_idx, "reason": error})
                break

            steering = self.interrupts.drain_steering()

            # 1. Observe
            t_obs = time.perf_counter()
            try:
                obs = await self.router.observe(
                    hwnd=hwnd,
                    backend=backend,
                    include_image=include_image,
                    include_som=include_som,
                )
            except Exception as exc:
                error = f"Observe failed at step {step_idx}: {exc}"
                await self._emit("task_error", {"step": step_idx, "error": error})
                break
            observe_ms = (time.perf_counter() - t_obs) * 1000.0
            final_obs = obs

            await self._emit(
                "observation",
                {
                    "step": step_idx,
                    "hwnd": obs.hwnd,
                    "backend": obs.backend,
                    "width": obs.width,
                    "height": obs.height,
                    "frame_hash": obs.frame_hash,
                    "capture_ms": obs.capture_ms,
                    "tree_ms": obs.tree_ms,
                    "som_ms": obs.som_ms,
                    "element_count": len(obs.elements),
                    "image_b64": obs.som_image_b64 or obs.image_b64,
                    "manifest": obs.som_manifest,
                },
            )

            # 2. Plan
            t_plan = time.perf_counter()
            try:
                decision = await self.provider.plan_next_step(task, obs, steps, steering=steering or None)
            except Exception as exc:
                error = f"Planner failed at step {step_idx}: {exc}"
                await self._emit("task_error", {"step": step_idx, "error": error})
                break
            plan_ms = (time.perf_counter() - t_plan) * 1000.0

            if decision.done or decision.action is None:
                ok = True
                summary = decision.summary or decision.thought or "Task complete"
                await self._emit("task_completed", {"step": step_idx, "summary": summary})
                break

            action = decision.action
            if action.hwnd is None and hwnd is not None:
                action = action.model_copy(update={"hwnd": hwnd})

            # 3. Ground
            t_grd = time.perf_counter()
            cand = self.grounder.ground(
                obs,
                target=action.target,
                ref_id=action.ref_id,
                som_id=action.som_id,
                x=action.x,
                y=action.y,
            )
            ground_ms = (time.perf_counter() - t_grd) * 1000.0

            # 4. Safety Gate
            safety_dec = self.safety.evaluate(action, element=cand.element if cand else None)
            if safety_dec.requires_approval:
                await self._emit("approval_required", {"step": step_idx, "decision": safety_dec.model_dump()})
                approved = await self.safety.request_approval(safety_dec, timeout_s=approval_timeout_s)
                if not approved:
                    error = f"Action rejected or timed out by safety gate: {safety_dec.reason}"
                    trace = AgentStepTrace(
                        step=step_idx,
                        thought=decision.thought,
                        instruction=task,
                        action=action,
                        grounding=cand,
                        safety=safety_dec,
                        steering_applied=steering,
                        observe_ms=observe_ms,
                        ground_ms=ground_ms,
                        plan_ms=plan_ms,
                        total_ms=(time.perf_counter() - step_t0) * 1000.0,
                    )
                    steps.append(trace)
                    await self._emit("step", trace.model_dump())
                    break
            elif not safety_dec.allowed:
                error = f"Action blocked by safety policy: {safety_dec.reason}"
                break

            # 5. Act + Verify
            t_act = time.perf_counter()
            res = await self.router.act(action, obs=obs)
            act_ms = max(0.0, (time.perf_counter() - t_act) * 1000.0 - res.verify_ms)
            verify_ms = res.verify_ms

            if res.audit is not None:
                if res.audit.interfered:
                    interfered_count += 1
                if res.audit.agent_stole_focus:
                    focus_steals += 1
                if res.audit.clipboard_mutated:
                    clipboard_mutations += 1

            trace = AgentStepTrace(
                step=step_idx,
                thought=decision.thought,
                instruction=task,
                action=action,
                grounding=cand,
                safety=safety_dec,
                result=res,
                steering_applied=steering,
                observe_ms=observe_ms,
                ground_ms=ground_ms,
                plan_ms=plan_ms,
                act_ms=act_ms,
                verify_ms=verify_ms,
                total_ms=(time.perf_counter() - step_t0) * 1000.0,
            )
            steps.append(trace)
            await self._emit("step", trace.model_dump())

            if not res.ok:
                error = res.error or f"Action {action.action} failed"
                # Allow one final observation check next loop only if provider wants, else stop on hard failure
                if self.provider.name == "local_deterministic":
                    break
        else:
            if not ok and not aborted and error is None:
                error = f"Reached max_steps={limit}"

        total_ms = (time.perf_counter() - t_start) * 1000.0
        return TaskResult(
            ok=ok,
            task=task,
            summary=summary or (error or ""),
            steps=steps,
            total_steps=len(steps),
            total_ms=total_ms,
            interfered_count=interfered_count,
            focus_steals=focus_steals,
            clipboard_mutations=clipboard_mutations,
            cursor_steals=cursor_steals,
            aborted=aborted,
            error=error,
            final_observation=final_obs,
        )
