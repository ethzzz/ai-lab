"""ReAct 多步推理执行引擎：驱动 Thought -> Tool Call -> Observation 循环并产出结构化事件流。"""
from __future__ import annotations

import asyncio
import inspect
import json
import time
from typing import Any, AsyncIterator

from ..llm.provider import ChatProvider
from .tools import TOOL_MAP, TOOLS

DEFAULT_SYSTEM_PROMPT = (
    "你是 Haolo Space 智能工程助手（ReAct Agent）。请遵循以下准则完成复杂任务：\n"
    "1. 当任务涉及事实查询、算术计算、时间推算、字数/哈希统计或网页探测时，优先调用可用工具获取精确结果，禁止凭猜测编造数据；\n"
    "2. 每次发起工具调用时，请先在 content 中用 1~2 句简练中文写出你当前的分析思路与下一步计划（Thought）；\n"
    "3. 如果工具返回错误提示，请根据错误原因修正参数重试或换用其他方式；\n"
    "4. 收集齐所需信息后，直接输出条理清晰、数据准确的最终 Markdown 回答。"
)


def _merge_usage(acc: dict[str, int], delta: dict[str, Any]) -> None:
    acc["prompt_tokens"] = acc.get("prompt_tokens", 0) + int(delta.get("prompt_tokens") or 0)
    acc["completion_tokens"] = acc.get("completion_tokens", 0) + int(delta.get("completion_tokens") or 0)
    acc["total_tokens"] = acc.get("total_tokens", 0) + int(delta.get("total_tokens") or 0)


async def _invoke_tool(name: str, raw_args: str, allowed: set[str], uid: str) -> tuple[bool, str]:
    if name not in allowed:
        return False, json.dumps({"error": f"工具 '{name}' 未启用或不存在，可用工具：{sorted(allowed)}"}, ensure_ascii=False)
    tool = TOOL_MAP.get(name)
    if tool is None:
        return False, json.dumps({"error": f"未知工具：{name}"}, ensure_ascii=False)
    try:
        parsed = json.loads(raw_args) if raw_args.strip() else {}
        if not isinstance(parsed, dict):
            raise ValueError("arguments 必须是 JSON 对象")
    except Exception as e:
        return False, json.dumps({"error": f"工具入参 JSON 解析失败：{e}，请传合法 JSON 对象"}, ensure_ascii=False)

    try:
        if inspect.iscoroutinefunction(tool.fn):
            out = await tool.fn(parsed, uid)
        else:
            out = await asyncio.to_thread(tool.fn, parsed, uid)
            if inspect.isawaitable(out):
                out = await out
        text = str(out)
        if len(text) > 6000:
            text = text[:6000] + "…(已截断)"
        return True, text
    except Exception as e:
        return False, json.dumps({"error": f"工具执行异常：{e}"}, ensure_ascii=False)


