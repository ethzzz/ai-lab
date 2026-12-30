"""配置：进程环境变量优先，兜底加载 ./.env（密钥不入库）。"""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # 网关入口、项目调用凭据、路由别名与请求超时（与网关 GATEWAY_TIMEOUT_MS=300000 对齐）
    model_gateway_base_url: str = ""
    model_gateway_project_key: str = ""
    model_gateway_model: str = "ai-chat"
    model_gateway_timeout_sec: float = 300.0

    # 每日额度（0 = 不限制）：聊天接口按 C 端用户 + 全站双维度计数
    # 20 次 / 10 万 tokens / 300 次 / 200 万 tokens 是个人站的保守默认值，
    # 需要调整时在服务器 .env 里改 DAILY_* 变量，不用改代码。
    daily_requests_per_user: int = 20
    daily_tokens_per_user: int = 100_000
    daily_requests_global: int = 300
    daily_tokens_global: int = 2_000_000

    # 访问控制：访问码为空则不校验（本地开发）；限流 = 每 IP 每窗口最多 N 次 API 请求
    access_code: str = ""
    rate_limit_rpm: int = 20

    # 持久化：SQLite 数据库文件（相对路径基于进程 cwd）
    db_path: str = "data/ai-lab.db"

    # Study Copilot（伴学导师）配置：
    # - 知识库索引独立落 study-kb.db，重建博客索引时不锁用户会话/额度库；
    # - study_embed_model 留空时自动降级为纯 BM25/FTS5，授权 Embedding 别名后零代码开启混合检索；
    # - study_rerank_mode 支持 off / heuristic / llm / api，默认 heuristic（0ms 离线多特征精排）。
    study_kb_db_path: str = "data/study-kb.db"
    study_blog_posts_dir: str = "/root/blog-src/src/content/posts"
    study_fast_model: str = "glm-4.7-flash"
    study_embed_model: str = ""
    study_embed_base_url: str = ""
    study_embed_api_key: str = ""
    study_rerank_mode: str = "heuristic"
    study_rerank_base_url: str = ""
    study_rerank_api_key: str = ""
    study_rerank_model: str = ""
    notelab_java_base_url: str = "http://127.0.0.1:8001"


@lru_cache
def get_settings() -> Settings:
    return Settings()
