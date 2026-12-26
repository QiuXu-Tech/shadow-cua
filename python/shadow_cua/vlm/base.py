"""Unified async planner interface for System-1 local and System-2 cloud VLM providers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

from shadow_cua.protocol import ActionSpec, AgentStepTrace, Observation


@dataclass
class PlanDecision:
    """Single step decision produced by a planner provider."""

    thought: str = ""
    action: Optional[ActionSpec] = None
    done: bool = False
    summary: str = ""
    raw_text: str = ""
    provider: str = ""
    latency_ms: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


class BaseVLMProvider(ABC):
    """Abstract async interface for planning the next GUI action."""

    name: str = "base"

    @abstractmethod
    async def plan_next_step(
        self,
        task: str,
        observation: Observation,
        history: list[AgentStepTrace],
        *,
        steering: Optional[list[str]] = None,
    ) -> PlanDecision:
        """Choose the next ActionSpec or signal task completion."""
