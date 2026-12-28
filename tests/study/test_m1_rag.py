"""M1 Study Copilot 自动化单元测试（纯 Python 标准库 unittest，零第三方依赖即可在本地与 CI 运行）。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.study import kb_store, store
from app.study.ingest import ingest_directory
from app.study.parser import parse_blog_markdown
from app.study.prompts import STUDY_SYSTEM_PROMPT, build_rag_messages
from app.study.retriever import retrieve_sync
from app.study.tokenizer import build_fts_query, extract_query_terms, slugify_heading


SAMPLE_MDX = """---
title: '25 · 并发编程精通：JMM 与 Java 21 虚拟线程'
published: 2026-12-28
description: '深入 JMM 与虚拟线程 Pinning 排查'
tags: [Java, JUC, 虚拟线程]
category: Java学习路线
draft: false
---

import Demo from './Demo.astro'

> [!NOTE]
> 这是导读说明，用于验证 MDX 解析不会把提示头当作正文噪音。

## 1. 虚拟线程与 Pinning 排查

在 Java 21 中，如果虚拟线程在 `synchronized` 同步块内发生阻塞 I/O，会导致载体线程被钉住（Pinning）。
排查参数为 `-Djdk.tracePinnedThreads=full`，生产环境推荐把热点锁替换为 `ReentrantLock`。

```java
// 完整代码块必须保持原子性，绝不能在切分时腰斩
private final ReentrantLock lock = new ReentrantLock();
public void safeCall() {
    lock.lock();
    try {
        callBlockingIo();
    } finally {
        lock.unlock();
    }
}
```

| 锁类型 | 是否会导致 Java 21 Pinning | 推荐做法 |
| --- | --- | --- |
| synchronized | 是（阻塞 IO 时） | 高频 IO 路径改用 ReentrantLock |
| ReentrantLock | 否（可卸载载体线程） | 虚拟线程默认推荐 |

## 2. Prompt Caching 稳定前缀

这里是一段简短对比说明。
"""

SAMPLE_AGENT_MDX = """---
title: '04 · 生产级 RAG：BM25 混合检索与 pgvector 前置过滤'
published: 2026-12-28
description: '向量检索、RRF 与多租户权限前置过滤'
tags: [Agent全栈, RAG, pgvector]
category: Agent全栈学习路线
draft: false
---

## 1. 混合检索与 RRF

纯向量检索对报错码 `ERR_50412` 与专有名词 `pgvector` 召回偏弱，因此生产环境常结合 BM25 与 Dense 向量，使用 RRF（Reciprocal Rank Fusion）按排名融合。

## 2. 多租户 ACL 前置过滤

切勿使用后置过滤（Post-filtering），必须在向量查询阶段通过 `tenant_id` 与 `acl_roles` 执行前置过滤（Pre-filtering），防止召回被其他部门文档占满或越权泄露。
"""

SAMPLE_DRAFT_MDX = """---
title: '未发布草稿：内部秘密'
published: 2026-12-28
category: Java学习路线
draft: true
---

## 秘密章节

