"""Cloud VLM providers (OpenAI, Anthropic, Gemini, OpenAI-compat) and LocalDeterministicProvider."""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Optional

import httpx

from shadow_cua.grounding.hybrid import TripleAnchorGrounder
from shadow_cua.protocol import ActionKind, ActionSpec, AgentStepTrace, Observation
from shadow_cua.vlm.base import BaseVLMProvider, PlanDecision

_SYSTEM_PROMPT = """You are shadow-cua, a zero-interference computer-use agent.
Given the user's task, a Set-of-Mark annotated screenshot (if provided), and a compact element manifest,
return ONLY a single JSON object matching:
{
  "thought": "brief reasoning",
  "done": false,
  "summary": "only when done=true",
  "action": {
    "action": "click|double_click|right_click|type_text|set_value|key|hotkey|scroll|toggle|select|expand|collapse|navigate|wait|screenshot",
    "som_id": 3,
    "target": "optional label fallback",
    "text": "optional text to type",
    "value": "optional value to set/select",
    "key": "optional key name",
    "modifiers": [],
    "url": "optional url for navigate"
  }
}
Prefer referencing elements by som_id or target name from the manifest. Never output markdown prose outside JSON."""


def _extract_json(text: str) -> dict[str, Any]:
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.I)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            raise
        return json.loads(m.group(0))


def _format_user_prompt(
    task: str,
    observation: Observation,
    history: list[AgentStepTrace],
    steering: Optional[list[str]] = None,
) -> str:
    hist_lines: list[str] = []
    for h in history[-8:]:
        act = h.action.action if h.action else "none"
        tgt = (h.action.target or h.action.ref_id or str(h.action.som_id or "")) if h.action else ""
        ok = h.result.ok if h.result else False
        hist_lines.append(f"Step {h.step}: {act} {tgt} -> ok={ok}")
    parts = [f"TASK: {task}"]
    if steering:
        parts.append("LIVE STEERING: " + " | ".join(steering))
    if observation.url:
        parts.append(f"URL: {observation.url}")
    if hist_lines:
        parts.append("HISTORY:\n" + "\n".join(hist_lines))
    manifest = observation.som_manifest or "(no interactive elements detected)"
    parts.append(f"ELEMENTS:\n{manifest}")
    return "\n\n".join(parts)


def _decision_from_payload(
    payload: dict[str, Any],
    provider_name: str,
    raw_text: str,
    latency_ms: float,
    observation: Observation,
) -> PlanDecision:
    done = bool(payload.get("done", False))
    action: Optional[ActionSpec] = None
    if not done and isinstance(payload.get("action"), dict):
        act_dict = dict(payload["action"])
        if observation.hwnd is not None and "hwnd" not in act_dict:
            act_dict["hwnd"] = observation.hwnd
        action = ActionSpec.model_validate(act_dict)
    return PlanDecision(
        thought=str(payload.get("thought", "")),
        action=action,
        done=done,
        summary=str(payload.get("summary", "")),
        raw_text=raw_text,
        provider=provider_name,
        latency_ms=latency_ms,
    )


# --- Local zero-API System-1 Deterministic Planner ---

_STEP_SPLIT_RE = re.compile(r"(?:\s*[;\n]\s*|\s+then\s+)", re.I)
_CLICK_RE = re.compile(r"^(?:double[\s-]?click|right[\s-]?click|click|press\s+button|tap)\s+(?:on\s+)?(?:the\s+)?[\"']?(.+?)[\"']?$", re.I)
_TYPE_INTO_RE = re.compile(r"^(?:type|enter|input|fill|write)\s+[\"'](.+?)[\"']\s+(?:in(?:to)?|to)\s+(?:the\s+)?[\"']?(.+?)[\"']?$", re.I)
_SET_INTO_RE = re.compile(r"^set\s+[\"'](.+?)[\"']\s+(?:in(?:to)?|on|for)\s+(?:the\s+)?[\"']?(.+?)[\"']?$", re.I)
_SELECT_RE = re.compile(r"^select\s+[\"']?(.+?)[\"']?\s+(?:from|in)\s+(?:the\s+)?[\"']?(.+?)[\"']?$", re.I)
_TOGGLE_RE = re.compile(r"^(?:toggle|check|uncheck)\s+(?:the\s+)?[\"']?(.+?)[\"']?$", re.I)
_EXPAND_RE = re.compile(r"^(expand|collapse)\s+(?:the\s+)?[\"']?(.+?)[\"']?$", re.I)
_NAV_RE = re.compile(r"^(?:navigate|go|open)\s+(?:to\s+)?(https?://\S+)$", re.I)
_WAIT_RE = re.compile(r"^wait\s+(\d+)\s*(ms|s)?$", re.I)
_KEY_RE = re.compile(r"^(?:press|key|hotkey)\s+([a-z0-9_+]+)$", re.I)
_SCROLL_RE = re.compile(r"^scroll\s+(up|down)(?:\s+(\d+))?$", re.I)


