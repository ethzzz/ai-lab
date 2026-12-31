"""AI Lab 共享的 Model Gateway 项目客户端。"""
from functools import lru_cache
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

from openai import AsyncOpenAI
from openai.types.completion_usage import CompletionUsage

from ..config import get_settings
from .provider import ChatProvider, ToolCall, TurnResult

DEFAULT_MODEL_ALIAS = "ai-chat"


class ModelGatewayProvider(ChatProvider):
    name = "model-gateway"

    def __init__(
        self,
        base_url: str,
        project_key: str,
        model_alias: str = DEFAULT_MODEL_ALIAS,
        timeout_sec: float = 300.0,
    ) -> None:
        self._base_url = base_url.strip().rstrip("/")
        self._project_key = project_key.strip()
        self.model = model_alias.strip() or DEFAULT_MODEL_ALIAS
        self._timeout_sec = timeout_sec if timeout_sec > 0 else 300.0
        self._client: AsyncOpenAI | None = None

    def _connection(self) -> AsyncOpenAI:
        try:
            url = urlsplit(self._base_url)
            valid = (
                url.scheme in {"http", "https"}
                and url.hostname
                and url.username is None
                and not url.query
                and not url.fragment
                and url.path.endswith("/v1")
            )
        except ValueError:
            valid = False
        if not valid or not self._project_key:
            raise RuntimeError("未配置 model-gateway 项目连接")
        if self._client is None:
            self._client = AsyncOpenAI(
                base_url=self._base_url,
                api_key=self._project_key,
                timeout=self._timeout_sec,
                max_retries=0,
            )
        return self._client

    async def chat_stream(
        self,
        messages: list[dict],
        usage_out: dict | None = None,
        enable_thinking: bool = True,
    ) -> AsyncIterator[str]:
        options: dict[str, Any] = _options(enable_thinking)
        if usage_out is not None:
            options["stream_options"] = {"include_usage": True}
        stream = await self._connection().chat.completions.create(
            model=self.model, messages=messages, stream=True, **options,
        )
        finished = False
        async with stream:
            async for chunk in stream:
                _record_usage(getattr(chunk, "usage", None), usage_out)
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                finished = finished or bool(choice.finish_reason)
                if choice.delta.content:
                    yield choice.delta.content
        if not finished:
            raise RuntimeError("模型流式响应提前结束")

    async def chat_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        usage_out: dict | None = None,
        enable_thinking: bool = False,
    ) -> TurnResult:
        options = _options(enable_thinking)
        if tools:
            options["tools"] = tools
            if tool_choice is not None:
                options["tool_choice"] = tool_choice
        response = await self._connection().chat.completions.create(
            model=self.model, messages=messages, stream=False, **options,
        )
        _record_usage(response.usage, usage_out)
        if not response.choices:
            raise RuntimeError("网关返回的模型响应格式无效")
        choice = response.choices[0]
        message = choice.message
        calls = [
            ToolCall(id=call.id or "", name=call.function.name or "", arguments=call.function.arguments or "{}")
            for call in message.tool_calls or []
            if getattr(call, "function", None) is not None
        ]
        return TurnResult(content=message.content or "", tool_calls=calls, finish_reason=choice.finish_reason or "")


def _options(enable_thinking: bool) -> dict[str, Any]:
    return {} if enable_thinking else {"extra_body": {"enable_thinking": False}}


def _extract_cached_tokens(usage: CompletionUsage) -> int:
    """兼容 OpenAI (`prompt_tokens_details.cached_tokens`) 与 DeepSeek (`prompt_cache_hit_tokens`)。"""
    details = getattr(usage, "prompt_tokens_details", None)
    if details is not None:
        val = getattr(details, "cached_tokens", None)
        if val is None and isinstance(details, dict):
            val = details.get("cached_tokens")
        if val:
            return int(val)
    extra = getattr(usage, "model_extra", None)
    if isinstance(extra, dict):
        hit = extra.get("prompt_cache_hit_tokens") or extra.get("cached_tokens")
        if hit:
            return int(hit)
    direct = getattr(usage, "prompt_cache_hit_tokens", None)
    return int(direct) if direct else 0


def _record_usage(usage: CompletionUsage | None, output: dict | None) -> None:
    if usage is not None and output is not None:
        output.update(
            prompt_tokens=usage.prompt_tokens or 0,
            completion_tokens=usage.completion_tokens or 0,
            total_tokens=usage.total_tokens or 0,
            cached_tokens=_extract_cached_tokens(usage),
        )


def get_model_alias() -> str:
    return (get_settings().model_gateway_model or "").strip() or DEFAULT_MODEL_ALIAS


@lru_cache
def get_model_provider() -> ModelGatewayProvider:
    settings = get_settings()
    return ModelGatewayProvider(
        settings.model_gateway_base_url,
        settings.model_gateway_project_key,
        settings.model_gateway_model,
        settings.model_gateway_timeout_sec,
    )


@lru_cache
def get_fast_model_provider(model_alias: str | None = None) -> ModelGatewayProvider:
    """获取高速轻量模型客户端（如 glm-4.7-flash），用于查询改写、Listwise 精排与记忆抽取。"""
    settings = get_settings()
    alias = (model_alias or settings.study_fast_model or settings.model_gateway_model or DEFAULT_MODEL_ALIAS).strip()
    return ModelGatewayProvider(
        settings.model_gateway_base_url,
        settings.model_gateway_project_key,
        alias,
        timeout_sec=20.0,
    )