async def run_react_loop(
    provider: ChatProvider,
    uid: str,
    task: str,
    enabled_tool_names: list[str] | None = None,
    max_steps: int = 5,
    custom_system: str = "",
    state_out: dict[str, Any] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """执行 ReAct 循环并实时异步产出结构化事件字典。"""
    max_steps = max(1, min(int(max_steps or 5), 8))
    if enabled_tool_names is None:
        selected_tools = list(TOOLS)
    else:
        wanted = set(enabled_tool_names)
        selected_tools = [t for t in TOOLS if t.name in wanted]

    allowed_names = {t.name for t in selected_tools}
    openai_tools = [t.to_openai_schema() for t in selected_tools] if selected_tools else None

    sys_prompt = DEFAULT_SYSTEM_PROMPT
    if custom_system.strip():
        sys_prompt = sys_prompt + "\n\n【用户补充约束】\n" + custom_system.strip()[:1000]

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": task},
    ]

    total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    steps_record: list[dict[str, Any]] = []
    final_answer = ""
    total_tool_calls = 0
    t_start = time.perf_counter()

    if state_out is not None:
        state_out.update(
            {
                "enabled_tools": [t.name for t in selected_tools],
                "steps": steps_record,
                "answer": "",
                "status": "running",
                "steps_count": 0,
                "tool_calls_count": 0,
                "total_ms": 0,
                "usage": total_usage,
            }
        )

    yield {
        "type": "run_start",
        "max_steps": max_steps,
        "enabled_tools": [t.name for t in selected_tools],
    }

    exhausted_with_tools = False

    for step_no in range(1, max_steps + 1):
        yield {"type": "step_start", "step": step_no}
        step_t0 = time.perf_counter()
        step_usage: dict[str, Any] = {}

        turn = await provider.chat_with_tools(
            messages=messages,
            tools=openai_tools,
            usage_out=step_usage,
            enable_thinking=False,
        )
        _merge_usage(total_usage, step_usage)
        llm_ms = round((time.perf_counter() - step_t0) * 1000)

        # 若本轮不再调用任何工具 -> 直接作为最终答案结束循环（省一次重复请求）
        if not turn.tool_calls:
            final_answer = turn.content.strip()
            step_entry: dict[str, Any] = {
                "step": step_no,
                "thought": "",
                "llm_ms": llm_ms,
                "usage": step_usage,
                "calls": [],
                "is_final": True,
            }
            steps_record.append(step_entry)
            if state_out is not None:
                state_out["steps_count"] = len(steps_record)
                state_out["answer"] = final_answer
            yield {
                "type": "final_answer",
                "step": step_no,
                "content": final_answer,
                "elapsed_ms": llm_ms,
                "usage": step_usage,
            }
            exhausted_with_tools = False
            break

        # 本轮触发了工具调用
        thought_text = turn.content.strip()
        step_calls: list[dict[str, Any]] = []
        step_entry = {
            "step": step_no,
            "thought": thought_text,
            "llm_ms": llm_ms,
            "usage": step_usage,
            "calls": step_calls,
            "is_final": False,
        }
        steps_record.append(step_entry)
        if state_out is not None:
            state_out["steps_count"] = len(steps_record)

        if thought_text:
            yield {
                "type": "thought",
                "step": step_no,
                "content": thought_text,
                "elapsed_ms": llm_ms,
                "usage": step_usage,
            }

        messages.append(turn.to_assistant_message())

        for tc in turn.tool_calls:
            total_tool_calls += 1
            if state_out is not None:
                state_out["tool_calls_count"] = total_tool_calls
            yield {
                "type": "tool_call",
                "step": step_no,
                "call_id": tc.id,
                "name": tc.name,
                "arguments": tc.arguments,
            }

            call_t0 = time.perf_counter()
            ok, obs = await _invoke_tool(tc.name, tc.arguments, allowed_names, uid)
            call_ms = round((time.perf_counter() - call_t0) * 1000)

            step_calls.append(
                {
                    "call_id": tc.id,
                    "name": tc.name,
                    "arguments": tc.arguments,
                    "ok": ok,
                    "output": obs,
                    "elapsed_ms": call_ms,
                }
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": obs,
                }
            )
            yield {
                "type": "tool_result",
                "step": step_no,
                "call_id": tc.id,
                "name": tc.name,
                "ok": ok,
                "output": obs,
                "elapsed_ms": call_ms,
            }

        exhausted_with_tools = step_no == max_steps

    # 达到最大推理步数时做一次不带 tools 的收尾归纳，确保用户总能拿到完整结论
    if exhausted_with_tools and not final_answer:
        messages.append(
            {
                "role": "user",
                "content": "已达到最大工具调用步数上限，请基于以上已获取的全部观测数据，直接给出完整总结回答。",
            }
        )
        synth_usage: dict[str, Any] = {}
        chunks: list[str] = []
        async for delta in provider.chat_stream(messages, synth_usage, enable_thinking=False):
            chunks.append(delta)
            yield {"type": "answer_delta", "delta": delta}
        _merge_usage(total_usage, synth_usage)
        final_answer = "".join(chunks).strip()
        if state_out is not None:
            state_out["answer"] = final_answer

    total_ms = round((time.perf_counter() - t_start) * 1000)
    if state_out is not None:
        state_out.update(
            {
                "answer": final_answer,
                "status": "done",
                "steps_count": len(steps_record),
                "tool_calls_count": total_tool_calls,
                "total_ms": total_ms,
            }
        )

    yield {
        "type": "done",
        "steps_used": len(steps_record),
        "tool_calls_count": total_tool_calls,
        "total_ms": total_ms,
        "usage": total_usage,
    }
