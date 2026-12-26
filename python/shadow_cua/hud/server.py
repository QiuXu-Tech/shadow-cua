"""FastAPI + WebSocket control console for Shadow-CUA HUD.

Endpoints:
    GET  /
    GET  /api/health
    GET  /api/windows
    POST /api/observe
    POST /api/ocr
    POST /api/parallel_steps
    POST /api/macro/replay
    POST /api/task/start
    POST /api/task/steer
    POST /api/task/pause
    POST /api/task/resume
    POST /api/task/stop
    POST /api/safety/approve/{approval_id}
    POST /api/safety/reject/{approval_id}
    WS   /ws/stream
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from shadow_cua.sdk import ShadowCUA

logger = logging.getLogger("shadow_cua.hud")

STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_HTML = STATIC_DIR / "index.html"


class ObserveRequest(BaseModel):
    hwnd: int | None = None
    backend: str = "auto"
    url: str | None = None
    include_som: bool = True
    include_image: bool = True
    prefer_fast_win32: bool = True
    use_cache: bool = False


class OcrRequest(BaseModel):
    hwnd: int | None = None
    lang: str = "auto"
    region: list[int] | None = None
    prefer_wgc: bool = True


class ParallelStepsRequest(BaseModel):
    jobs: list[dict[str, Any]] = Field(default_factory=list)
    max_concurrency: int = Field(default=6, ge=1, le=32)


class MacroReplayRequest(BaseModel):
    macro: dict[str, Any] = Field(default_factory=dict)
    hwnd: int | None = None
    backend: str = "auto"
    params: dict[str, Any] | None = None
    self_heal: bool = True


class TaskStartRequest(BaseModel):
    goal: str
    hwnd: int | None = None
    backend: str = "auto"
    url: str | None = None
    max_steps: int = Field(default=20, ge=1, le=200)


class SteerRequest(BaseModel):
    message: str


class HudState:
    """In-memory runtime coordinator for the HUD Web Console."""

    def __init__(self, cua: ShadowCUA | None = None) -> None:
        self.cua = cua or ShadowCUA(
            approval_callback=self.request_approval,
            on_approval_event=self._on_safety_event,
        )
        if self.cua.approval_callback is None:
            self.cua.approval_callback = self.request_approval
        self.cua.safety._on_approval_event = self._on_safety_event
        self.clients: set[WebSocket] = set()
        self.task_handle: asyncio.Task[Any] | None = None
        self.task_status: str = "idle"  # idle|running|paused|completed|failed|stopped
        self.task_goal: str = ""
        self.task_error: str | None = None
        self.last_observation: dict[str, Any] | None = None
        self.last_ocr: dict[str, Any] | None = None
        self.last_ocr_ms: float = 0.0
        self.pending_approvals: dict[str, dict[str, Any]] = {}
        self._approval_futures: dict[str, asyncio.Future[bool]] = {}
        self._steering_log: list[dict[str, Any]] = []

    async def start(self) -> None:
        await self.cua.start()
        self.cua.add_event_listener(self._on_cua_event)

    async def shutdown(self) -> None:
        if self.task_handle and not self.task_handle.done():
            self.task_handle.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.task_handle
        for fut in list(self._approval_futures.values()):
            if not fut.done():
                fut.set_result(False)
        self._approval_futures.clear()
        self.pending_approvals.clear()
        self.cua.remove_event_listener(self._on_cua_event)
        await self.cua.close()

    async def _on_safety_event(self, event: dict[str, Any]) -> None:
        await self.broadcast_snapshot()

    async def _on_cua_event(self, event: dict[str, Any]) -> None:
        etype = event.get("type")
        if etype == "observation" and isinstance(event.get("observation"), dict):
            self.last_observation = event["observation"]
        await self.broadcast_snapshot()

    async def request_approval(self, decision: Any, action: Any) -> bool:
        approval_id = uuid.uuid4().hex[:10]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()

        decision_data = decision.model_dump() if hasattr(decision, "model_dump") else {"raw": str(decision)}
        action_data = action.model_dump() if hasattr(action, "model_dump") else {"raw": str(action)}

        self.pending_approvals[approval_id] = {
            "id": approval_id,
            "created_at": time.time(),
            "decision": decision_data,
            "action": action_data,
            "risk": decision_data.get("risk", "high_risk"),
            "reason": decision_data.get("reason", "High-risk action requires approval"),
        }
        self._approval_futures[approval_id] = fut
        await self.broadcast_snapshot()
        try:
            return await asyncio.wait_for(fut, timeout=120.0)
        except asyncio.TimeoutError:
            return False
        finally:
            self.pending_approvals.pop(approval_id, None)
            self._approval_futures.pop(approval_id, None)
            await self.broadcast_snapshot()

    def resolve_approval(self, approval_id: str, approved: bool) -> bool:
        fut = self._approval_futures.get(approval_id)
        if fut is not None:
            if not fut.done():
                fut.set_result(approved)
            self.pending_approvals.pop(approval_id, None)
            return True
        return self.cua.safety.resolve_approval(approval_id, approved)

    def _combined_approvals(self) -> list[dict[str, Any]]:
        items = list(self.pending_approvals.values())
        for p in self.cua.safety.pending_approvals():
            pid = p.get("approval_id")
            if pid and pid not in self.pending_approvals:
                items.append(
                    {
                        "id": pid,
                        "created_at": p.get("created_at_ms", 0) / 1000.0,
                        "risk": p.get("risk", "high_risk"),
                        "reason": p.get("reason", ""),
                        "action": {"summary": p.get("action_summary", "")},
                    }
                )
        return items

    def snapshot(self) -> dict[str, Any]:
        obs = self.last_observation or {}
        meta = obs.get("metadata") or {}
        elements = obs.get("elements") or []
        tree_source = str(
            meta.get("tree_source")
            or getattr(self.cua, "_last_tree_source", "")
            or obs.get("backend")
            or "-"
        )
        return {
            "type": "snapshot",
            "ts": time.time(),
            "task": {
                "status": self.task_status,
                "goal": self.task_goal,
                "error": self.task_error,
                "steering": self._steering_log[-10:],
            },
            "frame": {
                "hwnd": obs.get("hwnd"),
                "backend": obs.get("backend"),
                "tree_source": tree_source,
                "width": obs.get("width", 0),
                "height": obs.get("height", 0),
                "orig_width": obs.get("orig_width", 0),
                "orig_height": obs.get("orig_height", 0),
                "scale_x": obs.get("scale_x", 1.0),
                "scale_y": obs.get("scale_y", 1.0),
                "frame_hash": obs.get("frame_hash", ""),
                "capture_ms": obs.get("capture_ms", 0.0),
                "tree_ms": obs.get("tree_ms", 0.0),
                "ocr_ms": self.last_ocr_ms,
                "image_b64": obs.get("image_b64"),
                "som_image_b64": obs.get("som_image_b64"),
                "som_manifest": obs.get("som_manifest"),
                "elements": elements[:150],
            },
            "v3": {
                "tree_source": tree_source,
                "ocr_ms": self.last_ocr_ms,
                "ocr": self.last_ocr,
            },
            "latency": self.cua.latency_summary(),
            "sentinel": self.cua.interference_summary(),
            "approvals": self._combined_approvals(),
        }

    async def broadcast_snapshot(self) -> None:
        if not self.clients:
            return
        payload = self.snapshot()
        dead: list[WebSocket] = []
        for ws in list(self.clients):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    def _interrupt_call(self, method_names: tuple[str, ...], *args: Any) -> bool:
        ctrl = self.cua.interrupt
        if ctrl is None:
            return False
        for name in method_names:
            fn = getattr(ctrl, name, None)
            if callable(fn):
                res = fn(*args)
                if inspect.isawaitable(res):
                    asyncio.create_task(res)
                return True
        return False


def create_app(cua: ShadowCUA | None = None) -> FastAPI:
    state = HudState(cua=cua)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        await state.start()
        try:
            yield
        finally:
            await state.shutdown()

    fastapi_app = FastAPI(
        title="Shadow-CUA HUD",
        version="0.1.0",
        lifespan=lifespan,
    )
    fastapi_app.state.hud = state

    @fastapi_app.get("/")
    async def index() -> FileResponse:
        if not INDEX_HTML.is_file():
            raise HTTPException(status_code=404, detail="HUD index.html missing")
        return FileResponse(INDEX_HTML, media_type="text/html; charset=utf-8")

    @fastapi_app.get("/api/health")
    async def health() -> JSONResponse:
        ping = await state.cua.ping()
        return JSONResponse(
            {
                "ok": True,
                "service": "shadow-cua-hud",
                "version": "3.0.0",
                "task_status": state.task_status,
                "native": ping,
                "sentinel": state.cua.interference_summary(),
                "latency": state.cua.latency_summary(),
                "recording": state.cua.get_recording_state(),
                "pending_approvals": len(state._combined_approvals()),
                "ws_clients": len(state.clients),
            }
        )

    @fastapi_app.get("/api/health_report")
    async def api_health_report() -> JSONResponse:
        return JSONResponse(await state.cua.health_report())

    @fastapi_app.post("/api/run_steps")
    async def api_run_steps(payload: dict[str, Any]) -> JSONResponse:
        res = await state.cua.run_steps(
            payload.get("steps") or [],
            hwnd=payload.get("hwnd"),
            app=payload.get("app"),
            window=payload.get("window"),
            backend=payload.get("backend", "auto"),
            delivery_mode=payload.get("delivery_mode", "background"),
            foreground_fallback=bool(payload.get("foreground_fallback", False)),
            observe=payload.get("observe"),
        )
        return JSONResponse(res)

    @fastapi_app.post("/api/recording/start")
    async def api_recording_start(payload: dict[str, Any]) -> JSONResponse:
        out_dir = payload.get("output_dir") or "recordings/hud"
        res = state.cua.start_recording(
            out_dir,
            redact_values=bool(payload.get("redact_values", True)),
            record_video=bool(payload.get("record_video", False)),
        )
        return JSONResponse(res)

    @fastapi_app.post("/api/recording/stop")
    async def api_recording_stop() -> JSONResponse:
        return JSONResponse(state.cua.stop_recording())

    @fastapi_app.get("/api/windows")
    async def windows(include_hidden: bool = False) -> JSONResponse:
        items = await state.cua.list_windows(include_hidden=include_hidden)
        return JSONResponse({"windows": [w.model_dump() for w in items], "count": len(items)})

    @fastapi_app.post("/api/observe")
    async def observe(req: ObserveRequest) -> JSONResponse:
        if req.backend == "cdp":
            if req.url:
                await state.cua.browser_open(req.url)
            obs = await state.cua.browser_observe(
                include_som=req.include_som,
                include_image=req.include_image,
            )
        else:
            obs = await state.cua.observe(
                hwnd=req.hwnd,
                include_som=req.include_som,
                include_image=req.include_image,
                prefer_fast_win32=req.prefer_fast_win32,
                use_cache=req.use_cache,
            )
        data = obs.model_dump()
        state.last_observation = data
        await state.broadcast_snapshot()
        return JSONResponse(data)

    @fastapi_app.post("/api/ocr")
    async def api_ocr(req: OcrRequest) -> JSONResponse:
        try:
            res = await state.cua.ocr_window(
                hwnd=req.hwnd,
                region=req.region,
                lang=req.lang,
                prefer_wgc=req.prefer_wgc,
            )
        except Exception as exc:
            return JSONResponse(
                {
                    "ok": False,
                    "error": str(exc),
                    "lines": [],
                    "word_count": 0,
                    "ocr_ms": 0.0,
                },
                status_code=400,
            )
        state.last_ocr = res
        state.last_ocr_ms = float(res.get("ocr_ms", 0.0) or 0.0)
        await state.broadcast_snapshot()
        return JSONResponse({"ok": True, **res})

    @fastapi_app.post("/api/parallel_steps")
    async def api_parallel_steps(req: ParallelStepsRequest) -> JSONResponse:
        res = await state.cua.parallel_steps(
            req.jobs,
            max_concurrency=req.max_concurrency,
        )
        return JSONResponse(res)

    @fastapi_app.post("/api/macro/replay")
    async def api_macro_replay(req: MacroReplayRequest) -> JSONResponse:
        res = await state.cua.replay_macro(
            req.macro,
            hwnd=req.hwnd,
            backend=req.backend,  # type: ignore[arg-type]
            params=req.params,
            self_heal=req.self_heal,
        )
        return JSONResponse(res)

    @fastapi_app.post("/api/task/start")
    async def task_start(req: TaskStartRequest) -> JSONResponse:
        if state.task_handle and not state.task_handle.done():
            raise HTTPException(status_code=409, detail="A task is already running.")

        state.task_goal = req.goal
        state.task_status = "running"
        state.task_error = None

        async def _runner() -> None:
            try:
                if req.backend == "cdp" and req.url:
                    await state.cua.browser_open(req.url)
                await state.cua.run_task(
                    req.goal,
                    hwnd=req.hwnd,
                    backend=req.backend,
                    max_steps=req.max_steps,
                )
                if state.task_status not in ("stopped",):
                    state.task_status = "completed"
            except asyncio.CancelledError:
                state.task_status = "stopped"
                raise
            except Exception as exc:
                state.task_status = "failed"
                state.task_error = str(exc)
            finally:
                await state.broadcast_snapshot()

        state.task_handle = asyncio.create_task(_runner())
        await state.broadcast_snapshot()
        return JSONResponse({"ok": True, "status": state.task_status, "goal": req.goal})

    @fastapi_app.post("/api/task/steer")
    async def task_steer(req: SteerRequest) -> JSONResponse:
        state._steering_log.append({"ts": time.time(), "message": req.message})
        delivered = state._interrupt_call(("inject_steering", "steer", "push_steering", "send_steering"), req.message)
        await state.broadcast_snapshot()
        return JSONResponse({"ok": True, "delivered": delivered, "message": req.message})

    @fastapi_app.post("/api/task/pause")
    async def task_pause() -> JSONResponse:
        state.task_status = "paused"
        delivered = state._interrupt_call(("pause", "request_pause"))
        await state.broadcast_snapshot()
        return JSONResponse({"ok": True, "status": state.task_status, "delivered": delivered})

    @fastapi_app.post("/api/task/resume")
    async def task_resume() -> JSONResponse:
        state.task_status = "running"
        delivered = state._interrupt_call(("resume", "clear_pause"))
        await state.broadcast_snapshot()
        return JSONResponse({"ok": True, "status": state.task_status, "delivered": delivered})

    @fastapi_app.post("/api/task/stop")
    async def task_stop() -> JSONResponse:
        state.task_status = "stopped"
        delivered = state._interrupt_call(("abort", "stop", "request_stop"))
        if state.task_handle and not state.task_handle.done():
            state.task_handle.cancel()
        await state.broadcast_snapshot()
        return JSONResponse({"ok": True, "status": state.task_status, "delivered": delivered})

    @fastapi_app.post("/api/safety/approve/{approval_id}")
    async def safety_approve(approval_id: str) -> JSONResponse:
        resolved = state.resolve_approval(approval_id, True)
        if not resolved:
            raise HTTPException(status_code=404, detail=f"Approval {approval_id} not found")
        await state.broadcast_snapshot()
        return JSONResponse({"ok": True, "id": approval_id, "approved": True})

    @fastapi_app.post("/api/safety/reject/{approval_id}")
    async def safety_reject(approval_id: str) -> JSONResponse:
        resolved = state.resolve_approval(approval_id, False)
        if not resolved:
            raise HTTPException(status_code=404, detail=f"Approval {approval_id} not found")
        await state.broadcast_snapshot()
        return JSONResponse({"ok": True, "id": approval_id, "approved": False})

    @fastapi_app.websocket("/ws/stream")
    async def ws_stream(ws: WebSocket) -> None:
        await ws.accept()
        state.clients.add(ws)
        try:
            await ws.send_json(state.snapshot())
            while True:
                msg = await ws.receive_json()
                action = msg.get("action")
                if action == "steer" and msg.get("message"):
                    state._steering_log.append({"ts": time.time(), "message": msg["message"]})
                    state._interrupt_call(("steer", "inject_steering", "push_steering"), msg["message"])
                    await state.broadcast_snapshot()
                elif action == "pause":
                    state.task_status = "paused"
                    state._interrupt_call(("pause", "request_pause"))
                    await state.broadcast_snapshot()
                elif action == "resume":
                    state.task_status = "running"
                    state._interrupt_call(("resume", "clear_pause"))
                    await state.broadcast_snapshot()
                elif action == "stop":
                    state.task_status = "stopped"
                    state._interrupt_call(("stop", "abort", "request_stop"))
                    if state.task_handle and not state.task_handle.done():
                        state.task_handle.cancel()
                    await state.broadcast_snapshot()
                elif action == "refresh":
                    await ws.send_json(state.snapshot())
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.debug("ws error: %s", exc)
        finally:
            state.clients.discard(ws)

    return fastapi_app


app = create_app()
