"""多轮指代补全与技术查询改写器（M2 核心模块）。

两级协同策略：
1. 离线确定性规则层（0ms、零 Token）：
   - 多轮指代兜底：从上一轮提问提取高区分度技术词拼接到追问中，保证离线评测与超时降级不掉链子；
   - 技术同义词桥接：把口语化/简称提问桥接到博客标准术语（如「JDK 21 协程卡死」→「Java 21 虚拟线程 Pinning」），
     生成补充检索词用于 Multi-Query RRF；对明显非技术/库外问题绝不乱补词，保护拒答率 100%。
2. 在线快模型改写层（glm-4.7-flash，严格 6s 超时 fail-open）：
   - 遇到多轮指代追问时，把「那它和 CGLIB 区别呢？」精准改写为独立检索句，并产出 1 条补充检索词。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from .tokenizer import extract_query_terms

log = logging.getLogger("ai-lab.study.rewriter")

# 指代词与省略追问信号（仅在存在历史轮次时检测）
_COREF_RE = re.compile(
    r"(它|它们|这[个种些套里边]|那[个种些套里边]|其[中余它]|上述|上面|刚才|前面|该[机方模参表锁]|两者|二者|"
    r"区别|对比|相比|怎么排查|怎么规避|怎么解决|怎么办|怎么修|为什么慢|怎么改写|展开说说|举个例子|还有呢|呢[？?]?$)"
)

# 明显实时生活/非技术意图（避免博客正文举例提及「上海天气」时造成词法自污染误召回）
_NON_TECH_OOD_RE = re.compile(
    r"(实时气温|天气预报|会下[大小中暴]?雨吗|明天.*天气|带伞吗|"
    r"收盘股价|股票.*涨|涨停|跌停|基金.*买|"
    r"世界杯.*(决赛|比分|夺冠)|欧冠.*比分|NBA.*比分|"
    r"写一首.*(古诗|绝句|律诗|打油诗)|七言绝句|"
    r"红烧肉.*(好吃|焖煮|冰糖)|怎么做.*菜|菜谱)"
)
_TECH_ANCHOR_RE = re.compile(
    r"(java|jdk|python|react|vue|sql|mysql|redis|docker|netty|rag|llm|agent|mcp|sse|http|css|html|ts|js|api|"
    r"代码|报错|源码|接口|数据库|索引|缓存|并发|线程|架构|部署|nginx|sqlite|vector|bm25|prompt|token|eval|拒答|评测|博客)",
    re.I,
)


def is_non_tech_ood(query: str) -> bool:
    """识别不含任何技术语义锚点的实时生活/闲聊问题，防止命中博客示例文本导致拒答失守。"""
    q = (query or "").strip()
    if not q:
        return False
    return bool(_NON_TECH_OOD_RE.search(q) and not _TECH_ANCHOR_RE.search(q))

# 高精度技术同义词/口语桥接表：(触发正则, 补充检索词)
# 仅在命中明确技术表达时触发，绝不污染天气/股价/写诗等库外问题。
_TECH_SYNONYM_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"jdk\s*21|java\s*21", re.I), "Java 21 虚拟线程"),
    (re.compile(r"协程.*(锁|卡|阻塞|钉)|虚拟线程.*(卡|阻塞|钉|pin)", re.I), "Java 21 虚拟线程 Pinning synchronized ReentrantLock"),
    (re.compile(r"pinning|钉住|载体线程", re.I), "Java 21 虚拟线程 Pinning tracePinnedThreads ReentrantLock"),
    (re.compile(r"缓存.{0,6}(突然|失效|归零|不命中)|前缀缓存|kv\s*cache", re.I), "Prompt Caching KV Cache 稳定前缀 Context Engineering"),
    (re.compile(r"大.{0,4}(返回|输出|json).{0,6}(撑爆|超长|上下文)|上下文.{0,4}(膨胀|压缩)", re.I), "Observation 遮蔽 上下文压缩 Compaction Context Engineering"),
    (re.compile(r"权限.{0,4}(过滤|隔离|泄露)|多租户.{0,4}(rag|检索|向量)", re.I), "多租户 ACL 前置过滤 Pre-filtering RAG"),
    (re.compile(r"混合检索|倒数排名|rrf", re.I), "BM25 向量 RRF 融合 重排 生产级 RAG"),
    (re.compile(r"cglib|动态代理|bytebuddy", re.I), "JDK 动态代理 CGLIB ByteBuddy 反射 类加载"),
    (re.compile(r"双亲委派|类加载", re.I), "类加载 双亲委派 ClassLoader"),
    (re.compile(r"深度分页|offset.{0,8}翻页|offset\s*\d+|分页.{0,4}慢", re.I), "游标分页 覆盖索引 大数据量 分页"),
    (re.compile(r"回表|最左前缀|执行计划|explain", re.I), "B+ 树 索引 EXPLAIN 覆盖索引 执行计划"),
    (re.compile(r"粘包|拆包|半包|零拷贝|bytebuf", re.I), "TCP 粘包 拆包 Netty ByteBuf Reactor NIO"),
    (re.compile(r"穿透|击穿|雪崩|分布式锁", re.I), "Redis 缓存 穿透 击穿 雪崩 分布式锁 Outbox"),
    (re.compile(r"oom|堆内存|zgc|g1|gc\s*日志", re.I), "JVM 内存模型 G1 ZGC OOM 排查 RSS"),
    (re.compile(r"eventsource|流式.{0,4}(中断|断线|重连|半包)|last-event-id", re.I), "fetch ReadableStream SSE Last-Event-ID 断线续传 竞态取消"),
    (re.compile(r"(hover|悬停).{0,6}(抖动|偏移|位移)|侧栏.{0,6}(抖动|偏移)", re.I), "Study Copilot 侧栏 hover 位移抖动 sess-del opacity"),
    (re.compile(r"defineproperty|vue\s*3.{0,6}响应式|proxy.{0,4}ref", re.I), "Vue 3 响应式 Proxy ref 依赖收集"),
    (re.compile(r"重排.{0,4}重绘|回流|强制同步布局|合成层", re.I), "重排 重绘 Reflow 强制同步布局 合成层"),
    (re.compile(r"langgraph|interrupt|人工审批|hitl|断点续跑", re.I), "LangGraph StateGraph Checkpointer interrupt HITL 审批续跑"),
    (re.compile(r"mcp|a2a|skills|渐进式披露", re.I), "MCP Streamable HTTP Agent Skills A2A 工具协议"),
    (re.compile(r"黑板模式|多\s*agent|supervisor|handoff", re.I), "多 Agent Supervisor Handoff 黑板模式 通信爆炸"),
    (re.compile(r"轨迹评测|trajectory|pass\^|otel|langfuse", re.I), "Agent 评测 Trajectory OpenTelemetry Langfuse 可观测性"),
    (re.compile(r"graphrag|长期记忆|episodic|semantic\s*memory", re.I), "长期记忆 GraphRAG 记忆冲突 软覆盖"),
    (re.compile(r"提示注入|间接注入|owasp|护栏|guardrail", re.I), "Agent 安全 提示注入 纵深护栏 Guardrails ModelOps"),
    (re.compile(r"镜像分层|dockerfile|多阶段构建|arg\s*泄密", re.I), "Dockerfile 镜像分层 多阶段构建 缓存 ARG"),
    (re.compile(r"伴学|study\s*copilot|study-kb|父子块", re.I), "Study Copilot NoteLab 伴学导师 study-kb.db 父子块 FTS5"),
    (re.compile(r"model-gateway|模型网关|冷却|自动调度|双协议", re.I), "模型网关 多协议代理 SSE 透传 故障冷却 智能调度"),
]

_REWRITE_SYSTEM = """你是技术知识库检索查询改写器。根据对话历史把用户最新一句追问改写成**完整、独立、可直接用于技术文档检索**的中文/中英混合查询句。

