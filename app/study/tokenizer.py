"""中英混合技术文本分词、标题锚点生成与 Token 估算（零第三方依赖，确定性可复测）。

为什么技术博客 RAG 用「CJK Bigram + 完整技术标识符」而不用通用新闻词典分词：
1. 零冷启动与零词典内存占用（服务器可用内存仅 2.2 GiB）；
2. 覆盖任意领域新词与组合词（如「双亲委派」「虚拟线程」「半包粘包」「防超卖」「幂等表」），
   不会因为通用词典未收录而切碎；
3. 完整保留英文标识符、版本号、报错码与下划线字段（如 `pgvector`、`java21`、`err_50412`、`hnsw`）。
"""
from __future__ import annotations

import re

_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_+#.-]{0,48}")
_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")

# 高频停用单字/虚词（仅在构造检索查询时过滤，索引保留完整 bigram 防止短语失配）
_QUERY_STOPWORDS = frozenset({
    "的", "了", "吗", "呢", "吧", "啊", "和", "与", "或", "是", "在", "有", "我", "你", "他", "它",
    "这", "那", "什么", "怎么", "如何", "为什么", "请问", "一下", "可以", "帮我", "告诉", "解释",
    "介绍", "说说", "讲讲", "区别", "意思", "the", "is", "are", "of", "to", "in", "a", "an", "for",
    "and", "or", "how", "what", "why",
})

_QUERY_STOP_BIGRAMS = frozenset({
    "什么", "怎么", "如何", "为什", "什么", "请问", "一下", "可以", "帮我", "告诉", "解释",
    "介绍", "说说", "讲讲", "哪些", "怎样", "是否", "时候", "应该", "需要", "使用", "进行",
})


def _clean_ascii(tok: str) -> str:
    return tok.strip(".-+#").lower()


def tokenize_for_index(text: str) -> str:
    """将文本转为适合写入 SQLite FTS5 的空格分隔词项串。"""
    if not text:
        return ""
    tokens: list[str] = []

    for m in _ASCII_TOKEN_RE.finditer(text):
        raw = _clean_ascii(m.group(0))
        if not raw:
            continue
        tokens.append(raw)
        # 若包含连字符/点号/下划线，同时保留子词便于局部命中（如 spring-boot -> spring, boot）
        parts = re.split(r"[-_./+#]+", raw)
        if len(parts) > 1:
            for p in parts:
                if len(p) >= 2 and p != raw:
                    tokens.append(p)

    for m in _CJK_RUN_RE.finditer(text):
        run = m.group(0)
        n = len(run)
        if n == 1:
            tokens.append(run)
        else:
            for i in range(n - 1):
                tokens.append(run[i : i + 2])
            if n <= 4:
                # 短中文词额外补单字提升容错；长段靠 bigram 保持高信噪比
                tokens.extend(run)

    return " ".join(tokens)


def extract_query_terms(query: str, max_terms: int = 24) -> list[str]:
    """从用户提问提取高信息量检索词（去重、去停用词，供 FTS5 BM25 检索与命中高亮）。"""
    if not query:
        return []
    seen: set[str] = set()
    terms: list[str] = []

    def add(t: str) -> None:
        if not t or t in seen or t in _QUERY_STOPWORDS or t in _QUERY_STOP_BIGRAMS:
            return
        seen.add(t)
        terms.append(t)

    # 1) 优先提取英文技术词/报错码/版本号（通常区分度最高）
    for m in _ASCII_TOKEN_RE.finditer(query):
        raw = _clean_ascii(m.group(0))
        if len(raw) >= 2:
            add(raw)
            for p in re.split(r"[-_./+#]+", raw):
                if len(p) >= 2:
                    add(p)

    # 2) 提取中文 Bigram（先剥离常见疑问词前缀/后缀）
    for m in _CJK_RUN_RE.finditer(query):
        run = m.group(0)
        if len(run) == 1:
            add(run)
            continue
        for i in range(len(run) - 1):
            bg = run[i : i + 2]
            if bg in _QUERY_STOP_BIGRAMS:
                continue
            if bg[0] in _QUERY_STOPWORDS and bg[1] in _QUERY_STOPWORDS:
                continue
            add(bg)

    return terms[:max_terms]


def build_fts_query(query: str) -> str:
    """将用户自然语言问题转成安全的 SQLite FTS5 查询表达式（彻底防御 FTS 语法注入）。"""
    terms = extract_query_terms(query)
    if not terms:
        return ""
    # 每个词项用双引号包裹并转义内部双引号，避免 `-` / `:` / `*` / `OR` 等 FTS 操作符报语法错
    quoted = ['"' + t.replace('"', '""') + '"' for t in terms]
    return " OR ".join(quoted)


def slugify_heading(heading: str) -> str:
    """生成与 Astro / rehype-slug 兼容的标题锚点。"""
    s = heading.strip().lower()
    s = re.sub(r"`([^`]*)`", r"\1", s)
    s = re.sub(r"[^\w\u3400-\u9fff\s-]", "", s)
    s = re.sub(r"\s+", "-", s).strip("-")
    return s


def estimate_tokens(text: str) -> int:
    """中英混合粗略 Token 估算（CJK 1 字 ≈ 1 token，ASCII 约 4 字符 ≈ 1 token）。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u3400" <= ch <= "\u9fff")
    other = max(0, len(text) - cjk)
    return max(1, cjk + (other + 3) // 4)
