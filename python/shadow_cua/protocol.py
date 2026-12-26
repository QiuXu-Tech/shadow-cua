"""Canonical Pydantic v2 protocol models for shadow-cua."""

from __future__ import annotations

import time
import uuid
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

BackendType = Literal["auto", "uia", "bg_input", "cdp", "wsl_sandbox"]

ActionKind = Literal[
    "click",
    "double_click",
    "right_click",
    "mouse_down",
    "mouse_up",
    "drag",
    "stroke",
    "type_text",
    "set_value",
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
]

SafetyRisk = Literal["read", "safe_write", "high_risk"]


def _now_ms() -> float:
    return time.time() * 1000.0


def _short_id(prefix: str = "obs") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


class InterferenceAudit(BaseModel):
    """Per-operation host interference measurement matching shadow-native.exe wire contract."""

    model_config = ConfigDict(extra="ignore")

    cursor_before: tuple[int, int] = (0, 0)
    cursor_after: tuple[int, int] = (0, 0)
    fg_before: int = 0
    fg_after: int = 0
    clipboard_seq_before: int = 0
    clipboard_seq_after: int = 0
    agent_stole_focus: bool = False
    clipboard_mutated: bool = False
    interfered: bool = False

    @property
    def cursor_moved(self) -> bool:
        return self.cursor_before != self.cursor_after

    @classmethod
    def clean(cls) -> "InterferenceAudit":
        return cls()

    @classmethod
    def from_snapshots(
        cls,
        *,
        cursor_before: tuple[int, int],
        cursor_after: tuple[int, int],
        fg_before: int,
        fg_after: int,
        clipboard_seq_before: int,
        clipboard_seq_after: int,
        target_hwnd: Optional[int] = None,
    ) -> "InterferenceAudit":
        agent_stole_focus = bool(
            target_hwnd is not None
            and target_hwnd != 0
            and fg_before != target_hwnd
            and fg_after == target_hwnd
        )
        clipboard_mutated = clipboard_seq_before != clipboard_seq_after
        return cls(
            cursor_before=cursor_before,
            cursor_after=cursor_after,
            fg_before=fg_before,
            fg_after=fg_after,
            clipboard_seq_before=clipboard_seq_before,
            clipboard_seq_after=clipboard_seq_after,
            agent_stole_focus=agent_stole_focus,
            clipboard_mutated=clipboard_mutated,
            interfered=agent_stole_focus or clipboard_mutated,
        )


class WindowInfo(BaseModel):
    """Top-level window descriptor matching shadow-native.exe list_windows contract."""

    model_config = ConfigDict(extra="ignore")

    hwnd: int
    pid: int = 0
    title: str = ""
    class_name: str = ""
    process_name: str = ""
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    dpi: int = 96
    scale: float = 1.0
    visible: bool = True
    minimized: bool = False
    elevated: bool = False

    @property
    def width(self) -> int:
        return max(0, self.rect[2] - self.rect[0])

    @property
    def height(self) -> int:
        return max(0, self.rect[3] - self.rect[1])


class UIElement(BaseModel):
    """Unified UI element for UIA, CDP DOM/AX, and WSL sandbox backends."""

    model_config = ConfigDict(extra="ignore")

    ref_id: str
    runtime_id: list[int] = Field(default_factory=list)
    name: str = ""
    automation_id: str = ""
    control_type: str = ""
    class_name: str = ""
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    window_rel_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    enabled: bool = True
    offscreen: bool = False
    value: Optional[str] = None
    toggle_state: Optional[str] = None
    patterns: list[str] = Field(default_factory=list)
    depth: int = 0
    # Optional CDP / SoM ergonomics
    som_id: Optional[int] = None
    role: Optional[str] = None
    selector: Optional[str] = None
    extra: dict[str, Any] = Field(default_factory=dict)

    @property
    def center(self) -> tuple[int, int]:
        l, t, r, b = self.rect
        return ((l + r) // 2, (t + b) // 2)

    @property
    def window_rel_center(self) -> tuple[int, int]:
        x, y, w, h = self.window_rel_rect
        return (x + w // 2, y + h // 2)


class Observation(BaseModel):
    """Snapshot of a window, browser tab, or sandbox screen with optional SoM annotations."""

    model_config = ConfigDict(extra="ignore")

    observation_id: str = Field(default_factory=lambda: _short_id("obs"))
    hwnd: Optional[int] = None
    url: Optional[str] = None
    title: str = ""
    backend: BackendType = "uia"
    timestamp_ms: float = Field(default_factory=_now_ms)
    width: int = 0
    height: int = 0
    orig_width: int = 0
    orig_height: int = 0
    scale_x: float = 1.0
    scale_y: float = 1.0
    dpi: int = 96
    capture_backend: str = ""
    frame_hash: str = ""
    changed: bool = True
    image_b64: Optional[str] = None
    som_image_b64: Optional[str] = None
    image_format: str = "png"
    elements: list[UIElement] = Field(default_factory=list)
    som_manifest: str = ""
    capture_ms: float = 0.0
    tree_ms: float = 0.0
    som_ms: float = 0.0
    audit: Optional[InterferenceAudit] = None
    snapshot_id: Optional[str] = None
    ui_tree_revision: Optional[int] = None
    capture_id: Optional[str] = None
    tree_markdown: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)

    def get_element_by_ref(self, ref_id: str) -> Optional[UIElement]:
        for el in self.elements:
            if el.ref_id == ref_id:
                return el
        return None

    def get_element_by_som(self, som_id: int) -> Optional[UIElement]:
        for el in self.elements:
            if el.som_id == som_id:
                return el
        return None


class ActionSpec(BaseModel):
    """Single atomic action specification across all backends."""

    model_config = ConfigDict(extra="ignore")

    action: ActionKind
    backend: BackendType = "auto"
    hwnd: Optional[int] = None
    ref_id: Optional[str] = None
    som_id: Optional[int] = None
    target: Optional[str] = None
    x: Optional[int] = None
    y: Optional[int] = None
    to_x: Optional[int] = None
    to_y: Optional[int] = None
    steps: Optional[int] = None
    step_delay_ms: Optional[int] = None
    points: Optional[list[tuple[int, int]]] = None
    target_class: Optional[str] = None
    text: Optional[str] = None
    value: Optional[str] = None
    key: Optional[str] = None
    modifiers: list[str] = Field(default_factory=list)
    delta: Optional[int] = None
    scroll_amount: Optional[str] = None
    scroll_axis: Literal["vertical", "horizontal"] = "vertical"
    url: Optional[str] = None
    coord_space: Literal["window", "client", "screen"] = "window"
    wait_ms: Optional[int] = None
    verify: bool = True
    settle_timeout_ms: int = 800
    expect_text: Optional[str] = None
    expect_value: Optional[str] = None
    expect_toggle_state: Optional[str] = None
    expect_changed: Optional[bool] = None
    description: str = ""
    timeout_ms: int = 10000
    delivery_mode: Literal["background", "foreground"] = "background"
    allow_foreground: bool = False
    uia_hit_test: bool = True
    element_token: Optional[str] = None
    ui_tree_revision: Optional[int] = None
    capture_id: Optional[str] = None
    from_zoom: bool = False
    force_post_message: bool = False
    restore_focus_if_stolen: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)