【严格规则】
1. 必须解析「它 / 这个 / 上面 / 两者」等指代词，补齐前文提到的具体技术名词、版本或模块名。
2. 严禁把非技术/生活类问题（如天气、股价、比赛、写诗、闲聊）强行改写成技术问题——如果最新问题与技术知识库无关，请原样输出 `standalone`，`alt` 留空字符串。
3. 只输出合法 JSON，不要输出任何额外解释或代码块标记，格式如下：
{"standalone": "独立完整的检索问题", "alt": "可选的同义技术术语补充检索词（若无则空字符串）"}"""


@dataclass
class RewriteResult:
    original_query: str
    standalone_query: str
    expanded_queries: list[str] = field(default_factory=list)
    used_llm: bool = False
    reason: str = "original"
    ms: int = 0

    def changed(self) -> bool:
        return self.standalone_query.strip() != self.original_query.strip()


def expand_technical_query(query: str) -> str | None:
    """基于技术同义词与口语桥接规则，为单轮/多轮问题补充标准术语检索串（0ms）。"""
    q = (query or "").strip()
    if not q:
        return None
    additions: list[str] = []
    seen_lower: set[str] = set()
    q_lower = q.lower()
    for pattern, extra in _TECH_SYNONYM_RULES:
        if pattern.search(q):
            for tok in extra.split():
                tl = tok.lower()
                if tl not in q_lower and tl not in seen_lower:
                    seen_lower.add(tl)
                    additions.append(tok)
    if not additions:
        return None
    # 控制扩展词长度，避免稀释核心词权重
    return f"{q} {' '.join(additions[:8])}".strip()


def needs_coreference_rewrite(query: str, history: list[dict[str, str]] | None) -> bool:
    """判断当前问题是否依赖多轮上下文（包含指代词或简短追问）。"""
    if not history:
        return False
    valid_turns = [h for h in history if (h.get("content") or "").strip()]
    if not valid_turns:
        return False
    q = (query or "").strip()
    if not q:
        return False
    if _COREF_RE.search(q):
        return True
    # 简短追问（如「生产怎么配？」「有什么坑？」）通常依赖前文主题
    return len(q) <= 18


def fallback_contextualize(query: str, history: list[dict[str, str]] | None) -> str:
    """零 LLM 的多轮指代兜底：从上一轮用户问题提取高信息量技术锚词补入当前追问。"""
    q = (query or "").strip()
    if not history or not q:
        return q
    prev_users = [str(h.get("content") or "").strip() for h in history if h.get("role") == "user"]
    prev_assts = [str(h.get("content") or "").strip() for h in history if h.get("role") == "assistant"]
    anchor_source = prev_users[-1] if prev_users else (prev_assts[-1][:180] if prev_assts else "")
    if not anchor_source:
        return q

    cur_terms = set(t.lower() for t in extract_query_terms(q, max_terms=16))
    prev_terms = extract_query_terms(anchor_source, max_terms=10)
    # 只携带最核心的 3~4 个前文实体锚词，避免把追问拉得过长稀释检索覆盖率
    carried = [t for t in prev_terms if t.lower() not in cur_terms][:4]
    if not carried:
        return q
    return f"{' '.join(carried)} {q}".strip()


def _parse_rewrite_json(raw: str) -> tuple[str, str]:
    text = (raw or "").strip()
    if not text:
        return "", ""
    # 兼容模型偶尔带 ```json ... ``` 包裹
    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        return "", ""
    try:
        obj = json.loads(m.group(0))
        if not isinstance(obj, dict):
            return "", ""
        standalone = str(obj.get("standalone") or "").strip()
        alt = str(obj.get("alt") or "").strip()
        return standalone[:300], alt[:200]
    except Exception:
        return "", ""


def rewrite_query_sync(
    query: str,
    history: list[dict[str, str]] | None = None,
    *,
    enable_synonym_expansion: bool = True,
) -> RewriteResult:
    """纯确定性同步改写（供离线评测与无网络单测调用，0ms 确定性可复测）。"""
    t0 = time.perf_counter()
    orig = (query or "").strip()
    standalone = orig
    reason = "original"

    if needs_coreference_rewrite(orig, history):
        standalone = fallback_contextualize(orig, history)
        reason = "rule_coref" if standalone != orig else "original"

    expanded: list[str] = []
    if enable_synonym_expansion:
        exp = expand_technical_query(standalone)
        if exp and exp != standalone:
            expanded.append(exp)
            if reason == "original":
                reason = "rule_synonym"

    return RewriteResult(
        original_query=orig,
        standalone_query=standalone,
        expanded_queries=expanded,
        used_llm=False,
        reason=reason,
        ms=int((time.perf_counter() - t0) * 1000),
    )


_fast_cooldown_until: float = 0.0


async def call_fast_llm(
    messages: list[dict[str, str]],
    *,
    fast_provider: Any | None = None,
    timeout_sec: float = 8.0,
) -> Any:
    """调用轻量快模型；遇 429/异常时触发 60s 冷却并自动容灾切主模型，避免连续撞限流。"""
    global _fast_cooldown_until
    if fast_provider is not None:
        return await asyncio.wait_for(
            fast_provider.chat_with_tools(messages, enable_thinking=False),
            timeout=timeout_sec,
        )
    from ..llm.gateway import get_fast_model_provider, get_model_provider

    primary = get_fast_model_provider()
    fallback = get_model_provider()
    now = time.monotonic()
    if now < _fast_cooldown_until and fallback.model != primary.model:
        return await asyncio.wait_for(
            fallback.chat_with_tools(messages, enable_thinking=False),
            timeout=timeout_sec + 4.0,
        )
    try:
        return await asyncio.wait_for(
            primary.chat_with_tools(messages, enable_thinking=False),
            timeout=timeout_sec,
        )
    except Exception as first_err:
        if fallback.model == primary.model:
            raise
        _fast_cooldown_until = time.monotonic() + 60.0
        log.warning("快模型 %s 不可用（%s），冷却 60s 并自动容灾切主模型 %s", primary.model, first_err, fallback.model)
        return await asyncio.wait_for(
            fallback.chat_with_tools(messages, enable_thinking=False),
            timeout=timeout_sec + 4.0,
        )


async def rewrite_query_async(
    query: str,
    history: list[dict[str, str]] | None = None,
    *,
    use_llm: bool = True,
    fast_provider: Any | None = None,
    enable_synonym_expansion: bool = True,
    timeout_sec: float = 6.0,
) -> RewriteResult:
    """异步在线查询改写：多轮追问优先调用高速轻量模型（glm-4.7-flash → 容灾 ai-chat），异常自动回落规则层。"""
    t0 = time.perf_counter()
    orig = (query or "").strip()
    if not orig:
        return RewriteResult(original_query="", standalone_query="", ms=0)

    is_followup = needs_coreference_rewrite(orig, history)
    standalone = orig
    alt_from_llm = ""
    used_llm = False
    reason = "original"

    if is_followup and use_llm:
        try:
            recent = [h for h in (history or [])[-4:] if (h.get("content") or "").strip()]
            hist_lines = []
            for item in recent:
                role = "用户" if item.get("role") == "user" else "导师"
                content = str(item.get("content") or "").strip().replace("\n", " ")[:240]
                hist_lines.append(f"{role}：{content}")

            messages = [
                {"role": "system", "content": _REWRITE_SYSTEM},
                {
                    "role": "user",
                    "content": (
                        "【最近对话历史】\n"
                        + "\n".join(hist_lines)
                        + f"\n\n【用户最新追问】\n{orig}"
                    ),
                },
            ]
            turn = await call_fast_llm(
                messages,
                fast_provider=fast_provider,
                timeout_sec=timeout_sec,
            )
            parsed_standalone, parsed_alt = _parse_rewrite_json(turn.content)
            if parsed_standalone:
                standalone = parsed_standalone
                alt_from_llm = parsed_alt
                used_llm = True
                reason = "llm_coref"
        except Exception as e:
            log.warning("快模型多轮改写失败，自动回落规则改写：%s", e)

    if is_followup and not used_llm:
        standalone = fallback_contextualize(orig, history)
        reason = "rule_coref" if standalone != orig else "original"

    expanded: list[str] = []
    if alt_from_llm and alt_from_llm.lower() != standalone.lower():
        expanded.append(alt_from_llm)
    if enable_synonym_expansion:
        exp = expand_technical_query(standalone)
        if exp and exp != standalone and exp not in expanded:
            expanded.append(exp)
            if reason == "original":
                reason = "rule_synonym"

    return RewriteResult(
        original_query=orig,
        standalone_query=standalone,
        expanded_queries=expanded[:2],
        used_llm=used_llm,
        reason=reason,
        ms=int((time.perf_counter() - t0) * 1000),
    )