这段草稿绝不应该被索引或检索到。
"""


class TestM1RagPipeline(unittest.TestCase):
    def test_tokenizer_and_fts_safety(self) -> None:
        terms = extract_query_terms("Java 21 虚拟线程 Pinning 和 ERR_50412 怎么排查？")
        self.assertIn("java", terms)
        self.assertIn("21", terms)
        self.assertIn("pinning", terms)
        self.assertIn("err_50412", terms)
        self.assertIn("虚拟", terms)
        self.assertIn("线程", terms)
        # 特殊 FTS 操作符字符必须被安全转义引号包裹
        fts = build_fts_query('foo:bar -baz "OR" *test')
        self.assertNotIn(" -", fts)
        self.assertTrue(fts.startswith('"'))
        self.assertEqual(slugify_heading("1. 虚拟线程与 `Pinning` 排查"), "1-虚拟线程与-pinning-排查")

    def test_parser_preserves_atomic_code_and_tables_and_skips_draft(self) -> None:
        doc = parse_blog_markdown("java-25-vt", SAMPLE_MDX, child_max_chars=240)
        self.assertFalse(doc.draft)
        self.assertEqual(doc.category, "Java学习路线")
        self.assertGreaterEqual(len(doc.parents), 2)
        self.assertGreaterEqual(len(doc.chunks), 2)
        # 检查所有含代码块或表格的子块均保持闭合完整、无腰斩
        code_chunks = [c for c in doc.chunks if "callBlockingIo()" in c.text]
        self.assertEqual(len(code_chunks), 1)
        self.assertEqual(code_chunks[0].text.count("```"), 2)
        table_chunks = [c for c in doc.chunks if "| 锁类型 |" in c.text]
        self.assertEqual(len(table_chunks), 1)
        self.assertIn("ReentrantLock", table_chunks[0].text)
        # MDX import 语句必须被剥离
        for c in doc.chunks:
            self.assertNotIn("import Demo from", c.text)
            self.assertIn("《25 · 并发编程精通：JMM 与 Java 21 虚拟线程》", c.contextual_text)

        draft_doc = parse_blog_markdown("secret-draft", SAMPLE_DRAFT_MDX)
        self.assertTrue(draft_doc.draft)
        self.assertEqual(len(draft_doc.chunks), 0)

    def test_incremental_ingest_retrieval_and_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            posts_dir = Path(tmp) / "posts"
            posts_dir.mkdir()
            db_path = Path(tmp) / "study-kb.db"

            (posts_dir / "java-25.mdx").write_text(SAMPLE_MDX, encoding="utf-8")
            (posts_dir / "agent-04.mdx").write_text(SAMPLE_AGENT_MDX, encoding="utf-8")
            (posts_dir / "draft-99.mdx").write_text(SAMPLE_DRAFT_MDX, encoding="utf-8")

            # 1) 首次入库：跳过草稿，收录 2 篇
            r1 = ingest_directory(posts_dir, db_path=db_path)
            self.assertEqual(r1["added"], 2)
            self.assertEqual(r1["drafts"], 1)
            self.assertEqual(r1["docs_count"], 2)

            # 2) 二次运行增量：0 更新、全部跳过
            r2 = ingest_directory(posts_dir, db_path=db_path)
            self.assertEqual(r2["added"], 0)
            self.assertEqual(r2["updated"], 0)
            self.assertEqual(r2["skipped"], 2)

            # 3) 修改 1 篇：仅更新该篇
            (posts_dir / "java-25.mdx").write_text(
                SAMPLE_MDX + "\n补充一句：JDK 24 进一步改善了 synchronized 钉住问题。\n",
                encoding="utf-8",
            )
            r3 = ingest_directory(posts_dir, db_path=db_path)
            self.assertEqual(r3["updated"], 1)
            self.assertEqual(r3["skipped"], 1)

            # 4) 精准检索测试（中文 + 英文 + 分类过滤）
            res_vt = retrieve_sync("Java 21 虚拟线程 Pinning 怎么排查", db_path=db_path)
            self.assertTrue(res_vt.grounded)
            self.assertEqual(res_vt.hits[0].slug, "java-25")

            res_rag = retrieve_sync(
                "ERR_50412 和 pgvector 前置过滤",
                category="Agent全栈学习路线",
                db_path=db_path,
            )
            self.assertTrue(res_rag.grounded)
            self.assertEqual(res_rag.hits[0].slug, "agent-04")
            self.assertTrue(all(h.category == "Agent全栈学习路线" for h in res_rag.hits))

            # 5) 草稿绝不可被检索到
            res_draft = retrieve_sync("内部秘密 草稿", db_path=db_path)
            self.assertFalse(any(h.slug == "draft-99" for h in res_draft.hits))

            # 6) 明显库外问题必须触发低置信度拒答
            res_oos = retrieve_sync("今天上海实时气温多少度明天会下雨吗", db_path=db_path)
            self.assertFalse(res_oos.grounded)

            # 7) 删除 1 篇：增量同步自动清理残留
            (posts_dir / "agent-04.mdx").unlink()
            r4 = ingest_directory(posts_dir, db_path=db_path)
            self.assertEqual(r4["deleted"], 1)
            self.assertEqual(r4["docs_count"], 1)

    def test_vector_hybrid_rrf_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "kb-vec.db"
            kb_store.init_db(db_path)
            doc_java = parse_blog_markdown("java-25", SAMPLE_MDX)
            doc_agent = parse_blog_markdown("agent-04", SAMPLE_AGENT_MDX)

            # 为两篇文档写入正交模拟向量，验证 Vector + BM25 的 RRF 融合链路
            vec_java = {c.chunk_id: [1.0, 0.0, 0.0, 0.0] for c in doc_java.chunks}
            vec_agent = {c.chunk_id: [0.0, 1.0, 0.0, 0.0] for c in doc_agent.chunks}
            kb_store.upsert_document(doc_java, embeddings=vec_java, embed_model="mock-embed", db_path=db_path)
            kb_store.upsert_document(doc_agent, embeddings=vec_agent, embed_model="mock-embed", db_path=db_path)

            res = retrieve_sync(
                "权限过滤",
                query_vec=[0.0, 0.99, 0.05, 0.0],
                embed_model="mock-embed",
                db_path=db_path,
            )
            self.assertEqual(res.mode, "hybrid")
            self.assertTrue(res.grounded)
            self.assertEqual(res.hits[0].slug, "agent-04")

    def test_prompt_static_prefix_and_user_run_isolation(self) -> None:
        msgs = build_rag_messages("测试问题", [], grounded=False)
        self.assertEqual(msgs[0]["role"], "system")
        self.assertEqual(msgs[0]["content"], STUDY_SYSTEM_PROMPT)

        with tempfile.TemporaryDirectory() as tmp:
            user_db = Path(tmp) / "ai-lab.db"
            store.init_db(user_db)
            rid_a = store.create_run(
                uid="101",
                query="用户A的问题",
                category="all",
                retrieval_mode="bm25",
                grounded=True,
                steps=[{"stage": "retrieve", "label": "ok", "ms": 12}],
                citations=[],
                answer="回答A",
                status="completed",
                ttft_ms=420,
                total_ms=1200,
                usage={"total_tokens": 300},
                model="ai-chat",
                db_path=user_db,
            )
            # 用户 B 不得读取或删除用户 A 的记录
            self.assertIsNone(store.get_run(rid_a, "202", db_path=user_db))
            self.assertFalse(store.delete_run(rid_a, "202", db_path=user_db))
            detail_a = store.get_run(rid_a, "101", db_path=user_db)
            self.assertIsNotNone(detail_a)
            assert detail_a is not None
            self.assertEqual(detail_a["answer"], "回答A")
            self.assertTrue(store.delete_run(rid_a, "101", db_path=user_db))


if __name__ == "__main__":
    unittest.main()