def parse_instruction_to_action(
    clause: str,
    observation: Observation,
    grounder: TripleAnchorGrounder,
) -> tuple[Optional[ActionSpec], str]:
    """Parse a single natural/structured clause into a grounded ActionSpec."""
    text = clause.strip().rstrip(".")
    if not text:
        return None, "empty clause"

    hwnd = observation.hwnd
    backend = "cdp" if observation.backend == "cdp" else "auto"

    if m := _NAV_RE.match(text):
        return ActionSpec(action="navigate", backend="cdp", url=m.group(1), description=text), f"Navigate to {m.group(1)}"

    if m := _WAIT_RE.match(text):
        val = int(m.group(1))
        unit = (m.group(2) or "ms").lower()
        ms = val * 1000 if unit == "s" else val
        return ActionSpec(action="wait", wait_ms=ms, description=text), f"Wait {ms}ms"

    if m := _SCROLL_RE.match(text):
        direction = m.group(1).lower()
        mag = int(m.group(2)) if m.group(2) else 3
        delta = 120 * mag if direction == "up" else -120 * mag
        return ActionSpec(action="scroll", backend=backend, hwnd=hwnd, delta=delta, description=text), f"Scroll {direction}"

    if m := _TYPE_INTO_RE.match(text):
        value, target = m.group(1), m.group(2).strip()
        cand = grounder.ground(observation, target=target, control_type_hint="edit")
        return (
            ActionSpec(
                action="type_text",
                backend=backend,
                hwnd=hwnd,
                target=target,
                ref_id=cand.ref_id if cand else None,
                som_id=cand.som_id if cand else None,
                text=value,
                value=value,
                description=text,
            ),
            cand.reason if cand else f"Type into {target!r}",
        )

    if m := _SET_INTO_RE.match(text):
        value, target = m.group(1), m.group(2).strip()
        cand = grounder.ground(observation, target=target, control_type_hint="edit")
        return (
            ActionSpec(
                action="set_value",
                backend=backend,
                hwnd=hwnd,
                target=target,
                ref_id=cand.ref_id if cand else None,
                som_id=cand.som_id if cand else None,
                value=value,
                text=value,
                description=text,
            ),
            cand.reason if cand else f"Set value on {target!r}",
        )

    if m := _SELECT_RE.match(text):
        value, target = m.group(1).strip(), m.group(2).strip()
        cand = grounder.ground(observation, target=target, control_type_hint="combobox")
        return (
            ActionSpec(
                action="select",
                backend=backend,
                hwnd=hwnd,
                target=target,
                ref_id=cand.ref_id if cand else None,
                som_id=cand.som_id if cand else None,
                value=value,
                text=value,
                description=text,
            ),
            cand.reason if cand else f"Select {value!r} in {target!r}",
        )

    if m := _TOGGLE_RE.match(text):
        target = m.group(1).strip()
        cand = grounder.ground(observation, target=target, control_type_hint="checkbox")
        return (
            ActionSpec(
                action="toggle",
                backend=backend,
                hwnd=hwnd,
                target=target,
                ref_id=cand.ref_id if cand else None,
                som_id=cand.som_id if cand else None,
                description=text,
            ),
            cand.reason if cand else f"Toggle {target!r}",
        )

    if m := _EXPAND_RE.match(text):
        act_name: ActionKind = "expand" if m.group(1).lower() == "expand" else "collapse"
        target = m.group(2).strip()
        cand = grounder.ground(observation, target=target)
        return (
            ActionSpec(
                action=act_name,
                backend=backend,
                hwnd=hwnd,
                target=target,
                ref_id=cand.ref_id if cand else None,
                som_id=cand.som_id if cand else None,
                description=text,
            ),
            cand.reason if cand else f"{act_name} {target!r}",
        )

    if m := _KEY_RE.match(text):
        combo = m.group(1).split("+")
        key = combo[-1]
        mods = [p.lower() for p in combo[:-1]]
        act_kind: ActionKind = "hotkey" if mods else "key"
        return ActionSpec(action=act_kind, backend=backend, hwnd=hwnd, key=key, modifiers=mods, description=text), f"Send key {m.group(1)}"

    if m := _CLICK_RE.match(text):
        low = text.lower()
        act_kind = "double_click" if low.startswith("double") else ("right_click" if low.startswith("right") else "click")
        target = m.group(1).strip()
        cand = grounder.ground(observation, target=target, control_type_hint="button")
        return (
            ActionSpec(
                action=act_kind,
                backend=backend,
                hwnd=hwnd,
                target=target,
                ref_id=cand.ref_id if cand else None,
                som_id=cand.som_id if cand else None,
                description=text,
            ),
            cand.reason if cand else f"{act_kind} {target!r}",
        )

    # Fallback: semantic match against entire clause as a click target
    cand = grounder.ground(observation, target=text)
    if cand is not None:
        return (
            ActionSpec(
                action="click",
                backend=backend,
                hwnd=hwnd,
                target=text,
                ref_id=cand.ref_id,
                som_id=cand.som_id,
                description=text,
            ),
            f"Fallback semantic click: {cand.reason}",
        )
    return None, f"Could not resolve instruction {text!r}"


