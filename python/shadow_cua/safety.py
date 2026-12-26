"""Skydive-style safety policy, async approval queue, and instant interrupt/steering controller."""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from shadow_cua.protocol import ActionSpec, SafetyDecision, SafetyRisk, UIElement

_READ_ACTIONS = {"screenshot", "wait"}

_HIGH_RISK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("destructive_delete", re.compile(r"\b(delete|remove|erase|purge|wipe|uninstall|format|destroy|drop\s+table|rm\s+-rf|empty\s+trash)\b", re.I)),
    ("financial_action", re.compile(r"\b(pay\s+now|checkout|purchase|place\s+order|wire\s+transfer|send\s+money|bank\s+transfer|confirm\s+payment|submit\s+order)\b", re.I)),
    ("credential_sensitive", re.compile(r"\b(api[_\s-]?key|password|secret[_\s-]?key|private\s+key|bearer\s+token|ssh[_\s-]?key|seed\s+phrase|credit\s+card|cvv)\b", re.I)),
    ("system_power", re.compile(r"\b(shutdown|reboot|restart\s+computer|sign\s+out|log\s+off|factory\s+reset)\b", re.I)),
    ("admin_deploy", re.compile(r"\b(grant\s+admin|sudo\s+|deploy\s+prod|force\s+push|revoke\s+all|publish\s+release)\b", re.I)),
]


@dataclass
class PendingApproval:
    """In-flight human-in-the-loop approval request."""

    approval_id: str
    decision: SafetyDecision
    created_at_ms: float
    future: asyncio.Future[bool]
    resolved: bool = False
    approved: Optional[bool] = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "risk": self.decision.risk,
            "reason": self.decision.reason,
            "matched_rule": self.decision.matched_rule,
            "action_summary": self.decision.action_summary,
            "created_at_ms": self.created_at_ms,
            "resolved": self.resolved,
            "approved": self.approved,
            "note": self.note,
        }


ApprovalCallback = Callable[[dict[str, Any]], Awaitable[None] | None]


def summarize_action(action: ActionSpec, element: Optional[UIElement] = None) -> str:
    parts = [action.action]
    if element and element.name:
        parts.append(f'on "{element.name}"')
    elif action.target:
        parts.append(f'on "{action.target}"')
    elif action.ref_id:
        parts.append(f"on {action.ref_id}")
    elif action.som_id is not None:
        parts.append(f"on [{action.som_id}]")
    elif action.x is not None and action.y is not None:
        parts.append(f"at ({action.x},{action.y})")
    if action.text:
        preview = action.text[:40] + ("..." if len(action.text) > 40 else "")
        parts.append(f'text="{preview}"')
    elif action.value is not None:
        preview = action.value[:40] + ("..." if len(action.value) > 40 else "")
        parts.append(f'value="{preview}"')
    if action.url:
        parts.append(f"url={action.url}")
    if action.key:
        mods = "+".join(action.modifiers + [action.key])
        parts.append(f"key={mods}")
    return " ".join(parts)


