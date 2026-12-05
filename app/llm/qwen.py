"""OpenAI 兼容网关实现（支持多 key 故障冷却轮换 + 流式对话 + Tool Calling）。"""
import time
from typing import Any, AsyncIterator

from openai import APIStatusError, AsyncOpenAI

from ..config import get_settings
from .provider import ChatProvider, ToolCall, TurnResult

COOLDOWN_SEC = 30 * 60  # 对齐 notelab-java KeyRing：401/403/429 冷却 30 分钟后自动重试


class QwenProvider(ChatProvider):
    name = "qwen"

    def __init__(self) -> None:
        s = get_settings()
        self.model = s.llm_model
        self._base_url = s.llm_base_url
        self._keys = s.api_key_list()
        # 单密钥保留 SDK 的重试行为，多密钥把重试交给本类轮换。
        options = {"max_retries": 0} if len(self._keys) > 1 else {}
        self._clients = {k: AsyncOpenAI(base_url=self._base_url, api_key=k, **options) for k in self._keys}
        self._unusable_until: dict[str, float] = {}

    def _candidates(self) -> list[str]:
        if not self._keys:
            raise RuntimeError("未配置 AI 模型密钥")
        now = time.monotonic()
        avail = [k for k in self._keys if self._unusable_until.get(k, 0.0) <= now]
        # 全部冷却时兜底尝试第一把，避免永久锁死
        return avail if avail else [self._keys[0]]

    def _should_rotate(self, err: Exception) -> bool:
        return isinstance(err, APIStatusError) and err.status_code in (401, 403, 429)

    def _mark_unusable(self, key: str) -> None:
        self._unusable_until[key] = time.monotonic() + COOLDOWN_SEC

    async def chat_stream(
        self,
        messages: list[dict],
        usage_out: dict | None = None,
        enable_thinking: bool = True,
    ) -> AsyncIterator[str]:
        extra = {} if enable_thinking else {"extra_body": {"enable_thinking": False}}
        options = {"stream_options": {"include_usage": True}} if usage_out is not None else {}
        last_err: Exception | None = None
        for key in self._candidates():
            emitted = False
            try:
                stream = await self._clients[key].chat.completions.create(
                    model=self.model,
                    messages=messages,
                    stream=True,
                    **options,
                    **extra,
                )
                async for chunk in stream:
                    usage = getattr(chunk, "usage", None)
                    if usage_out is not None and usage is not None:
                        usage_out.update(
                            {
                                "prompt_tokens": usage.prompt_tokens or 0,
                                "completion_tokens": usage.completion_tokens or 0,
                                "total_tokens": usage.total_tokens or 0,
                            }
                        )
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta.content
                    if delta:
                        emitted = True
                        yield delta
                return
            except Exception as e:
                if self._should_rotate(e):
                    self._mark_unusable(key)
                    if emitted:
                        raise
                    last_err = e
                    continue
                raise
        if last_err is not None:
            raise last_err

    async def chat_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        usage_out: dict | None = None,
        enable_thinking: bool = False,
    ) -> TurnResult:
        extra: dict[str, Any] = {} if enable_thinking else {"extra_body": {"enable_thinking": False}}
        if tools:
            extra["tools"] = tools
            if tool_choice is not None:
                extra["tool_choice"] = tool_choice

        last_err: Exception | None = None
        for key in self._candidates():
            try:
                resp = await self._clients[key].chat.completions.create(
                    model=self.model,
                    messages=messages,
                    stream=False,
                    **extra,
                )
                if usage_out is not None and resp.usage is not None:
                    usage_out.update(
                        {
                            "prompt_tokens": resp.usage.prompt_tokens or 0,
                            "completion_tokens": resp.usage.completion_tokens or 0,
                            "total_tokens": resp.usage.total_tokens or 0,
                        }
                    )
                choice = resp.choices[0]
                msg = choice.message
                calls: list[ToolCall] = []
                for tc in msg.tool_calls or []:
                    fn = getattr(tc, "function", None)
                    if fn is not None:
                        calls.append(
                            ToolCall(
                                id=tc.id or "",
                                name=fn.name or "",
                                arguments=fn.arguments or "{}",
                            )
                        )
                return TurnResult(
                    content=msg.content or "",
                    tool_calls=calls,
                    finish_reason=choice.finish_reason or "",
                )
            except Exception as e:
                if self._should_rotate(e):
                    self._mark_unusable(key)
                    last_err = e
                    continue
                raise
        assert last_err is not None
        raise last_err
