"""M5 Study Copilot 自动化单元测试：多会话线程、历史单轮无损迁回、章节上下文尾部注入与 KV Cache 前缀不变性。"""
from __future__ import annotations

import asyncio
import importlib.util
import sqlite3
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.study import store
from app.study.context_manager import (
    enrich_query_with_chapter,
    format_active_chapter_block,
    sanitize_chapter_context,
)
from app.study.ingest import ingest_directory
from app.study.prompts import STUDY_SYSTEM_PROMPT, build_rag_messages_with_stats
from app.study.retriever import RetrievedHit
from app.study.tools import ToolRuntimeContext

HAS_LANGGRAPH = bool(
    importlib.util.find_spec("langgraph")
    and importlib.util.find_spec("langgraph.checkpoint.sqlite.aio")
)


def _sample_hit() -> RetrievedHit:
    return RetrievedHit(
        ref=1,
        chunk_id="doc1#0",
        parent_id="doc1#p0",
        slug="java-vt",
        title="Java 21 虚拟线程与 Pinning 排查",
        category="Java学习路线",
        heading_path="Pinning 排查",
        anchor="pinning",
        url="/blog/posts/java-vt/",
        score=0.95,
        channel="bm25",
        snippet="synchronized 块中发生阻塞 I/O 会导致载体线程钉住。",
        parent_content="使用 -Djdk.tracePinnedThreads=short 排查 Pinning，并用 ReentrantLock 替代含 I/O 的 synchronized。",
    )


