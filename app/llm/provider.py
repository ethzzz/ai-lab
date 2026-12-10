"""聊天与 Agent 模型抽象：支持流式对话与 OpenAI Tool Calling 单步推理。"""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, AsyncIterator


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str  # 原始 JSON 字符串（便于校验失败时原样回传给模型自修）


@dataclass
class TurnResult:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = ""

    def to_assistant_message(self) -> dict[str, Any]:
        """转换为可直接追加进 messages 历史的 OpenAI assistant 消息。"""
        msg: dict[str, Any] = {"role": "assistant", "content": self.content or None}
        if self.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": tc.arguments},
                }
                for tc in self.tool_calls
            ]
        return msg


class ChatProvider(ABC):
    """消息格式沿用 OpenAI 约定（兼容 tool_calls 与 role='tool'）。"""

    name: str = "base"

    @abstractmethod
    async def chat_stream(
        self, messages: list[dict], usage_out: dict | None = None, enable_thinking: bool = True
    ) -> AsyncIterator[str]:
        """按序产出增量文本片段（delta）；usage_out 非空时由实现回填 token 用量。"""
        raise NotImplementedError

    async def chat_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        usage_out: dict | None = None,
        enable_thinking: bool = False,
    ) -> TurnResult:
        """单轮 Agent 推理（支持 Function Calling / Tool Use）。"""
        raise NotImplementedError