class LocalDeterministicProvider(BaseVLMProvider):
    """Zero-API System-1 semantic planner resolving structured instructions via TripleAnchorGrounder."""

    name = "local_deterministic"

    def __init__(self, grounder: Optional[TripleAnchorGrounder] = None) -> None:
        self.grounder = grounder or TripleAnchorGrounder()

    async def plan_next_step(
        self,
        task: str,
        observation: Observation,
        history: list[AgentStepTrace],
        *,
        steering: Optional[list[str]] = None,
    ) -> PlanDecision:
        t0 = time.perf_counter()
        effective_task = steering[-1] if steering else task
        clauses = [c.strip() for c in _STEP_SPLIT_RE.split(effective_task) if c.strip()]
        idx = 0 if steering else len(history)
        if idx >= len(clauses):
            return PlanDecision(
                thought=f"Completed all {len(clauses)} planned clause(s).",
                done=True,
                summary=f"Executed {len(clauses)} step(s) for task: {task}",
                provider=self.name,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        clause = clauses[idx]
        action, reason = parse_instruction_to_action(clause, observation, self.grounder)
        if action is None:
            return PlanDecision(
                thought=reason,
                done=True,
                summary=reason,
                provider=self.name,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        return PlanDecision(
            thought=f"Clause {idx + 1}/{len(clauses)}: {reason}",
            action=action,
            done=False,
            provider=self.name,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )


# --- Cloud VLM Providers (httpx, zero heavy SDK bloat) ---


class OpenAIProvider(BaseVLMProvider):
    """OpenAI Responses/Chat Completions vision planner."""

    name = "openai"

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: str = "gpt-4o",
        base_url: str = "https://api.openai.com/v1",
        timeout_s: float = 30.0,
    ) -> None:
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY", "")
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s

    async def plan_next_step(
        self,
        task: str,
        observation: Observation,
        history: list[AgentStepTrace],
        *,
        steering: Optional[list[str]] = None,
    ) -> PlanDecision:
        if not self.api_key:
            raise RuntimeError("OPENAI_API_KEY is not set")
        t0 = time.perf_counter()
        prompt = _format_user_prompt(task, observation, history, steering)
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        img_b64 = observation.som_image_b64 or observation.image_b64
        if img_b64:
            mime = "image/jpeg" if observation.image_format.lower() in ("jpg", "jpeg") else "image/png"
            content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{img_b64}"}})

        async with httpx.AsyncClient(timeout=self.timeout_s) as client:
            resp = await client.post(
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": self.model,
                    "messages": [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user", "content": content},
                    ],
                    "temperature": 0.0,
                },
            )
            resp.raise_for_status()
            data = resp.json()
        raw_text = data["choices"][0]["message"]["content"]
        return _decision_from_payload(_extract_json(raw_text), self.name, raw_text, (time.perf_counter() - t0) * 1000.0, observation)


class OpenAICompatProvider(OpenAIProvider):
    """OpenAI-compatible local/remote server (Ollama, vLLM, UI-TARS, Qwen-VL)."""

    name = "openai_compat"

    def __init__(
        self,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout_s: float = 45.0,
    ) -> None:
        super().__init__(
            api_key=api_key or os.environ.get("SHADOW_CUA_LLM_API_KEY", "ollama"),
            model=model or os.environ.get("SHADOW_CUA_LLM_MODEL", "qwen2.5-vl"),
            base_url=base_url or os.environ.get("SHADOW_CUA_LLM_BASE_URL", "http://127.0.0.1:11434/v1"),
            timeout_s=timeout_s,
        )