class TestM5SessionsAndChapterContext(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "ai-lab.db")
        store.init_db(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_session_lifecycle_multi_turn_and_uid_isolation(self) -> None:
        uid_a = "c:m5_a"
        uid_b = "c:m5_b"

        sess = store.create_session(
            uid=uid_a,
            title="📖 第 25 章 · 虚拟线程",
            category="Java学习路线",
            chapter_context={
                "module_code": "java",
                "module_title": "Java 从入门到精通",
                "chapter_title": "第 25 章 · 虚拟线程",
                "excerpt": "长正文不应被存进 session 元数据里",
            },
            db_path=self.db_path,
        )
        sid = sess["id"]
        # session 元数据应剔除冗长 excerpt，仅留轻量章节坐标
        self.assertNotIn("excerpt", sess["chapter_context"])
        self.assertEqual(sess["chapter_context"]["chapter_title"], "第 25 章 · 虚拟线程")

        store.create_run(
            uid=uid_a,
            run_uuid="r1",
            session_id=sid,
            query="第一轮：虚拟线程为什么会 Pinning？",
            category="Java学习路线",
            retrieval_mode="multi_rrf",
            grounded=True,
            steps=[],
            citations=[],
            answer="因为在 synchronized 块内阻塞会钉住载体线程。",
            status="completed",
            ttft_ms=100,
            total_ms=400,
            usage={"total_tokens": 300},
            model="ai-chat",
            db_path=self.db_path,
        )
        store.create_run(
            uid=uid_a,
            run_uuid="r2",
            session_id=sid,
            query="第二轮：帮我生成 2 张速查卡",
            category="Java学习路线",
            retrieval_mode="multi_rrf",
            grounded=True,
            steps=[],
            citations=[],
            answer="已生成速查卡草案等待审批。",
            status="waiting_approval",
            ttft_ms=180,
            total_ms=650,
            usage={"total_tokens": 420},
            model="ai-chat",
            db_path=self.db_path,
        )

        # 会话列表聚合统计准确
        items_a = store.list_sessions(uid_a, db_path=self.db_path)
        self.assertEqual(len(items_a), 1)
        self.assertEqual(items_a[0]["turns_count"], 2)
        self.assertTrue(items_a[0]["has_pending_approval"])

        # 完整多轮回放按时间升序返回全部 runs
        detail = store.get_session_with_runs(sid, uid_a, db_path=self.db_path)
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual(len(detail["runs"]), 2)
        self.assertEqual(detail["runs"][0]["run_uuid"], "r1")
        self.assertEqual(detail["runs"][1]["run_uuid"], "r2")

        # 跨 uid 严禁越权读删
        self.assertEqual(store.list_sessions(uid_b, db_path=self.db_path), [])
        self.assertIsNone(store.get_session_with_runs(sid, uid_b, db_path=self.db_path))
        self.assertFalse(store.delete_session(sid, uid_b, db_path=self.db_path))
        self.assertEqual(store.batch_delete_sessions([sid], uid_b, db_path=self.db_path), 0)

        # 本人批量删除级联清理会话与旗下所有 runs
        deleted = store.batch_delete_sessions([sid], uid_a, db_path=self.db_path)
        self.assertEqual(deleted, 1)
        self.assertEqual(store.list_sessions(uid_a, db_path=self.db_path), [])
        self.assertEqual(store.list_runs(uid_a, db_path=self.db_path), [])

    def test_legacy_orphan_runs_idempotent_backfill_migration(self) -> None:
        # 模拟老线上库中 session_id=0 的两条历史记录
        store.create_run(
            uid="c:legacy",
            run_uuid="old1",
            session_id=0,
            query="历史提问一：什么是 RRF？",
            category="Agent全栈学习路线",
            retrieval_mode="multi_rrf",
            grounded=True,
            steps=[],
            citations=[],
            answer="RRF 是倒数排名融合。",
            status="completed",
            ttft_ms=90,
            total_ms=300,
            usage={},
            model="ai-chat",
            db_path=self.db_path,
        )
        store.create_run(
            uid="c:legacy",
            run_uuid="old2",
            session_id=0,
            query="历史提问二：AQS 怎么唤醒线程？",
            category="Java学习路线",
            retrieval_mode="multi_rrf",
            grounded=True,
            steps=[],
            citations=[],
            answer="通过 LockSupport.unpark 唤醒后继节点。",
            status="completed",
            ttft_ms=110,
            total_ms=320,
            usage={},
            model="ai-chat",
            db_path=self.db_path,
        )

        # 连续跑两次 init_db 验证迁移幂等，绝不重复建会话
        store.init_db(self.db_path)
        store.init_db(self.db_path)

        sessions = store.list_sessions("c:legacy", db_path=self.db_path)
        self.assertEqual(len(sessions), 2)
        self.assertTrue(all(s["turns_count"] == 1 for s in sessions))

        conn = sqlite3.connect(self.db_path)
        zero_cnt = conn.execute("SELECT COUNT(*) FROM study_runs WHERE session_id = 0").fetchone()[0]
        conn.close()
        self.assertEqual(zero_cnt, 0)

    def test_chapter_context_preserves_kv_prefix_and_enriches_deictic_queries(self) -> None:
        hit = _sample_hit()
        ch_ctx = sanitize_chapter_context(
            {
                "module_code": "java",
                "module_title": "Java 从入门到精通",
                "stage_name": "并发与 JVM",
                "chapter_title": '第 25 章 · 虚拟线程 "Pinning" 排查',
                "article_url": "/blog/posts/java-vt/",
                "excerpt": "虚拟线程在 synchronized 块内阻塞 I/O 会钉住载体线程。" * 80,
            }
        )
        self.assertLessEqual(len(ch_ctx["excerpt"]), 2400)
        block = format_active_chapter_block(ch_ctx)
        self.assertIn("<active_chapter", block)
        self.assertNotIn('""Pinning""', block)

        msgs_plain, stats_plain = build_rag_messages_with_stats(
            "总结一下本节重点",
            [hit],
            grounded=True,
            category="Java学习路线",
            today_str="2027-01-01",
        )
        msgs_ch, stats_ch = build_rag_messages_with_stats(
            "总结一下本节重点",
            [hit],
            grounded=True,
            category="Java学习路线",
            chapter_context=ch_ctx,
            today_str="2027-01-01",
        )

        # Layer 1 System Prompt 与 prefix_hash 100% 不变
        self.assertEqual(msgs_ch[0]["content"], STUDY_SYSTEM_PROMPT)
        self.assertEqual(stats_plain.prefix_hash, stats_ch.prefix_hash)
        self.assertNotIn("<active_chapter", msgs_ch[0]["content"])
        self.assertIn("<active_chapter", msgs_ch[-1]["content"])

        # 无博客命中但携带章节正文时，依然基于 <active_chapter> 正常装配
        msgs_excerpt_only, _ = build_rag_messages_with_stats(
            "通俗讲透本节核心",
            [],
            grounded=True,
            chapter_context=ch_ctx,
            today_str="2027-01-01",
        )
        self.assertIn("<active_chapter", msgs_excerpt_only[-1]["content"])
        self.assertIn("主要一手参考依据", msgs_excerpt_only[-1]["content"])

        # 指代问句自动补全章节标题，完整主题问句不重复堆砌
        enriched = enrich_query_with_chapter("总结一下本节重点", ch_ctx)
        self.assertIn("第 25 章", enriched)
        unchanged = enrich_query_with_chapter(
            "请详细对比 Java ReentrantLock 公平锁与非公平锁在 AQS 队列竞争下的吞吐量差异及生产选型建议",
            ch_ctx,
        )
        self.assertNotIn("第 25 章", unchanged)


@unittest.skipUnless(HAS_LANGGRAPH, "当前环境未安装 langgraph，跳过 M5 LangGraph 章节联动测试")
class TestM5LangGraphChapterIntegration(unittest.TestCase):
    def test_langgraph_chapter_context_grounds_without_kb_hit(self) -> None:
        from app.llm.provider import TurnResult
        from app.study.graph import _AGENT_SYSTEM_PROMPT, run_study_agent_graph

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            posts = root / "posts"
            posts.mkdir()
            (posts / "unrelated.md").write_text(
                "---\ntitle: 'SQL 索引基础'\npublished: 2026-12-28\ncategory: SQL学习路线\ndraft: false\n---\n\n## B+树\n\nB+树叶子节点有序串联。\n",
                encoding="utf-8",
            )
            kb_db = root / "kb.db"
            user_db = root / "user.db"
            ckpt_db = root / "ckpt.db"
            ingest_directory(posts, db_path=kb_db)
            store.init_db(user_db)

            @dataclass
            class _SpyProvider:
                seen_messages: list[list[dict[str, Any]]] = field(default_factory=list)

                async def chat_with_tools(
                    self,
                    messages: list[dict[str, Any]],
                    tools: list[dict[str, Any]] | None = None,
                    tool_choice: Any = None,
                    usage_out: dict[str, Any] | None = None,
                    enable_thinking: bool = False,
                ) -> TurnResult:
                    self.seen_messages.append([dict(m) for m in messages])
                    if usage_out is not None:
                        usage_out.update(prompt_tokens=600, completion_tokens=80, total_tokens=680, cached_tokens=320)
                    return TurnResult(content="已基于当前阅读章节为你梳理要点。", tool_calls=[], finish_reason="stop")

            spy = _SpyProvider()
            ctx = ToolRuntimeContext(uid="c:m5_lg", cookie="fake", category="all", kb_db_path=str(kb_db))
            out = asyncio.run(
                run_study_agent_graph(
                    run_uuid="m5lg001",
                    uid="c:m5_lg",
                    query="总结一下本节 Rust 所有权的核心规则",
                    category="all",
                    rerank_mode="heuristic",
                    history=[],
                    chapter_context={
                        "module_title": "Rust 编程语言",
                        "chapter_title": "第 04 课 · 所有权与借用",
                        "excerpt": "Rust 中每个值在同一时刻只能有一个所有者，借用检查器在编译期防止悬垂引用。",
                    },
                    force_agent=True,
                    ctx=ctx,
                    provider=spy,
                    checkpoint_db_path=ckpt_db,
                    user_db_path=user_db,
                )
            )
            self.assertEqual(out["status"], "completed")
            self.assertTrue(out["state"]["grounded"])
            sent = spy.seen_messages[0]
            self.assertEqual(sent[0]["content"], _AGENT_SYSTEM_PROMPT)
            self.assertIn("<active_chapter", sent[-1]["content"])
            self.assertIn("所有权与借用", sent[-1]["content"])
            self.assertTrue(any(st.get("stage") == "chapter" for st in out["state"]["steps"]))


if __name__ == "__main__":
    unittest.main()
