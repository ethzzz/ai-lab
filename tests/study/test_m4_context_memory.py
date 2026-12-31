"""M4 Study Copilot 自动化单元测试：KV Cache 稳定前缀、Observation 遮蔽、70% 原子块压缩与长期记忆软覆盖。

纯 Python 标准库可跑通全部核心上下文治理、记忆冲突软覆盖与 uid 隔离测试；
当运行环境安装了 `openai` / `langgraph`（如线上 `.venv`），自动补跑网关缓存解析与 LangGraph M4 端到端集成测试。
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.study import store
from app.study.context_manager import (
    assert_no_orphan_tools,
    canonical_tool_schemas,
    compute_prefix_hash,
    estimate_messages_tokens,
    prepare_agent_messages,
)
from app.study.ingest import ingest_directory
from app.study.memory_engine import (
    apply_memory_operations,
    extract_and_merge_memories,
    has_memory_worthy_signal,
    recall_memories,
)
from app.study.prompts import STUDY_SYSTEM_PROMPT, build_rag_messages_with_stats
from app.study.retriever import RetrievedHit
from app.study.tools import TOOL_SCHEMAS, ToolRuntimeContext

HAS_OPENAI = bool(importlib.util.find_spec("openai"))
HAS_LANGGRAPH = bool(
    importlib.util.find_spec("langgraph")
    and importlib.util.find_spec("langgraph.checkpoint.sqlite.aio")
)


def _sample_hit() -> RetrievedHit:
    return RetrievedHit(
        ref=1,
        chunk_id="doc1#0",
        parent_id="doc1#p0",
        slug="java-aqs",
        title="Java 并发：AQS 源码与锁机制",
        category="Java学习路线",
        heading_path="AQS 队列唤醒",
        anchor="aqs-queue",
        url="/blog/posts/java-aqs/",
        score=0.92,
        channel="bm25",
        snippet="AQS 基于双向 CLH 变体队列管理阻塞线程。",
        parent_content="AQS 内部维护 volatile int state 与双向等待队列，公平锁与非公平锁的差异体现在是否先检查队列前驱。",
    )


class TestM4ContextGovernance(unittest.TestCase):
    def test_kv_cache_prefix_hash_stable_across_dynamic_tail_changes(self) -> None:
        hit = _sample_hit()
        msgs_a, stats_a = build_rag_messages_with_stats(
            "AQS 的队列唤醒机制是什么？",
            [hit],
            grounded=True,
            category="Java学习路线",
            today_str="2026-12-30",
            memories=[
                {
                    "category": "weak_point",
                    "topic": "AQS",
                    "content": "对 AQS 队列唤醒与公平锁还不熟",
                }
            ],
        )
        msgs_b, stats_b = build_rag_messages_with_stats(
            "Netty 的零拷贝怎么实现？",
            [hit],
            grounded=True,
            category="all",
            today_str="2027-01-15",
            memories=[
                {
                    "category": "mastered",
                    "topic": "AQS",
                    "content": "已掌握 AQS 原理",
                },
                {
                    "category": "preference",
                    "topic": "讲解风格",
                    "content": "偏好先看对比表再看源码",
                },
            ],
        )

        # Layer 1 System Prompt 必须 100% 静态无变量
        self.assertEqual(msgs_a[0]["role"], "system")
        self.assertEqual(msgs_a[0]["content"], STUDY_SYSTEM_PROMPT)
        self.assertEqual(msgs_b[0]["content"], STUDY_SYSTEM_PROMPT)
        self.assertEqual(stats_a.prefix_hash, stats_b.prefix_hash)

        # 动态日期与长期记忆必须下沉到最后一条 user 消息，绝不能污染 system
        self.assertNotIn("2026-12-30", msgs_a[0]["content"])
        self.assertNotIn("<learner_memory>", msgs_a[0]["content"])
        self.assertIn("<runtime_context", msgs_a[-1]["content"])
        self.assertIn("<learner_memory>", msgs_a[-1]["content"])
        self.assertEqual(stats_a.memories_attached, 1)
        self.assertEqual(stats_b.memories_attached, 2)

        # 工具注册顺序翻转后，经规范化排序的 prefix_hash 仍完全一致
        h1 = compute_prefix_hash(STUDY_SYSTEM_PROMPT, TOOL_SCHEMAS)
        h2 = compute_prefix_hash(STUDY_SYSTEM_PROMPT, list(reversed(TOOL_SCHEMAS)))
        self.assertEqual(h1, h2)
        names = [t["function"]["name"] for t in canonical_tool_schemas(list(reversed(TOOL_SCHEMAS)))]
        self.assertEqual(names, sorted(names))

    def test_observation_masking_preserves_latest_group_and_cuts_tokens(self) -> None:
        huge_hits = [
            {
                "title": f"Java 并发章节 {i}",
                "snippet": "AQS 队列唤醒与 ReentrantLock 公平锁实现细节 " * 18,
            }
            for i in range(6)
        ]
        huge_payload = json.dumps({"ok": True, "hits": huge_hits}, ensure_ascii=False)
        self.assertGreater(len(huge_payload), 1500)

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": STUDY_SYSTEM_PROMPT},
            {"role": "user", "content": "帮我系统梳理并发锁并结合进度规划复习"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "search_blog_kb", "arguments": '{"query":"AQS"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": huge_payload},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_2",
                        "type": "function",
                        "function": {"name": "search_blog_kb", "arguments": '{"query":"ReentrantLock"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_2", "content": huge_payload},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_3",
                        "type": "function",
                        "function": {"name": "get_my_study_progress", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_3",
                "content": json.dumps({"ok": True, "progress": {"done_count": 15, "learning_count": 2}}),
            },
        ]

        out, stats = prepare_agent_messages(
            messages,
            tools=TOOL_SCHEMAS,
            keep_recent_tool_groups=1,
            budget_tokens=12_000,
        )
        assert_no_orphan_tools(out)
        self.assertEqual(stats.masked_observations, 2)
        self.assertLess(stats.tokens_after, stats.tokens_before)

        tool_msgs = [m for m in out if m["role"] == "tool"]
        self.assertEqual(len(tool_msgs), 3)
        self.assertIn("[Observation 已按上下文预算遮蔽", tool_msgs[0]["content"])
        self.assertIn("[Observation 已按上下文预算遮蔽", tool_msgs[1]["content"])
        # 最近一组工具返回保持完整，不被遮蔽
        self.assertIn('"done_count": 15', tool_msgs[2]["content"])

    def test_70_percent_compaction_atomic_blocks_and_zero_orphan_tools(self) -> None:
        # 构造超预算多轮对话 + 工具原子块 + 故意注入孤儿 tool 与悬空 assistant(tool_calls)
        long_text = "Java 虚拟线程 Pinning 排查与 ReentrantLock 替代方案详解。" * 14
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": STUDY_SYSTEM_PROMPT},
            {"role": "tool", "tool_call_id": "orphan_front", "content": '{"ok": true}'},
            {"role": "user", "content": "第一轮：" + long_text},
            {"role": "assistant", "content": "第一轮回答：" + long_text},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "dangling_no_reply",
                        "type": "function",
                        "function": {"name": "search_blog_kb", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "pair_1",
                        "type": "function",
                        "function": {"name": "search_blog_kb", "arguments": '{"query":"Pinning"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "pair_1", "content": json.dumps({"ok": True, "hits": [{"title": "虚拟线程"}] * 4})},
            {"role": "tool", "tool_call_id": "orphan_mid", "content": '{"stale": true}'},
            {"role": "user", "content": "第二轮：" + long_text},
            {"role": "assistant", "content": "第二轮回答：" + long_text},
            {"role": "user", "content": "第三轮最新问题：请总结刚才的排查参数。"},
        ]

        out, stats = prepare_agent_messages(
            messages,
            tools=TOOL_SCHEMAS,
            budget_tokens=650,
            compaction_ratio=0.70,
        )
        # 绝不能出现任何孤儿 tool 或悬空 tool_calls（否则上游模型接口 400）
        assert_no_orphan_tools(out)
        self.assertGreaterEqual(stats.orphan_tools_removed, 2)
        self.assertGreaterEqual(stats.compacted_blocks, 1)
        self.assertEqual(out[0]["content"], STUDY_SYSTEM_PROMPT)
        self.assertTrue(any("<conversation_summary>" in str(m.get("content", "")) for m in out))
        self.assertIn("第三轮最新问题", out[-1]["content"])
        self.assertLess(estimate_messages_tokens(out), estimate_messages_tokens(messages))


class TestM4LearnerMemoryEngine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "ai-lab.db")
        store.init_db(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_conflict_soft_overwrite_and_uid_isolation(self) -> None:
        uid_a = "c:user_a"
        uid_b = "c:user_b"

        # 1. 第 1 轮：记录 AQS 薄弱点 + 讲解偏好
        res1 = apply_memory_operations(
            uid_a,
            [
                {
                    "op": "ADD",
                    "category": "weak_point",
                    "topic": "AQS",
                    "content": "对 AQS 队列唤醒与公平锁机制不熟，容易和 synchronized 混淆",
                    "importance": 4,
                },
                {
                    "op": "ADD",
                    "category": "preference",
                    "topic": "讲解风格",
                    "content": "偏好先看对比表格与反例代码，再展开底层源码",
                    "importance": 5,
                },
            ],
            source_run_id="run-001",
            db_path=self.db_path,
        )
        self.assertEqual(res1["added"], 2)
        old_aqs_id = res1["written_ids"][0]

        # 2. 跨用户严格隔离：用户 B 不可读、不可删用户 A 的记忆
        self.assertEqual(store.list_memories(uid_b, db_path=self.db_path), [])
        self.assertFalse(store.supersede_memory(old_aqs_id, uid_b, db_path=self.db_path))

        # 3. 第 2 轮：用户状态演进「已掌握 AQS 并开始学 Netty」（即使快模型输出 ADD 也自动触发软覆盖！）
        res2 = apply_memory_operations(
            uid_a,
            [
                {
                    "op": "ADD",
                    "category": "mastered",
                    "topic": "aqs",
                    "content": "已掌握 AQS 等待队列与公平/非公平锁核心原理",
                    "importance": 4,
                },
                {
                    "op": "ADD",
                    "category": "goal",
                    "topic": "Netty",
                    "content": "准备深入学习 Netty 线程模型与零拷贝机制",
                    "importance": 4,
                },
            ],
            source_run_id="run-002",
            db_path=self.db_path,
        )
        self.assertEqual(res2["updated"], 1)
        self.assertEqual(res2["added"], 1)
        new_aqs_id = res2["written_ids"][0]

        # 活跃记忆中仅存在新 mastered 记忆 + preference + Netty goal（绝不出现旧 weak_point 矛盾）
        active = store.list_memories(uid_a, include_superseded=False, db_path=self.db_path)
        self.assertEqual(len(active), 3)
        aqs_active = [m for m in active if m["topic"].lower() == "aqs"]
        self.assertEqual(len(aqs_active), 1)
        self.assertEqual(aqs_active[0]["category"], "mastered")

        # 历史审计视图中旧记忆带 superseded_at 与 superseded_by=new_aqs_id
        all_rows = store.list_memories(uid_a, include_superseded=True, db_path=self.db_path)
        old_row = next(m for m in all_rows if m["memory_id"] == old_aqs_id)
        self.assertTrue(bool(old_row["superseded_at"]))
        self.assertEqual(old_row["superseded_by"], new_aqs_id)

        # 4. 召回排序：问 Netty 时，Netty 目标与讲解偏好排在前列
        recalled = recall_memories(uid_a, "Netty 的 EventLoop 线程模型怎么设计？", limit=3, db_path=self.db_path)
        topics = [m["topic"] for m in recalled]
        self.assertIn("Netty", topics[:2])
        self.assertIn("讲解风格", topics)

        # 5. 一键软遗忘
        self.assertTrue(store.supersede_memory(new_aqs_id, uid_a, superseded_by="user_forgot", db_path=self.db_path))
        counts = store.count_memories(uid_a, db_path=self.db_path)
        self.assertEqual(counts, {"active": 2, "superseded": 2})

    def test_async_extract_and_merge_with_fake_fast_provider(self) -> None:
        uid = "c:extract_user"
        old = store.add_memory(
            uid=uid,
            category="weak_point",
            topic="AQS",
            content="不熟 AQS 队列唤醒",
            importance=4,
            db_path=self.db_path,
        )

        # 明显库外闲聊应前置跳过
        self.assertFalse(has_memory_worthy_signal("今天上海气温多少度？", "无法回答"))

        @dataclass
        class _FakeTurn:
            content: str

        class _FakeFastProvider:
            called: int = 0

            async def chat_with_tools(self, messages: list[dict[str, Any]], **kwargs: Any) -> _FakeTurn:
                self.called += 1
                return _FakeTurn(
                    content=json.dumps(
                        {
                            "operations": [
                                {
                                    "op": "UPDATE",
                                    "target_memory_id": old["memory_id"],
                                    "category": "mastered",
                                    "topic": "AQS",
                                    "content": "已掌握 AQS 原理，可顺畅分析公平锁",
                                    "importance": 4,
                                },
                                {
                                    "op": "ADD",
                                    "category": "goal",
                                    "topic": "Netty",
                                    "content": "开始系统学习 Netty 高性能网络编程",
                                    "importance": 4,
                                },
                            ]
                        },
                        ensure_ascii=False,
                    )
                )

        fp = _FakeFastProvider()
        out = asyncio.run(
            extract_and_merge_memories(
                uid=uid,
                query="我已经掌握 AQS 了，接下来开始学 Netty，帮我梳理学习路线",
                answer="太棒了！既然已经掌握 AQS 并发底层，接下来学习 Netty 可以重点看 Reactor 线程模型与 ByteBuf 零拷贝……" * 2,
                category="Java学习路线",
                source_run_id="run-m4-async",
                fast_provider=fp,
                db_path=self.db_path,
            )
        )
        self.assertEqual(fp.called, 1)
        self.assertEqual(out["updated"], 1)
        self.assertEqual(out["added"], 1)
        active = store.list_memories(uid, db_path=self.db_path)
        self.assertEqual({(m["category"], m["topic"]) for m in active}, {("mastered", "AQS"), ("goal", "Netty")})

    def test_study_runs_persists_cached_tokens_and_context_stats(self) -> None:
        rid = store.create_run(
            uid="c:cache_u",
            run_uuid="m4run001",
            query="测试缓存统计落库",
            category="all",
            retrieval_mode="multi_rrf",
            grounded=True,
            steps=[],
            citations=[],
            answer="测试回答",
            status="completed",
            ttft_ms=120,
            total_ms=450,
            usage={
                "prompt_tokens": 1200,
                "completion_tokens": 180,
                "total_tokens": 1380,
                "cached_tokens": 896,
            },
            context_stats={
                "prefix_hash": "abcd1234ef567890",
                "memories_attached": 2,
                "masked_observations": 1,
                "compacted_blocks": 0,
            },
            model="ai-chat",
            db_path=self.db_path,
        )
        detail = store.get_run(rid, "c:cache_u", db_path=self.db_path)
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual(detail["cached_tokens"], 896)
        self.assertEqual(detail["context_stats"]["memories_attached"], 2)
        self.assertEqual(detail["context_stats"]["masked_observations"], 1)


@unittest.skipUnless(HAS_OPENAI, "当前环境未安装 openai，跳过网关 cached_tokens 解析测试")
class TestM4GatewayCachedTokens(unittest.TestCase):
    def test_extract_cached_tokens_openai_and_deepseek(self) -> None:
        from app.llm.gateway import _extract_cached_tokens, _record_usage

        openai_usage = SimpleNamespace(
            prompt_tokens=1000,
            completion_tokens=100,
            total_tokens=1100,
            prompt_tokens_details=SimpleNamespace(cached_tokens=640),
            model_extra=None,
        )
        out_oai: dict[str, Any] = {}
        _record_usage(openai_usage, out_oai)
        self.assertEqual(out_oai["cached_tokens"], 640)

        deepseek_usage = SimpleNamespace(
            prompt_tokens=900,
            completion_tokens=120,
            total_tokens=1020,
            prompt_tokens_details=None,
            model_extra={"prompt_cache_hit_tokens": 512},
        )
        self.assertEqual(_extract_cached_tokens(deepseek_usage), 512)


@unittest.skipUnless(HAS_LANGGRAPH, "当前环境未安装 langgraph，跳过 M4 Agent 端到端集成测试")
class TestM4LangGraphIntegration(unittest.TestCase):
    def test_agent_graph_attaches_memories_and_tracks_cached_tokens(self) -> None:
        from app.llm.provider import TurnResult
        from app.study.graph import _AGENT_SYSTEM_PROMPT, run_study_agent_graph

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            posts = root / "posts"
            posts.mkdir()
            (posts / "netty.md").write_text(
                "---\ntitle: 'Netty 高性能网络编程'\npublished: 2026-12-28\ncategory: Java学习路线\ndraft: false\n---\n\n"
                "## Netty 零拷贝\n\nNetty 通过 CompositeByteBuf 与 FileRegion 实现用户态与内核态零拷贝。\n",
                encoding="utf-8",
            )
            kb_db = root / "kb.db"
            user_db = root / "user.db"
            ckpt_db = root / "ckpt.db"
            ingest_directory(posts, db_path=kb_db)
            store.init_db(user_db)
            store.add_memory(
                uid="c:m4_graph",
                category="preference",
                topic="讲解风格",
                content="请始终先用对比表格再举例",
                importance=5,
                db_path=user_db,
            )

            @dataclass
            class _SpyProvider:
                seen_messages: list[list[dict[str, Any]]] = field(default_factory=list)
                seen_tool_names: list[list[str]] = field(default_factory=list)

                async def chat_with_tools(
                    self,
                    messages: list[dict[str, Any]],
                    tools: list[dict[str, Any]] | None = None,
                    tool_choice: Any = None,
                    usage_out: dict[str, Any] | None = None,
                    enable_thinking: bool = False,
                ) -> TurnResult:
                    self.seen_messages.append([dict(m) for m in messages])
                    if tools:
                        self.seen_tool_names.append([t["function"]["name"] for t in tools])
                    if usage_out is not None:
                        usage_out.update(
                            prompt_tokens=800,
                            completion_tokens=120,
                            total_tokens=920,
                            cached_tokens=512,
                        )
                    return TurnResult(content="已按你的对比表格偏好梳理 Netty 零拷贝 [1]。", tool_calls=[], finish_reason="stop")

            spy = _SpyProvider()
            ctx = ToolRuntimeContext(
                uid="c:m4_graph",
                cookie="notelab_c_session=fake",
                category="Java学习路线",
                kb_db_path=str(kb_db),
            )
            out = asyncio.run(
                run_study_agent_graph(
                    run_uuid="m4graph001",
                    uid="c:m4_graph",
                    query="帮我梳理 Netty 零拷贝原理",
                    category="Java学习路线",
                    rerank_mode="heuristic",
                    history=[],
                    force_agent=True,
                    ctx=ctx,
                    provider=spy,
                    checkpoint_db_path=ckpt_db,
                    user_db_path=user_db,
                )
            )
            self.assertEqual(out["status"], "completed")
            self.assertEqual(len(spy.seen_messages), 1)
            sent = spy.seen_messages[0]
            self.assertEqual(sent[0]["content"], _AGENT_SYSTEM_PROMPT)
            self.assertIn("<learner_memory>", sent[-1]["content"])
            self.assertIn("请始终先用对比表格再举例", sent[-1]["content"])
            self.assertEqual(spy.seen_tool_names[0], sorted(spy.seen_tool_names[0]))
            self.assertEqual(out["state"]["usage"]["cached_tokens"], 512)
            self.assertEqual(out["state"]["context_stats"]["memories_attached"], 1)


if __name__ == "__main__":
    unittest.main()