class AnthropicProvider(BaseVLMProvider):
    """Anthropic Claude Messages API vision planner."""

    name = "anthropic"

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: str = "claude-3-7-sonnet-latest",
        base_url: str = "https://api.anthropic.com/v1",
        timeout_s: float = 30.0,
    ) -> None:
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s

    async def plan_next_step(
        self,
        task: str,
        observation: Observation,
        history: list[AgentStepTrace],
        *,
        steering: Optional[list[str]] = None,
    ) -> PlanDecision:
        if not self.api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set")
        t0 = time.perf_counter()
        prompt = _format_user_prompt(task, observation, history, steering)
        content: list[dict[str, Any]] = []
        img_b64 = observation.som_image_b64 or observation.image_b64
        if img_b64:
            mime = "image/jpeg" if observation.image_format.lower() in ("jpg", "jpeg") else "image/png"
            content.append(
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": mime, "data": img_b64},
                }
            )
        content.append({"type": "text", "text": prompt})

        async with httpx.AsyncClient(timeout=self.timeout_s) as client:
            resp = await client.post(
                f"{self.base_url}/messages",
                headers={
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                },
                json={
                    "model": self.model,
                    "max_tokens": 1024,
                    "system": _SYSTEM_PROMPT,
                    "messages": [{"role": "user", "content": content}],
                },
            )
            resp.raise_for_status()
            data = resp.json()
        raw_text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        return _decision_from_payload(_extract_json(raw_text), self.name, raw_text, (time.perf_counter() - t0) * 1000.0, observation)


class GeminiProvider(BaseVLMProvider):
    """Google Gemini generateContent vision planner."""

    name = "gemini"

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: str = "gemini-2.5-flash",
        timeout_s: float = 30.0,
    ) -> None:
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY", "") or os.environ.get("GOOGLE_API_KEY", "")
        self.model = model
        self.timeout_s = timeout_s

    async def plan_next_step(
        self,
        task: str,
        observation: Observation,
        history: list[AgentStepTrace],
        *,
        steering: Optional[list[str]] = None,
    ) -> PlanDecision:
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY is not set")
        t0 = time.perf_counter()
        prompt = _SYSTEM_PROMPT + "\n\n" + _format_user_prompt(task, observation, history, steering)
        parts: list[dict[str, Any]] = [{"text": prompt}]
        img_b64 = observation.som_image_b64 or observation.image_b64
        if img_b64:
            mime = "image/jpeg" if observation.image_format.lower() in ("jpg", "jpeg") else "image/png"
            parts.append({"inline_data": {"mime_type": mime, "data": img_b64}})

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent?key={self.api_key}"
        async with httpx.AsyncClient(timeout=self.timeout_s) as client:
            resp = await client.post(url, json={"contents": [{"parts": parts}]})
            resp.raise_for_status()
            data = resp.json()
        raw_text = data["candidates"][0]["content"]["parts"][0]["text"]
        return _decision_from_payload(_extract_json(raw_text), self.name, raw_text, (time.perf_counter() - t0) * 1000.0, observation)


def build_provider(name: str = "auto", **kwargs: Any) -> BaseVLMProvider:
    """Select an appropriate planner provider based on explicit name or configured env keys."""
    key = (name or "auto").lower()
    if key in ("local", "deterministic", "local_deterministic"):
        return LocalDeterministicProvider(**kwargs)
    if key == "openai":
        return OpenAIProvider(**kwargs)
    if key == "anthropic":
        return AnthropicProvider(**kwargs)
    if key == "gemini":
        return GeminiProvider(**kwargs)
    if key in ("openai_compat", "ollama", "vllm", "compat"):
        return OpenAICompatProvider(**kwargs)
    # auto
    if os.environ.get("SHADOW_CUA_LLM_BASE_URL"):
        return OpenAICompatProvider(**kwargs)
    if os.environ.get("OPENAI_API_KEY"):
        return OpenAIProvider(**kwargs)
    if os.environ.get("ANTHROPIC_API_KEY"):
        return AnthropicProvider(**kwargs)
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
        return GeminiProvider(**kwargs)
    return LocalDeterministicProvider()
