"""shadow-cua: Zero-interference universal Computer-Use Agent runtime."""

from __future__ import annotations

from shadow_cua.protocol import (
    ActionKind,
    ActionResult,
    ActionSpec,
    AgentStepTrace,
    BackendType,
    BatchActionSpec,
    GroundingCandidate,
    InterferenceAudit,
    Observation,
    SafetyDecision,
    SafetyRisk,
    TaskResult,
    UIElement,
    WindowInfo,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "ActionKind",
    "ActionResult",
    "ActionSpec",
    "AgentStepTrace",
    "BackendType",
    "BatchActionSpec",
    "GroundingCandidate",
    "InterferenceAudit",
    "Observation",
    "SafetyDecision",
    "SafetyRisk",
    "TaskResult",
    "UIElement",
    "WindowInfo",
]


def __getattr__(name: str):
    """Lazy safe exports for optional sibling modules that may load later."""
    lazy_map = {
        "NativeClient": ("shadow_cua.native_client", "NativeClient"),
        "ActionRouter": ("shadow_cua.router", "ActionRouter"),
        "SafetyPolicy": ("shadow_cua.safety", "SafetyPolicy"),
        "InterruptController": ("shadow_cua.safety", "InterruptController"),
        "TripleAnchorGrounder": ("shadow_cua.grounding.hybrid", "TripleAnchorGrounder"),
        "AutonomousAgent": ("shadow_cua.agent.loop", "AutonomousAgent"),
        "ShadowCUA": ("shadow_cua.sdk", "ShadowCUA"),
    }
    if name in lazy_map:
        mod_name, attr_name = lazy_map[name]
        import importlib

        mod = importlib.import_module(mod_name)
        return getattr(mod, attr_name)
    raise AttributeError(f"module 'shadow_cua' has no attribute {name!r}")