class SafetyPolicy:
    """Classifies action risk and manages async human approvals for high-risk actions."""

    def __init__(
        self,
        *,
        auto_approve_safe: bool = True,
        require_approval_for_high_risk: bool = True,
        allow_foreground_escalation: bool = False,
        blocked_patterns: Optional[list[str]] = None,
        on_approval_event: Optional[ApprovalCallback] = None,
    ) -> None:
        self.auto_approve_safe = auto_approve_safe
        self.require_approval_for_high_risk = require_approval_for_high_risk
        self.allow_foreground_escalation = allow_foreground_escalation
        self._blocked = [re.compile(p, re.I) for p in (blocked_patterns or [])]
        self._on_approval_event = on_approval_event
        self._pending: dict[str, PendingApproval] = {}

    def evaluate(
        self,
        action: ActionSpec,
        element: Optional[UIElement] = None,
    ) -> SafetyDecision:
        """Classify action into read / safe_write / high_risk."""
        summary = summarize_action(action, element)
        haystack = " ".join(
            s
            for s in [
                action.description,
                action.target,
                action.text,
                action.value,
                action.url,
                element.name if element else "",
                element.automation_id if element else "",
            ]
            if s
        )

        for pat in self._blocked:
            if pat.search(haystack):
                return SafetyDecision(
                    risk="high_risk",
                    allowed=False,
                    requires_approval=False,
                    reason=f"Blocked by policy pattern {pat.pattern!r}",
                    matched_rule=f"blocked:{pat.pattern}",
                    action_summary=summary,
                )

        if action.delivery_mode == "foreground":
            if not self.allow_foreground_escalation and not action.allow_foreground:
                return SafetyDecision(
                    risk="high_risk",
                    allowed=False,
                    requires_approval=True,
                    reason="Foreground escalation requested while strict zero-interference is active",
                    matched_rule="foreground_escalation",
                    action_summary=summary,
                )

        if action.action in _READ_ACTIONS:
            return SafetyDecision(
                risk="read",
                allowed=True,
                requires_approval=False,
                reason="Read-only observation or wait action",
                action_summary=summary,
            )

        for rule_name, regex in _HIGH_RISK_PATTERNS:
            if regex.search(haystack):
                requires = self.require_approval_for_high_risk
                return SafetyDecision(
                    risk="high_risk",
                    allowed=not requires,
                    requires_approval=requires,
                    reason=f"Matched high-risk rule: {rule_name}",
                    matched_rule=rule_name,
                    action_summary=summary,
                )

        risk: SafetyRisk = "safe_write"
        requires = not self.auto_approve_safe
        return SafetyDecision(
            risk=risk,
            allowed=not requires,
            requires_approval=requires,
            reason="Standard UI interaction",
            action_summary=summary,
        )

    async def request_approval(
        self,
        decision: SafetyDecision,
        *,
        timeout_s: float = 300.0,
    ) -> bool:
        """Enqueue a pending approval request and await human resolution."""
        approval_id = f"apr_{uuid.uuid4().hex[:8]}"
        decision.approval_id = approval_id
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()
        pending = PendingApproval(
            approval_id=approval_id,
            decision=decision,
            created_at_ms=time.time() * 1000.0,
            future=fut,
        )
        self._pending[approval_id] = pending

        if self._on_approval_event is not None:
            try:
                res = self._on_approval_event({"type": "approval_requested", **pending.to_dict()})
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass

        try:
            approved = await asyncio.wait_for(fut, timeout=timeout_s)
        except asyncio.TimeoutError:
            approved = False
            pending.resolved = True
            pending.approved = False
            pending.note = "timed_out"
        decision.approved = approved
        decision.allowed = approved
        return approved

    def resolve_approval(self, approval_id: str, approved: bool, note: str = "") -> bool:
        """Approve or reject a pending request by ID."""
        pending = self._pending.get(approval_id)
        if pending is None or pending.resolved:
            return False
        pending.resolved = True
        pending.approved = approved
        pending.note = note
        if not pending.future.done():
            pending.future.set_result(approved)
        return True

    def pending_approvals(self) -> list[dict[str, Any]]:
        """Return all unresolved pending approval requests."""
        return [p.to_dict() for p in self._pending.values() if not p.resolved]


class InterruptController:
    """Instant pause/resume/abort and live steering message queue."""

    def __init__(self) -> None:
        self._resume_event = asyncio.Event()
        self._resume_event.set()
        self._aborted = False
        self._abort_reason = ""
        self._steering: deque[str] = deque()

    @property
    def is_paused(self) -> bool:
        return not self._resume_event.is_set()

    @property
    def is_aborted(self) -> bool:
        return self._aborted

    @property
    def abort_reason(self) -> str:
        return self._abort_reason

    def pause(self) -> None:
        self._resume_event.clear()

    def resume(self) -> None:
        self._resume_event.set()

    def abort(self, reason: str = "Stopped by user") -> None:
        self._aborted = True
        self._abort_reason = reason
        self._resume_event.set()

    def reset(self) -> None:
        self._aborted = False
        self._abort_reason = ""
        self._resume_event.set()
        self._steering.clear()

    async def wait_if_paused(self) -> bool:
        """Block while paused; return True if safe to proceed, False if aborted."""
        while self.is_paused and not self._aborted:
            await self._resume_event.wait()
        return not self._aborted

    def inject_steering(self, message: str) -> None:
        text = message.strip()
        if text:
            self._steering.append(text)

    def drain_steering(self) -> list[str]:
        items: list[str] = []
        while self._steering:
            items.append(self._steering.popleft())
        return items
