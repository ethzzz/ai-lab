"""OpenAI 兼容 Embedding 客户端适配器（支持 model-gateway 或独立向量端点，未配置时优雅降级）。"""
from __future__ import annotations

import logging
from typing import Sequence

from ..config import get_settings

log = logging.getLogger("ai-lab.study.embed")


class EmbeddingClient:
    """按批调用 /v1/embeddings；未配置 STUDY_EMBED_MODEL 时 is_enabled() 返回 False。"""

    def __init__(
        self,
        *,
        model: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        batch_size: int = 32,
        timeout_sec: float = 60.0,
    ) -> None:
        s = get_settings()
        self.model = (model if model is not None else s.study_embed_model).strip()
        self.base_url = (
            (base_url if base_url is not None else s.study_embed_base_url).strip()
            or s.model_gateway_base_url.strip()
        ).rstrip("/")
        self.api_key = (
            (api_key if api_key is not None else s.study_embed_api_key).strip()
            or s.model_gateway_project_key.strip()
        )
        self.batch_size = max(1, batch_size)
        self.timeout_sec = timeout_sec

    def is_enabled(self) -> bool:
        return bool(self.model and self.base_url and self.api_key)

    def embed_sync(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        if not self.is_enabled():
            raise RuntimeError("Embedding 未配置（请设置 STUDY_EMBED_MODEL）")
        from openai import OpenAI

        client = OpenAI(base_url=self.base_url, api_key=self.api_key, timeout=self.timeout_sec, max_retries=1)
        out: list[list[float]] = []
        for i in range(0, len(texts), self.batch_size):
            batch = [t[:6000] for t in texts[i : i + self.batch_size]]
            resp = client.embeddings.create(model=self.model, input=batch)
            ordered = sorted(resp.data, key=lambda d: d.index)
            out.extend([list(item.embedding) for item in ordered])
        return out

    async def embed_one(self, text: str) -> list[float] | None:
        if not self.is_enabled():
            return None
        from openai import AsyncOpenAI

        client = AsyncOpenAI(
            base_url=self.base_url,
            api_key=self.api_key,
            timeout=min(self.timeout_sec, 15.0),
            max_retries=0,
        )
        try:
            resp = await client.embeddings.create(model=self.model, input=text[:4000])
            if resp.data:
                return list(resp.data[0].embedding)
        except Exception as e:
            log.warning("在线 Embedding 调用失败，已自动降级 BM25：%s", e)
        return None
