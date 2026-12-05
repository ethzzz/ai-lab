"""Agent 工作台 API：/api/agent/*（工具元数据、SSE 多步执行、历史轨迹回放 CRUD）。"""
from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .. import quota
from ..config import get_settings
from ..llm.qwen import QwenProvider
from ..security import get_c_user, guard
from . import runner, store
from .tools import PRESET_TASKS, TOOLS

log = logging.getLogger("ai-lab.agent")

router = APIRouter(prefix="/api/agent", tags=["agent"])

MAX_TASK_LEN = 2000
_provider: QwenProvider | None = None


def _get_provider() -> QwenProvider:
    global _provider
    if _provider is None:
        _provider = QwenProvider()
    return _provider


@router.get("/tools")
async def list_tools(req: Request):
    """返回可用工具清单（含 JSON Schema）与预设多步演练任务。"""
    denied = guard(req)
    if denied:
        return denied
    return {
        "model": get_settings().llm_model,
        "tools": [t.to_public_meta() for t in TOOLS],
        "presets": PRESET_TASKS,
    }


@router.post("/run")
async def run_agent(req: Request):
    """启动一次 ReAct 多步任务，通过 SSE 实时推送推理、工具调用、观测与最终回答。"""
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    if uid is None:
        return JSONResponse({"error": "需要 C 端账号登录后使用"}, status_code=401)

    body = await req.json()
    task = str(body.get("task") or "").strip()
    if not task:
        return JSONResponse({"error": "请输入要执行的任务目标"}, status_code=400)
    if len(task) > MAX_TASK_LEN:
        return JSONResponse({"error": f"任务描述过长（>{MAX_TASK_LEN} 字）"}, status_code=400)

    raw_tools = body.get("enabled_tools")
    enabled_tools = [str(x) for x in raw_tools] if isinstance(raw_tools, list) else None
    max_steps = int(body.get("max_steps") or 5)
    system_prompt = str(body.get("system_prompt") or "").strip()[:1000]

    # 按单次任务预占 1 次请求配额；多步循环内的全部 Token 在流结束时累计入账
    try:
        quota.reserve(uid)
    except quota.QuotaExceeded as e:
        return JSONResponse({"error": str(e)}, status_code=429)

    state: dict[str, Any] = {}
    provider = _get_provider()

    async def event_stream():
        try:
            async for ev in runner.run_react_loop(
                provider=provider,
                uid=uid,
                task=task,
                enabled_tool_names=enabled_tools,
                max_steps=max_steps,
                custom_system=system_prompt,
                state_out=state,
            ):
                if ev.get("type") == "done":
                    rid = store.create(
                        uid=uid,
                        task=task,
                        system_prompt=system_prompt,
                        enabled_tools=state.get("enabled_tools", []),
                        steps=state.get("steps", []),
                        answer=state.get("answer", ""),
                        status="done",
                        steps_count=int(state.get("steps_count") or 0),
                        tool_calls_count=int(state.get("tool_calls_count") or 0),
                        total_ms=int(state.get("total_ms") or 0),
                        usage=state.get("usage", {}),
                        model=get_settings().llm_model,
                    )
                    ev = {**ev, "id": rid}
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
        except Exception as e:
            if state.get("steps"):
                try:
                    store.create(
                        uid=uid,
                        task=task,
                        system_prompt=system_prompt,
                        enabled_tools=state.get("enabled_tools", []),
                        steps=state.get("steps", []),
                        answer=state.get("answer", ""),
                        status="error",
                        steps_count=int(state.get("steps_count") or 0),
                        tool_calls_count=int(state.get("tool_calls_count") or 0),
                        total_ms=int(state.get("total_ms") or 0),
                        usage=state.get("usage", {}),
                        model=get_settings().llm_model,
                    )
                except Exception:
                    pass
            yield f"data: {json.dumps({'type': 'error', 'error': str(e)}, ensure_ascii=False)}\n\n"
        finally:
            try:
                usage = state.get("usage") or {}
                quota.record_tokens(
                    uid,
                    usage,
                    task,
                    str(state.get("answer") or ""),
                )
            except Exception as e:
                log.warning("记录 Agent 用量失败：%s", e)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/history")
async def history(req: Request):
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    assert uid is not None
    return {"items": store.list_items(uid)}


@router.get("/history/{rid}")
async def history_detail(req: Request, rid: int):
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    assert uid is not None
    item = store.get(rid, uid)
    if item is None:
        return JSONResponse({"error": "记录不存在"}, status_code=404)
    return item


@router.delete("/history/{rid}")
async def history_delete(req: Request, rid: int):
    denied = guard(req)
    if denied:
        return denied
    uid = get_c_user(req)
    assert uid is not None
    store.delete(rid, uid)
    return {"ok": True}
