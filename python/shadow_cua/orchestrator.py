"""ShadowCUA v3.0 orchestration: parallel multi-target runner, reactive watcher, and self-healing macros.

Zero host-interference API calls.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import re
import time
from typing import Any

from shadow_cua.grounding.diff import compute_frame_hash

logger = logging.getLogger("shadow_cua.orchestrator")

_PARAM_FULL_RE = re.compile(r"^\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}$")
_PARAM_INLINE_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")

_RUN_STEPS_JOB_KEYS = (
    "hwnd",
    "pid",
    "app",
    "window",
    "backend",
    "delay_ms",
    "delivery_mode",
    "foreground_fallback",
    "observe",
)


def _filter_kwargs(fn: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Keep only keyword arguments accepted by ``fn`` (or all if ``**kwargs`` is present)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return dict(kwargs)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return dict(kwargs)
    accepted = {
        name
        for name, p in sig.parameters.items()
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    return {k: v for k, v in kwargs.items() if k in accepted}


async def _maybe_await(val: Any) -> Any:
    if inspect.isawaitable(val):
        return await val
    return val


def _extract_frame_hash(payload: Any) -> str | None:
    if payload is None:
        return None
    if isinstance(payload, dict):
        fh = payload.get("frame_hash")
        if fh:
            return str(fh)
        img = payload.get("image_b64") or payload.get("data")
        if isinstance(img, str) and img:
            return compute_frame_hash(img)
        return None
    fh = getattr(payload, "frame_hash", None)
    if fh:
        return str(fh)
    img = getattr(payload, "image_b64", None)
    if isinstance(img, str) and img:
        return compute_frame_hash(img)
    return None


def _extract_texts_from_payload(payload: Any) -> list[str]:
    texts: list[str] = []
    if payload is None:
        return texts
    if isinstance(payload, str):
        if payload.strip():
            texts.append(payload)
        return texts
    if isinstance(payload, list):
        for item in payload:
            texts.extend(_extract_texts_from_payload(item))
        return texts
    if isinstance(payload, dict):
        for key in ("text", "name", "value", "title", "tree_markdown", "content"):
            v = payload.get(key)
            if isinstance(v, str) and v.strip():
                texts.append(v)
        for key in ("words", "lines", "elements"):
            seq = payload.get(key)
            if isinstance(seq, list):
                for item in seq:
                    texts.extend(_extract_texts_from_payload(item))
        return texts

    for attr in ("title", "tree_markdown"):
        v = getattr(payload, attr, None)
        if isinstance(v, str) and v.strip():
            texts.append(v)
    elements = getattr(payload, "elements", None)
    if isinstance(elements, list):
        for el in elements:
            for attr in ("name", "value"):
                v = getattr(el, attr, None)
                if isinstance(v, str) and v.strip():
                    texts.append(v)
    return texts


def _find_matching_text(texts: list[str], needle: str) -> str | None:
    needle_low = needle.strip().lower()
    if not needle_low:
        return None
    for t in texts:
        if needle_low in t.lower():
            return t
    return None


def _collect_params(obj: Any, out: list[str], seen: set[str]) -> None:
    if isinstance(obj, str):
        for m in _PARAM_INLINE_RE.finditer(obj):
            p = m.group(1)
            if p not in seen:
                seen.add(p)
                out.append(p)
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_params(v, out, seen)
    elif isinstance(obj, list):
        for item in obj:
            _collect_params(item, out, seen)


def _substitute_params(obj: Any, params: dict[str, Any]) -> Any:
    if isinstance(obj, str):
        full = _PARAM_FULL_RE.match(obj)
        if full and full.group(1) in params:
            return copy.deepcopy(params[full.group(1)])

        def _repl(match: re.Match[str]) -> str:
            key = match.group(1)
            if key in params:
                return str(params[key])
            return match.group(0)

        return _PARAM_INLINE_RE.sub(_repl, obj)
    if isinstance(obj, dict):
        return {k: _substitute_params(v, params) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_substitute_params(v, params) for v in obj]
    return obj


def _extract_step_args(step: dict[str, Any]) -> dict[str, Any]:
    if "tool" in step:
        if isinstance(step.get("args"), dict):
            return dict(step["args"])
        return {
            k: v
            for k, v in step.items()
            if k not in ("tool", "args", "wait_for", "expect", "timeout_ms", "template_b64")
        }
    for v in step.values():
        if isinstance(v, dict):
            return dict(v)
    return {}


def _json_safe(obj: Any) -> Any:
    return json.loads(json.dumps(obj, ensure_ascii=False, default=str))


class ParallelOrchestrator:
    """Runs multiple independent ``sdk.run_steps`` jobs concurrently with semaphore bounding."""

    def __init__(self, sdk: Any) -> None:
        self.sdk = sdk

    async def run_parallel(
        self,
        jobs: list[dict[str, Any]],
        *,
        max_concurrency: int = 6,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not jobs:
            return {
                "ok": True,
                "total_jobs": 0,
                "succeeded": 0,
                "failed": 0,
                "total_ms": 0.0,
                "results": [],
            }

        sem = asyncio.Semaphore(max(1, int(max_concurrency)))

        async def _run_job(idx: int, job: dict[str, Any]) -> dict[str, Any]:
            name = str(job.get("name") or f"job_{idx}")
            steps = job.get("steps") or []
            kwargs: dict[str, Any] = {}
            for key in _RUN_STEPS_JOB_KEYS:
                if key in job and job[key] is not None:
                    kwargs[key] = job[key]

            async with sem:
                jt0 = time.perf_counter()
                try:
                    res = await self.sdk.run_steps(steps, **kwargs)
                    elapsed_ms = round((time.perf_counter() - jt0) * 1000.0, 2)
                    job_ok = bool(res.get("ok", True)) if isinstance(res, dict) else bool(res)
                    entry: dict[str, Any] = {
                        "name": name,
                        "ok": job_ok,
                        "elapsed_ms": elapsed_ms,
                        "result": res,
                    }
                    if not job_ok and isinstance(res, dict) and res.get("error"):
                        entry["error"] = res["error"]
                    return entry
                except Exception as exc:
                    elapsed_ms = round((time.perf_counter() - jt0) * 1000.0, 2)
                    return {
                        "name": name,
                        "ok": False,
                        "elapsed_ms": elapsed_ms,
                        "error": str(exc),
                    }

        results = await asyncio.gather(*(_run_job(i, j) for i, j in enumerate(jobs)))
        succeeded = sum(1 for r in results if r["ok"])
        failed = len(results) - succeeded
        return {
            "ok": failed == 0,
            "total_jobs": len(jobs),
            "succeeded": succeeded,
            "failed": failed,
            "total_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "results": list(results),
        }


class WindowWatcher:
    """Polls a native window or CDP page for visual frame changes or text appearance/disappearance."""

    def __init__(self, sdk: Any) -> None:
        self.sdk = sdk

    def _use_cdp(self, hwnd: int | None, backend: str) -> bool:
        if backend == "cdp":
            return True
        if backend == "auto" and hwnd is None:
            cdp = getattr(self.sdk, "cdp", None)
            return bool(cdp is not None and getattr(cdp, "is_running", False))
        return False

    async def _poll_visual_and_obs(
        self,
        *,
        hwnd: int | None,
        backend: str,
        need_visual: bool,
        need_text: bool,
    ) -> tuple[str | None, list[str]]:
        use_cdp = self._use_cdp(hwnd, backend)
        frame_hash: str | None = None
        texts: list[str] = []

        if use_cdp and hasattr(self.sdk, "browser_observe"):
            kwargs = _filter_kwargs(
                self.sdk.browser_observe,
                {
                    "include_image": need_visual,
                    "include_som": False,
                    "prefer_hot_frame": True,
                },
            )
            obs = await _maybe_await(self.sdk.browser_observe(**kwargs))
            if need_visual:
                frame_hash = _extract_frame_hash(obs)
            if need_text:
                texts.extend(_extract_texts_from_payload(obs))
            return frame_hash, texts

        # Native window path.
        if need_visual:
            cap_fn = getattr(self.sdk, "capture_window", None)
            if callable(cap_fn):
                kw = _filter_kwargs(cap_fn, {"hwnd": hwnd, "format": "png", "quality": 70, "max_width": 640})
                cap = await _maybe_await(cap_fn(**kw)) if kw else await _maybe_await(cap_fn(hwnd))
                frame_hash = _extract_frame_hash(cap)
            else:
                native = getattr(self.sdk, "native", None)
                native_cap = getattr(native, "capture_window", None) if native is not None else None
                if callable(native_cap) and hwnd is not None:
                    kw = _filter_kwargs(
                        native_cap, {"format": "png", "quality": 70, "max_width": 640}
                    )
                    cap = await _maybe_await(native_cap(hwnd, **kw))
                    frame_hash = _extract_frame_hash(cap)

        if need_text or (need_visual and frame_hash is None):
            obs_fn = getattr(self.sdk, "observe", None)
            if callable(obs_fn):
                kw = _filter_kwargs(
                    obs_fn,
                    {
                        "hwnd": hwnd,
                        "backend": backend,
                        "include_image": bool(need_visual and frame_hash is None),
                        "include_som": False,
                    },
                )
                obs = await _maybe_await(obs_fn(**kw))
                if need_visual and frame_hash is None:
                    frame_hash = _extract_frame_hash(obs)
                if need_text:
                    texts.extend(_extract_texts_from_payload(obs))

        if need_text:
            for ocr_attr in ("ocr_window", "ocr"):
                ocr_fn = getattr(self.sdk, ocr_attr, None)
                if callable(ocr_fn):
                    kw = _filter_kwargs(ocr_fn, {"hwnd": hwnd, "backend": backend})
                    ocr_res = await _maybe_await(ocr_fn(**kw)) if kw else await _maybe_await(ocr_fn())
                    texts.extend(_extract_texts_from_payload(ocr_res))
                    break

        return frame_hash, texts

    async def watch_changes(
        self,
        *,
        hwnd: int | None = None,
        backend: str = "auto",
        watch_visual: bool = True,
        watch_text: str | None = None,
        watch_gone: bool = False,
        timeout_ms: int = 5000,
        poll_ms: int = 25,
    ) -> dict[str, Any]:
        """Poll frame hashes and/or UIA/OCR text until a change occurs or timeout expires."""
        t0 = time.perf_counter()
        deadline = t0 + max(0.0, timeout_ms / 1000.0)
        sleep_s = max(0.001, poll_ms / 1000.0)
        need_text = bool(watch_text and watch_text.strip())
        needle = watch_text.strip() if need_text and watch_text is not None else None

        baseline_hash: str | None = None
        last_hash: str | None = None
        first_tick = True

        while True:
            try:
                cur_hash, texts = await self._poll_visual_and_obs(
                    hwnd=hwnd,
                    backend=backend,
                    need_visual=watch_visual,
                    need_text=need_text,
                )
            except Exception as exc:
                logger.debug("watch_changes poll error: %s", exc)
                cur_hash, texts = None, []

            if cur_hash is not None:
                last_hash = cur_hash

            if need_text and needle is not None:
                matched = _find_matching_text(texts, needle)
                if not watch_gone and matched is not None:
                    return {
                        "changed": True,
                        "trigger": "text_appeared",
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                        "frame_hash": last_hash,
                        "matched_text": matched,
                    }
                if watch_gone and matched is None:
                    return {
                        "changed": True,
                        "trigger": "text_gone",
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                        "frame_hash": last_hash,
                        "matched_text": None,
                    }

            if watch_visual and cur_hash is not None:
                if first_tick or baseline_hash is None:
                    baseline_hash = cur_hash
                elif cur_hash != baseline_hash:
                    return {
                        "changed": True,
                        "trigger": "visual",
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                        "frame_hash": cur_hash,
                        "matched_text": None,
                    }

            first_tick = False
            remaining = deadline - time.perf_counter()
            if remaining <= 0.0:
                return {
                    "changed": False,
                    "trigger": "timeout",
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "frame_hash": last_hash,
                    "matched_text": None,
                }
            await asyncio.sleep(min(sleep_s, remaining))


class MacroEngine:
    """Compiles recordings or step lists into portable parameterized macros with self-healing replay."""

    def __init__(self, sdk: Any) -> None:
        self.sdk = sdk

    def compile_macro(
        self,
        name: str,
        steps_or_recording: list[dict[str, Any]] | dict[str, Any],
        *,
        params: list[str] | None = None,
    ) -> dict[str, Any]:
        """Convert a ``TrajectoryRecorder`` dict or raw ``run_steps`` list into a portable macro dict."""
        raw_items: list[dict[str, Any]]
        if isinstance(steps_or_recording, list):
            raw_items = steps_or_recording
        elif isinstance(steps_or_recording, dict):
            if isinstance(steps_or_recording.get("steps"), list):
                raw_items = steps_or_recording["steps"]
            elif isinstance(steps_or_recording.get("events"), list):
                raw_items = steps_or_recording["events"]
            elif isinstance(steps_or_recording.get("turns"), list):
                raw_items = steps_or_recording["turns"]
            else:
                raise ValueError("Recording dict must contain a 'steps', 'events', or 'turns' list")
        else:
            raise TypeError(f"Unsupported macro source type: {type(steps_or_recording).__name__}")

        compiled_steps: list[dict[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            if "tool" in item:
                compiled_steps.append(_json_safe(item))
            elif isinstance(item.get("action"), dict):
                act = dict(item["action"])
                tool = str(act.pop("action", None) or act.pop("kind", None) or act.pop("tool", "click"))
                step_dict: dict[str, Any] = {"tool": tool, "args": act}
                for passthrough in ("template_b64", "wait_for", "expect", "timeout_ms"):
                    if passthrough in item:
                        step_dict[passthrough] = item[passthrough]
                compiled_steps.append(_json_safe(step_dict))
            else:
                compiled_steps.append(_json_safe(item))

        param_list: list[str] = []
        seen: set[str] = set()
        if params:
            for p in params:
                p_str = str(p).strip()
                if p_str and p_str not in seen:
                    seen.add(p_str)
                    param_list.append(p_str)
        _collect_params(compiled_steps, param_list, seen)

        return {
            "version": 1,
            "name": str(name),
            "params": param_list,
            "steps": compiled_steps,
        }

    async def _try_self_heal(
        self,
        step: dict[str, Any],
        *,
        hwnd: int | None,
        backend: str,
    ) -> tuple[bool, str | None, Any]:
        args = _extract_step_args(step)
        target_name = args.get("name") or args.get("target") or step.get("name") or step.get("target")
        template_b64 = step.get("template_b64") or args.get("template_b64")

        # Fallback 1: OCR click_text if target name is available.
        click_text_fn = getattr(self.sdk, "click_text", None)
        if target_name and callable(click_text_fn):
            kw = _filter_kwargs(click_text_fn, {"hwnd": hwnd, "backend": backend})
            res = await _maybe_await(click_text_fn(str(target_name), **kw))
            healed_ok = bool(res.get("ok", True)) if isinstance(res, dict) else bool(res)
            if healed_ok:
                return True, "click_text", res

        # Fallback 2: Visual template matching if template_b64 is attached to the step.
        find_tmpl_fn = getattr(self.sdk, "find_template", None)
        if template_b64 and callable(find_tmpl_fn):
            kw = _filter_kwargs(find_tmpl_fn, {"hwnd": hwnd, "backend": backend, "max_matches": 1})
            raw_matches = await _maybe_await(find_tmpl_fn(template_b64, **kw))
            if isinstance(raw_matches, dict):
                matches = raw_matches.get("matches") or []
            elif isinstance(raw_matches, list):
                matches = raw_matches
            else:
                matches = []
            if matches:
                best = matches[0]
                cx = int(best["center_x"])
                cy = int(best["center_y"])
                click_step = {"tool": "click", "args": {"x": cx, "y": cy}}
                click_res = await self.sdk.run_steps([click_step], hwnd=hwnd, backend=backend)
                healed_ok = bool(click_res.get("ok", True)) if isinstance(click_res, dict) else bool(click_res)
                if healed_ok:
                    return True, "find_template", {"match": best, "click": click_res}

        return False, None, None

    async def replay_macro(
        self,
        macro: dict[str, Any],
        *,
        hwnd: int | None = None,
        backend: str = "auto",
        params: dict[str, Any] | None = None,
        self_heal: bool = True,
    ) -> dict[str, Any]:
        """Replay a compiled macro with ``{{param}}`` substitution and optional find-phase self-healing."""
        t0 = time.perf_counter()
        raw_steps = list(macro.get("steps") or [])
        resolved_steps: list[dict[str, Any]] = _substitute_params(raw_steps, params or {})
        total = len(resolved_steps)
        if total == 0:
            return {
                "ok": True,
                "steps_executed": 0,
                "steps_total": 0,
                "healed_steps": [],
                "total_ms": 0.0,
                "results": [],
            }

        all_results: list[dict[str, Any]] = []
        healed_steps: list[dict[str, Any]] = []
        idx = 0
        ok = True

        while idx < total:
            remaining = resolved_steps[idx:]
            batch = await self.sdk.run_steps(remaining, hwnd=hwnd, backend=backend)
            batch_results = list(batch.get("results") or []) if isinstance(batch, dict) else []
            batch_ok = bool(batch.get("ok", False)) if isinstance(batch, dict) else bool(batch)

            if batch_ok:
                for rel_i, item in enumerate(batch_results):
                    entry = dict(item)
                    entry["step"] = idx + int(item.get("step", rel_i))
                    all_results.append(entry)
                if not batch_results:
                    for off in range(len(remaining)):
                        all_results.append({"step": idx + off, "ok": True})
                break

            # Identify failed step relative to `remaining`.
            failed_rel: int | None = batch.get("failed_step") if isinstance(batch, dict) else None
            failed_phase: str | None = batch.get("failed_phase") if isinstance(batch, dict) else None
            if failed_rel is None:
                for rel_i, item in enumerate(batch_results):
                    if not item.get("ok", False):
                        failed_rel = rel_i
                        failed_phase = failed_phase or item.get("phase")
                        break
            elif failed_phase is None and 0 <= failed_rel < len(batch_results):
                failed_phase = batch_results[failed_rel].get("phase")

            # Record all steps that succeeded prior to the failure.
            cutoff = int(failed_rel) if failed_rel is not None else len(batch_results)
            for rel_i, item in enumerate(batch_results[:cutoff]):
                entry = dict(item)
                entry["step"] = idx + int(item.get("step", rel_i))
                all_results.append(entry)

            if self_heal and failed_rel is not None and failed_phase == "find":
                abs_idx = idx + int(failed_rel)
                if 0 <= abs_idx < total:
                    healed_ok, method, heal_res = await self._try_self_heal(
                        resolved_steps[abs_idx],
                        hwnd=hwnd,
                        backend=backend,
                    )
                    if healed_ok:
                        healed_steps.append(
                            {
                                "step": abs_idx,
                                "method": method,
                                "result": heal_res,
                            }
                        )
                        all_results.append(
                            {
                                "step": abs_idx,
                                "ok": True,
                                "healed": True,
                                "heal_method": method,
                                "result": heal_res,
                            }
                        )
                        idx = abs_idx + 1
                        continue

            # Unhealed failure: preserve failed step report and stop.
            if failed_rel is not None and 0 <= int(failed_rel) < len(batch_results):
                entry = dict(batch_results[int(failed_rel)])
                entry["step"] = idx + int(entry.get("step", failed_rel))
                all_results.append(entry)
            else:
                all_results.append(
                    {
                        "step": idx + (int(failed_rel) if failed_rel is not None else 0),
                        "ok": False,
                        "phase": failed_phase,
                        "error": batch.get("error") if isinstance(batch, dict) else "run_steps failed",
                    }
                )
            ok = False
            break

        return {
            "ok": ok,
            "steps_executed": len(all_results),
            "steps_total": total,
            "healed_steps": healed_steps,
            "total_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "results": all_results,
        }


__all__ = ["MacroEngine", "ParallelOrchestrator", "WindowWatcher"]