class BatchActionSpec(BaseModel):
    """Macro sequence of actions with inline verification and assertions."""

    model_config = ConfigDict(extra="ignore")

    actions: list[ActionSpec] = Field(default_factory=list)
    hwnd: Optional[int] = None
    backend: BackendType = "auto"
    stop_on_error: bool = True
    verify_each: bool = True
    verify_final: bool = True
    assert_text_present: Optional[str] = None
    assert_element_count_min: Optional[int] = None
    description: str = ""


class ActionResult(BaseModel):
    """Result of executing an action or batch action."""

    model_config = ConfigDict(extra="ignore")

    ok: bool
    action: str = ""
    backend_used: str = ""
    escalations: list[str] = Field(default_factory=list)
    target_ref_id: Optional[str] = None
    target_hwnd: Optional[int] = None
    client_xy: Optional[tuple[int, int]] = None
    pattern_used: Optional[str] = None
    messages_sent: int = 0
    new_value: Optional[str] = None
    new_toggle_state: Optional[str] = None
    verified: bool = False
    visual_changed: Optional[bool] = None
    settled: Optional[bool] = None
    frame_hash: Optional[str] = None
    error: Optional[str] = None
    error_code: Optional[str] = None
    latency_ms: float = 0.0
    verify_ms: float = 0.0
    audit: Optional[InterferenceAudit] = None
    observation: Optional[Observation] = None
    batch_results: list["ActionResult"] = Field(default_factory=list)
    delivery_used: Optional[str] = None
    human_preempted: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)


class SafetyDecision(BaseModel):
    """Risk classification and human-in-the-loop approval state."""

    model_config = ConfigDict(extra="ignore")

    risk: SafetyRisk = "read"
    allowed: bool = True
    requires_approval: bool = False
    reason: str = ""
    matched_rule: Optional[str] = None
    approval_id: Optional[str] = None
    approved: Optional[bool] = None
    action_summary: str = ""


class GroundingCandidate(BaseModel):
    """Resolved UI target from the Triple-Anchor Grounder."""

    model_config = ConfigDict(extra="ignore")

    element: Optional[UIElement] = None
    ref_id: Optional[str] = None
    som_id: Optional[int] = None
    method: Literal["semantic_exact", "semantic_fuzzy", "som_id", "coord", "roi_zoom"] = (
        "semantic_exact"
    )
    score: float = 1.0
    center: Optional[tuple[int, int]] = None
    window_rel_center: Optional[tuple[int, int]] = None
    reason: str = ""


class AgentStepTrace(BaseModel):
    """Telemetry record for one step of the dual-system agent loop."""

    model_config = ConfigDict(extra="ignore")

    step: int
    timestamp_ms: float = Field(default_factory=_now_ms)
    thought: str = ""
    instruction: str = ""
    action: Optional[ActionSpec] = None
    grounding: Optional[GroundingCandidate] = None
    safety: Optional[SafetyDecision] = None
    result: Optional[ActionResult] = None
    steering_applied: list[str] = Field(default_factory=list)
    observe_ms: float = 0.0
    ground_ms: float = 0.0
    plan_ms: float = 0.0
    act_ms: float = 0.0
    verify_ms: float = 0.0
    total_ms: float = 0.0


class TaskResult(BaseModel):
    """End-to-end task completion summary returned by AutonomousAgent."""

    model_config = ConfigDict(extra="ignore")

    ok: bool
    task: str
    summary: str = ""
    steps: list[AgentStepTrace] = Field(default_factory=list)
    total_steps: int = 0
    total_ms: float = 0.0
    interfered_count: int = 0
    focus_steals: int = 0
    clipboard_mutations: int = 0
    cursor_steals: int = 0
    aborted: bool = False
    error: Optional[str] = None
    final_observation: Optional[Observation] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


ActionResult.model_rebuild()

__all__ = [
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
