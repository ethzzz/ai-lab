"""博客 MD/MDX 结构化解析与父子块（Small-to-Big）切分器。

设计要点（直接对应 Agent 全栈路线第 04 章生产级 RAG 规范）：
1. 跳过 `draft: true` 草稿，避免未发布内容泄露进线上问答；
2. 剔除 MDX `import`/`export` 与纯分隔线噪音；
3. 围栏代码块（``` / ~~~）与 Markdown 表格作为原子单元整体保留，绝不腰斩；
4. 按标题层级（H2 / H3）生成父块（~900–1400 字，保上下文完整），再切分为子块（~300–520 字，
   段间保留 12% 重叠），并为每个子块注入上下文定位前缀 `《标题》 > 章节路径`；
5. 对原文件计算 SHA-256 `content_hash`，支持秒级增量入库。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .tokenizer import estimate_tokens, slugify_heading, tokenize_for_index

try:
    import yaml  # type: ignore
except ImportError:  # 本地极简环境兜底，零外部依赖也可跑单测
    yaml = None

_FM_RE = re.compile(r"^---\r?\n([\s\S]*?)\r?\n---\r?\n?")
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s{0,3}(?:>\s*)*(`{3,}|~{3,})")
_MDX_IMPORT_RE = re.compile(r"^\s*(?:import|export)\s+.+$")
_ADMONITION_RE = re.compile(r"^>\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*$", re.IGNORECASE)


@dataclass
class ParentBlock:
    parent_id: str
    slug: str
    heading_path: str
    anchor: str
    content: str
    token_est: int


@dataclass
class ChildChunk:
    chunk_id: str
    parent_id: str
    slug: str
    category: str
    title: str
    heading_path: str
    anchor: str
    text: str
    contextual_text: str
    seg_text: str
    token_est: int


@dataclass
class ParsedBlogDoc:
    slug: str
    title: str
    category: str
    tags: list[str]
    url: str
    description: str
    content_hash: str
    draft: bool
    parents: list[ParentBlock] = field(default_factory=list)
    chunks: list[ChildChunk] = field(default_factory=list)


def _fallback_parse_frontmatter(fm_text: str) -> dict[str, Any]:
    """当未安装 PyYAML 时使用的轻量 frontmatter 解析器（覆盖博客全部字段格式）。"""
    out: dict[str, Any] = {}
    for line in fm_text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or ":" not in s:
            continue
        k, v = s.split(":", 1)
        k = k.strip()
        v = v.strip()
        if v.lower() in ("true", "false"):
            out[k] = v.lower() == "true"
        elif v.startswith("[") and v.endswith("]"):
            inner = v[1:-1].strip()
            items = [x.strip().strip("'\"") for x in inner.split(",") if x.strip()] if inner else []
            out[k] = items
        else:
            out[k] = v.strip("'\"")
    return out


def parse_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    """提取 frontmatter 字典与正文；缺 frontmatter 时返回空字典和原文。"""
    m = _FM_RE.match(raw)
    if not m:
        return {}, raw
    fm_text = m.group(1)
    body = raw[m.end() :]
    if yaml is not None:
        try:
            loaded = yaml.safe_load(fm_text)
            if isinstance(loaded, dict):
                return loaded, body
        except Exception:
            pass
    return _fallback_parse_frontmatter(fm_text), body


def _split_into_atomic_units(section_body: str) -> list[tuple[str, bool]]:
    """将单个章节正文拆分为原子单元列表：`[(unit_text, is_atomic)]`。

    `is_atomic=True` 表示代码块或表格，切分阶段绝不从内部截断。
    """
    units: list[tuple[str, bool]] = []
    lines = section_body.splitlines()
    buf: list[str] = []
    fence_char = ""
    fence_len = 0
    in_table = False

    def flush_prose() -> None:
        nonlocal buf
        text = "\n".join(buf).strip()
        buf = []
        if text:
            units.append((text, False))

    def flush_atomic() -> None:
        nonlocal buf
        text = "\n".join(buf).strip()
        buf = []
        if text:
            units.append((text, True))

    for line in lines:
        # 1) 处理代码块围栏状态机（含引用块内嵌围栏）
        f_match = _FENCE_RE.match(line)
        if f_match:
            marker = f_match.group(1)
            if not fence_len:
                if in_table:
                    flush_atomic()
                    in_table = False
                else:
                    flush_prose()
                fence_char = marker[0]
                fence_len = len(marker)
                buf.append(line)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len:
                buf.append(line)
                flush_atomic()
                fence_char = ""
                fence_len = 0
                continue

        if fence_len:
            buf.append(line)
            continue

        stripped = line.strip()

        # 2) 过滤 MDX import/export 与纯分隔线
        if _MDX_IMPORT_RE.match(line) or stripped in ("---", "***", "___"):
            if in_table:
                flush_atomic()
                in_table = False
            else:
                flush_prose()
            continue

        # 3) 去掉 GitHub Alert 标记行 `> [!NOTE]`，保留下方实质内容
        if _ADMONITION_RE.match(stripped):
            continue

        # 4) Markdown 表格识别（以 `|` 开头并含 `|` 的连续行）
        is_table_line = stripped.startswith("|") and "|" in stripped[1:]
        if is_table_line:
            if not in_table:
                flush_prose()
                in_table = True
            buf.append(line)
            continue
        elif in_table:
            flush_atomic()
            in_table = False

        # 5) 普通段落按空行切分
        if not stripped:
            flush_prose()
        else:
            buf.append(line)

    if buf:
        if fence_len or in_table:
            flush_atomic()
        else:
            flush_prose()

    return units


def _split_long_prose(text: str, target_chars: int, overlap_chars: int) -> list[str]:
    """超长纯文本按中英文句末标点安全切分，并在相邻块间保留重叠尾句。"""
    if len(text) <= target_chars:
        return [text]
    # 优先按中文句号/问号/叹号/分号或英文句号后空白切句
    sentences = [s.strip() for s in re.split(r"(?<=[。！？；\n])|(?<=\.\s)", text) if s.strip()]
    if len(sentences) <= 1:
        # 极端无标点长串兜底滑窗
        out: list[str] = []
        step = max(80, target_chars - overlap_chars)
        for i in range(0, len(text), step):
            piece = text[i : i + target_chars].strip()
            if piece:
                out.append(piece)
        return out

    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for sent in sentences:
        if cur and cur_len + len(sent) + 1 > target_chars:
            chunks.append(" ".join(cur).strip())
            # 构造约 overlap_chars 的重叠尾部
            overlap: list[str] = []
            ov_len = 0
            for prev in reversed(cur):
                if ov_len + len(prev) > overlap_chars and overlap:
                    break
                overlap.insert(0, prev)
                ov_len += len(prev) + 1
            cur = overlap
            cur_len = sum(len(x) + 1 for x in cur)
        cur.append(sent)
        cur_len += len(sent) + 1
    if cur:
        chunks.append(" ".join(cur).strip())
    return chunks


def _pack_units(
    units: list[tuple[str, bool]],
    max_chars: int,
    overlap_chars: int,
) -> list[str]:
    """将原子单元聚合成长度受控的文本块；原子块（代码/表格）绝不从中间切断。"""
    pieces: list[str] = []
    cur_parts: list[str] = []
    cur_len = 0

    def flush() -> None:
        nonlocal cur_parts, cur_len
        if cur_parts:
            pieces.append("\n\n".join(cur_parts).strip())
            cur_parts = []
            cur_len = 0

    for text, is_atomic in units:
        if is_atomic:
            # 原子块单独超限时仍保持整体完整（避免切断代码/表格）
            if cur_parts and cur_len + len(text) + 2 > max_chars:
                flush()
            cur_parts.append(text)
            cur_len += len(text) + 2
            if cur_len >= max_chars:
                flush()
            continue

        # 非原子长段落先拆句
        sub_pieces = _split_long_prose(text, max_chars, overlap_chars)
        for sp in sub_pieces:
            if cur_parts and cur_len + len(sp) + 2 > max_chars:
                prev_tail = cur_parts[-1] if cur_parts else ""
                flush()
                # 如果上一块尾部是短段落而非大代码块，带一小段重叠保持语义连贯
                if overlap_chars > 0 and prev_tail and not prev_tail.startswith("```") and not prev_tail.startswith("|"):
                    tail_slice = prev_tail[-overlap_chars:].strip()
                    if tail_slice and len(tail_slice) + len(sp) + 2 <= max_chars:
                        cur_parts.append(tail_slice)
                        cur_len += len(tail_slice) + 2
            cur_parts.append(sp)
            cur_len += len(sp) + 2

    flush()
    return [p for p in pieces if p]


def _extract_sections(body: str) -> list[tuple[str, str, str]]:
    """按 Markdown 标题层级抽取 `[(heading_path, anchor, section_body)]`。"""
    sections: list[tuple[str, str, str]] = []
    stack: list[tuple[int, str]] = []
    cur_path = "导读与概览"
    cur_anchor = ""
    cur_lines: list[str] = []
    fence_char = ""
    fence_len = 0

    def flush() -> None:
        nonlocal cur_lines
        text = "\n".join(cur_lines).strip()
        cur_lines = []
        if text:
            sections.append((cur_path, cur_anchor, text))

    for line in body.splitlines():
        f_match = _FENCE_RE.match(line)
        if f_match:
            marker = f_match.group(1)
            if not fence_len:
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                fence_char = ""
                fence_len = 0
            cur_lines.append(line)
            continue

        if fence_len:
            cur_lines.append(line)
            continue

        h_match = _HEADING_RE.match(line)
        if h_match:
            level = len(h_match.group(1))
            title = h_match.group(2).strip()
            # 仅在 H1-H3 处开启新节，H4 保留在当前节内避免过碎
            if level <= 3:
                flush()
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, title))
                cur_path = " > ".join(item[1] for item in stack)
                cur_anchor = slugify_heading(title)
                continue

        cur_lines.append(line)

    flush()
    return sections


def parse_blog_markdown(
    slug: str,
    raw: str,
    *,
    parent_max_chars: int = 1350,
    child_max_chars: int = 480,
    child_overlap_chars: int = 64,
) -> ParsedBlogDoc:
    """解析单篇博客 MD/MDX，产出结构化元信息、父块与带上下文前缀的子块。"""
    content_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    fm, body = parse_frontmatter(raw)

    title = str(fm.get("title") or slug).strip()
    category = str(fm.get("category") or "未分类").strip()
    raw_tags = fm.get("tags") or []
    tags = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else []
    description = str(fm.get("description") or "").strip()
    draft = bool(fm.get("draft") is True)
    url = f"/blog/posts/{slug}/"

    doc = ParsedBlogDoc(
        slug=slug,
        title=title,
        category=category,
        tags=tags,
        url=url,
        description=description,
        content_hash=content_hash,
        draft=draft,
    )
    if draft:
        return doc

    sections = _extract_sections(body)
    if not sections and description:
        sections = [("文章简介", "", description)]

    p_seq = 0
    c_seq = 0
    for heading_path, anchor, sec_body in sections:
        units = _split_into_atomic_units(sec_body)
        if not units:
            continue

        parent_texts = _pack_units(units, max_chars=parent_max_chars, overlap_chars=0)
        for p_text in parent_texts:
            p_seq += 1
            parent_id = f"{slug}#p{p_seq}"
            doc.parents.append(
                ParentBlock(
                    parent_id=parent_id,
                    slug=slug,
                    heading_path=heading_path,
                    anchor=anchor,
                    content=p_text,
                    token_est=estimate_tokens(p_text),
                )
            )

            # 对当前父块再拆原子单元，聚合出适合精准召回的子块
            sub_units = _split_into_atomic_units(p_text)
            child_texts = _pack_units(
                sub_units,
                max_chars=child_max_chars,
                overlap_chars=child_overlap_chars,
            )
            for c_text in child_texts:
                c_seq += 1
                chunk_id = f"{slug}#c{c_seq}"
                contextual_text = f"《{title}》 [{category}] > {heading_path}\n{c_text}"
                seg_text = tokenize_for_index(contextual_text)
                doc.chunks.append(
                    ChildChunk(
                        chunk_id=chunk_id,
                        parent_id=parent_id,
                        slug=slug,
                        category=category,
                        title=title,
                        heading_path=heading_path,
                        anchor=anchor,
                        text=c_text,
                        contextual_text=contextual_text,
                        seg_text=seg_text,
                        token_est=estimate_tokens(contextual_text),
                    )
                )

    return doc


def parse_blog_file(path: Path) -> ParsedBlogDoc:
    slug = path.stem
    raw = path.read_text(encoding="utf-8", errors="replace")
    return parse_blog_markdown(slug, raw)
