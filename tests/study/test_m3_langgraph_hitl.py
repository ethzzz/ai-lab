"""M3 Study Copilot 自动化单元测试：LWW+墓碑合并、工具安全边界、并发乐观锁幂等与 LangGraph 重启续跑。

纯 Python 标准库可跑通核心契约/并发/LWW 测试；当运行环境安装了 `langgraph` + `langgraph-checkpoint-sqlite`
（例如线上 Linux `.venv`），自动执行真实的 `AsyncSqliteSaver` 跨实例重启续跑与 HITL 审批端到端测试。
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.study import store
from app.study.graph import should_use_agent_graph
from app.study.ingest import ingest_directory
from app.study.memory_sync import (
    CorruptedCloudMemoryError,
    build_flashcard_memory_items,
    key_of,
    merge_memory,
    normalize_cloud_data,
    prune_tombstones,
)
from app.study.notelab_client import NotelabClient
from app.study.tools import TOOL_SCHEMAS, ToolRuntimeContext

HAS_LANGGRAPH = bool(
    importlib.util.find_spec("langgraph")
    and importlib.util.find_spec("langgraph.checkpoint.sqlite.aio")
)

SAMPLE_DOC = """---
title: '第 25 章 · Java 21 虚拟线程与 Pinning 排查'
published: 2026-12-28
category: Java学习路线
draft: false
---

## 虚拟线程 Pinning 排查与规避

在 Java 21 中，虚拟线程在 synchronized 同步块内执行阻塞 I/O 会钉住载体线程（Pinning）。
生产排查加 `-Djdk.tracePinnedThreads=short`，规避方案是改用 `ReentrantLock` 或升级 JDK 24+。
"""


class _FakeNotelabClient(NotelabClient):
    """内存模拟 notelab-java /api/c/game/save?game=memory 与 /api/c/study/progress。"""

    def __init__(self, initial_cloud: dict[str, Any]) -> None:
        super().__init__(base_url="http://mock-java")
        self.cloud_raw: str = json.dumps(initial_cloud, ensure_ascii=False)
        self.push_count: int = 0
        self.progress_calls: int = 0

    async def pull_memory_cloud(self, cookie: str) -> dict[str, list[dict[str, Any]]]:
        return normalize_cloud_data(self.cloud_raw)

    async def push_memory_cloud(
        self,
        cookie: str,
        items: list[dict[str, Any]],
        tombstones: list[dict[str, Any]],
    ) -> bool:
        self.push_count += 1
        self.cloud_raw = json.dumps({"items": items, "tombstones": tombstones}, ensure_ascii=False)
        return True

    async def get_study_progress_summary(self, cookie: str, *, module_hint: str = "") -> dict[str, Any]:
        self.progress_calls += 1
        return {
            "done_count": 12,
            "learning_count": 2,
            "active_modules": [{"code": "java", "title": "Java从入门到精通", "done": 12, "learning": 2, "total": 30, "percent": 40.0}],
            "in_progress_chapters": [{"module": "Java从入门到精通", "title": "第 25 章 · 虚拟线程"}],
        }


@dataclass
class _MockCall:
    id: str
    name: str
    arguments: str


@dataclass
class _MockTurn:
    content: str = ""
    tool_calls: list[_MockCall] = field(default_factory=list)
    finish_reason: str = "stop"

    def to_assistant_message(self) -> dict[str, Any]:
        msg: dict[str, Any] = {"role": "assistant", "content": self.content or None}
        if self.tool_calls:
            msg["tool_calls"] = [
                {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": tc.arguments}}
                for tc in self.tool_calls
            ]
        return msg


class _ScriptedProvider:
    def __init__(self, turns: list[_MockTurn]) -> None:
        self._turns = list(turns)
        self.calls = 0

    async def chat_with_tools(self, messages, tools=None, tool_choice=None, usage_out=None, enable_thinking=False):
        self.calls += 1
        if usage_out is not None:
            usage_out.update(prompt_tokens=120, completion_tokens=40, total_tokens=160)
        return self._turns.pop(0) if self._turns else _MockTurn(content="已完成。")


class TestM3LangGraphAndHitl(unittest.TestCase):
    def test_tool_schemas_never_expose_uid_or_cookie(self) -> None:
        """安全底线：任何工具 Schema 严禁暴露 uid / cookie 给模型填写。"""
        for schema in TOOL_SCHEMAS:
            props = schema["function"]["parameters"].get("properties") or {}
            for forbidden in ("uid", "user_id", "cookie", "token"):
                self.assertNotIn(forbidden, props, f"{schema['function']['name']} 不得暴露 {forbidden}")

    def test_lww_tombstone_merge_zero_data_loss_and_corrupted_json_guard(self) -> None:
        """LWW + 墓碑安全合并：保留既有摘录/习惯/片段/闪卡、遵守墓碑优先、损坏 JSON 必须拒写。"""
        with self.assertRaises(CorruptedCloudMemoryError):
            normalize_cloud_data("{broken-json")

        # 模拟 c_game_save.data_json 存的是字符串，含 4 个 kind 的既有数据 + 一座旧墓碑
        remote_raw = json.dumps(
            {
                "items": [
                    {"id": "ex-1", "kind": "excerpt", "title": "旧摘录A", "body": "保留", "tags": [], "createdAt": 100, "updatedAt": 100},
                    {"id": "sn-1", "kind": "snippet", "title": "SQL模板", "body": "SELECT 1", "tags": [], "createdAt": 100, "updatedAt": 100},
                    {"id": "hb-1", "kind": "habit", "title": "每天刷题", "body": "1题", "tags": [], "createdAt": 100, "updatedAt": 100},
                    {"id": "fc-old", "kind": "flashcard", "title": "旧闪卡", "body": "old", "tags": [], "createdAt": 100, "updatedAt": 100},
                    {"id": "fc-del", "kind": "flashcard", "title": "已删闪卡", "body": "old", "tags": [], "createdAt": 100, "updatedAt": 150},
                ],
                "tombstones": [{"key": "flashcard:已删闪卡", "at": 200}],
            },
            ensure_ascii=False,
        )
        remote = normalize_cloud_data(remote_raw)
        incoming = build_flashcard_memory_items(
            [
                {"title": "虚拟线程 Pinning", "question": "怎么排查？", "answer": "-Djdk.tracePinnedThreads=short", "tags": ["Java"]},
                {"title": "旧闪卡", "question": "更新后问题", "answer": "更新后答案", "tags": ["Java"]},
            ],
            now_ms=500,
        )
        merged = merge_memory(incoming, remote["items"], remote["tombstones"])
        keys = {key_of(it) for it in merged["items"]}

        # 非 flashcard 的全部既有数据 0 丢失
        self.assertIn("excerpt:旧摘录A", keys)
        self.assertIn("snippet:SQL模板", keys)
        self.assertIn("habit:每天刷题", keys)
        # 新卡写入 + 旧卡按逻辑键 LWW 更新且不产生重复副本
        self.assertIn("flashcard:虚拟线程 Pinning", keys)
        self.assertEqual(sum(1 for it in merged["items"] if key_of(it) == "flashcard:旧闪卡"), 1)
        updated_old = [it for it in merged["items"] if key_of(it) == "flashcard:旧闪卡"][0]
        self.assertEqual(updated_old["updatedAt"], 501)
        # 墓碑生效：updatedAt=150 <= at=200 的「已删闪卡」不得复活
        self.assertNotIn("flashcard:已删闪卡", keys)

        # 删后重建：新写入 updatedAt=600 > at=200 应保留
        recreated = build_flashcard_memory_items(
            [{"title": "已删闪卡", "question": "重建", "answer": "新内容", "tags": []}],
            now_ms=600,
        )
        merged2 = merge_memory(recreated, remote["items"], remote["tombstones"])
        self.assertIn("flashcard:已删闪卡", {key_of(it) for it in merged2["items"]})
        self.assertEqual(len(prune_tombstones([{"key": "a", "at": 1000}], now_ms=1000)), 1)

    def test_optimistic_cas_and_idempotency_prevent_concurrent_double_write(self) -> None:
        """并发双击审批防护：乐观锁 CAS 仅放行一次，幂等键二次争抢返回已存在记录。"""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ai-lab.db"
            store.init_db(db)
            store.create_run(
                uid="u100",
                run_uuid="run-abc123",
                thread_id="u100:run-abc123",
                query="生成闪卡",
                category="all",
                retrieval_mode="multi_rrf",
                grounded=True,
                steps=[],
                citations=[],
                answer="等待审批",
                status="waiting_approval",
                pending_approval={"run_id": "run-abc123", "version": 1, "idempotency_key": "run-abc123:c1", "items": []},
                ttft_ms=100,
                total_ms=200,
                usage={},
                model="ai-chat",
                db_path=db,
            )

            # 跨用户不可抢占
            self.assertIsNone(store.claim_approval_resume("run-abc123", "u999", 1, db_path=db))
            # 第一次 CAS 成功（version 1 -> 2, status -> resuming）
            first = store.claim_approval_resume("run-abc123", "u100", 1, db_path=db)
            self.assertIsNotNone(first)
            assert first is not None
            self.assertEqual(first["version"], 2)
            self.assertEqual(first["status"], "resuming")
            # 第二次相同 version 并发抢占必须被 CAS 拦截
            second = store.claim_approval_resume("run-abc123", "u100", 1, db_path=db)
            self.assertIsNone(second)

            # 幂等键原子争抢
            ok1, prev1 = store.try_claim_tool_execution(
                idempotency_key="run-abc123:c1",
                run_uuid="run-abc123",
                uid="u100",
                tool_name="propose_flashcards",
                args_payload=[{"title": "T1"}],
                db_path=db,
            )
            self.assertTrue(ok1)
            self.assertIsNone(prev1)
            store.finish_tool_execution("run-abc123:c1", status="succeeded", result={"written_count": 1}, db_path=db)

            ok2, prev2 = store.try_claim_tool_execution(
                idempotency_key="run-abc123:c1",
                run_uuid="run-abc123",
                uid="u100",
                tool_name="propose_flashcards",
                args_payload=[{"title": "T1"}],
                db_path=db,
            )
            self.assertFalse(ok2)
            self.assertIsNotNone(prev2)
            assert prev2 is not None
            self.assertEqual(prev2["result"]["written_count"], 1)

    def test_intent_router(self) -> None:
        self.assertTrue(should_use_agent_graph("帮我把虚拟线程知识点生成 2 张速查卡"))
        self.assertTrue(should_use_agent_graph("看看我目前的 NoteLab 学习进度和薄弱环节"))
        self.assertTrue(should_use_agent_graph("围绕 RAG 出 3 道随堂测验题考考我"))
        self.assertFalse(should_use_agent_graph("Java 21 虚拟线程为什么会发生 Pinning？"))
        self.assertFalse(should_use_agent_graph("今天上海实时气温多少度？"))

    def test_study_progress_parses_java_catalog_flat_items_shape(self) -> None:
        """契约对齐：notelab-java StudyRoadmapDao.loadCatalogTree 返回 module.items 扁平数组（含 stage_name）。"""

        class _StubProgressClient(NotelabClient):
            async def _request_json(self, method: str, path: str, *, cookie: str = "", json_body=None):
                if path == "/api/c/study/progress":
                    return {
                        "done_count": 1,
                        "learning_count": 1,
                        "recent": {"item_id": 102, "module_code": "java", "status": 1},
                        "items": {
                            "101": {"item_id": 101, "module_id": 1, "status": 2, "note": "已掌握", "updated_at": "2026-12-29"},
                            "102": {"item_id": 102, "module_id": 1, "status": 1, "note": "Pinning 待练", "updated_at": "2026-12-30"},
                        },
                    }
                if path == "/api/c/study/catalog":
                    return {
                        "modules": [
                            {
                                "id": 1,
                                "code": "java",
                                "title": "Java从入门到精通",
                                "items": [
                                    {"id": 101, "stage_name": "基础阶段", "title": "第 1 章 · JVM 内存模型", "article_url": "/blog/posts/java-01/"},
                                    {"id": 102, "stage_name": "并发阶段", "title": "第 25 章 · 虚拟线程", "article_url": "/blog/posts/java-25/"},
                                    {"id": 103, "stage_name": "并发阶段", "title": "第 26 章 · 锁优化", "article_url": "/blog/posts/java-26/"},
                                ],
                            }
                        ]
                    }
                raise AssertionError(f"unexpected path: {path}")

        summary = asyncio.run(_StubProgressClient().get_study_progress_summary("notelab_c_session=ok"))
        self.assertEqual(summary["done_count"], 1)
        self.assertEqual(summary["learning_count"], 1)
        self.assertEqual(len(summary["active_modules"]), 1)
        self.assertEqual(summary["active_modules"][0]["total"], 3)
        self.assertEqual(summary["active_modules"][0]["percent"], 33.3)
        self.assertEqual(summary["in_progress_chapters"][0]["title"], "第 25 章 · 虚拟线程")
        self.assertEqual(summary["in_progress_chapters"][0]["stage"], "并发阶段")
        self.assertEqual(summary["recommended_next"][0]["title"], "第 26 章 · 锁优化")

    @unittest.skipUnless(HAS_LANGGRAPH, "本地未安装 langgraph，在服务端 .venv 执行完整 Checkpoint 重启续跑测试")
    def test_langgraph_sqlite_checkpoint_interrupt_restart_and_idempotent_resume(self) -> None:
        """端到端验收：LangGraph interrupt() 落盘 SQLite → 模拟服务重启重建图实例 → Command(resume) 完成无损合并写入。"""
        from app.study.graph import resume_study_agent_graph, run_study_agent_graph

        async def _scenario() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                posts_dir = Path(tmp) / "posts"
                posts_dir.mkdir()
                (posts_dir / "java-25.md").write_text(SAMPLE_DOC, encoding="utf-8")
                kb_db = Path(tmp) / "study-kb.db"
                user_db = Path(tmp) / "ai-lab.db"
                ckpt_db = Path(tmp) / "study-checkpoints.db"
                ingest_directory(posts_dir, db_path=kb_db)
                store.init_db(user_db)

                fake_java = _FakeNotelabClient(
                    {
                        "items": [
                            {"id": "ex-keep", "kind": "excerpt", "title": "保留摘录", "body": "绝不能丢", "tags": [], "createdAt": 100, "updatedAt": 100}
                        ],
                        "tombstones": [],
                    }
                )
                ctx = ToolRuntimeContext(
                    uid="u42",
                    cookie="notelab_c_session=valid-mock",
                    category="Java学习路线",
                    kb_db_path=str(kb_db),
                    notelab_client=fake_java,
                )
                provider = _ScriptedProvider(
                    [
                        _MockTurn(
                            tool_calls=[
                                _MockCall(
                                    id="call_prog_1",
                                    name="get_my_study_progress",
                                    arguments=json.dumps({"module_hint": "Java"}, ensure_ascii=False),
                                ),
                                _MockCall(
                                    id="call_fc_1",
                                    name="propose_flashcards",
                                    arguments=json.dumps(
                                        {
                                            "cards": [
                                                {
                                                    "title": "虚拟线程 Pinning 排查",
                                                    "question": "Java 21 虚拟线程发生 Pinning 怎么排查？",
                                                    "answer": "加 -Djdk.tracePinnedThreads=short，热点 IO 锁改 ReentrantLock。",
                                                    "tags": ["Java", "虚拟线程"],
                                                }
                                            ]
                                        },
                                        ensure_ascii=False,
                                    ),
                                ),
                            ]
                        )
                    ]
                )

                # 1) 启动运行 → 在 propose_flashcards 处触发 interrupt() 并把 Checkpoint 落盘 ckpt_db
                paused = await run_study_agent_graph(
                    run_uuid="run-restart-01",
                    uid="u42",
                    query="把虚拟线程 Pinning 生成 1 张速查卡存起来",
                    category="Java学习路线",
                    rerank_mode="heuristic",
                    history=[],
                    force_agent=True,
                    ctx=ctx,
                    provider=provider,
                    checkpoint_db_path=ckpt_db,
                    user_db_path=user_db,
                )
                self.assertEqual(paused["status"], "waiting_approval")
                self.assertEqual(fake_java.progress_calls, 1)  # 只读工具先于 interrupt 执行一次
                self.assertEqual(fake_java.push_count, 0)  # 审批前绝对不写云端！
                pa = paused["pending_approval"]
                self.assertEqual(pa["action_type"], "save_flashcards")
                self.assertEqual(len(pa["items"]), 1)

                # 安全底线硬校验：SQLite Checkpoint 磁盘文件绝不得包含用户 Cookie 明文
                ckpt_bytes = ckpt_db.read_bytes()
                self.assertNotIn(b"valid-mock", ckpt_bytes)
                self.assertNotIn(b"notelab_c_session", ckpt_bytes)

                # 2) 模拟进程重启：重新实例化全新上下文，从磁盘 ckpt_db 读取 Checkpoint 原地 resume
                resumed = await resume_study_agent_graph(
                    thread_id=paused["thread_id"],
                    decision={
                        "decision": "edit_and_approve",
                        "edited_cards": [
                            {
                                "title": "虚拟线程 Pinning 排查（人工精修）",
                                "question": "生产如何定位虚拟线程 Pinning？",
                                "answer": "启动加 -Djdk.tracePinnedThreads=short，用 ReentrantLock 替代 synchronized。",
                                "tags": ["Java21"],
                            }
                        ],
                        "idempotency_key": pa["idempotency_key"],
                    },
                    ctx=ToolRuntimeContext(
                        uid="u42",
                        cookie="notelab_c_session=fresh-after-restart",
                        kb_db_path=str(kb_db),
                        notelab_client=fake_java,
                    ),
                    provider=_ScriptedProvider([]),
                    checkpoint_db_path=ckpt_db,
                    user_db_path=user_db,
                )
                self.assertEqual(resumed["status"], "completed")
                self.assertEqual(fake_java.progress_calls, 1)  # 节点拆分生效：resume 重入时绝不重复调用只读工具！
                self.assertEqual(fake_java.push_count, 1)
                cloud_after = json.loads(fake_java.cloud_raw)
                keys = {key_of(it) for it in cloud_after["items"]}
                # 既有摘录 0 丢失 + 人工修改后的新闪卡已入库
                self.assertIn("excerpt:保留摘录", keys)
                self.assertIn("flashcard:虚拟线程 Pinning 排查（人工精修）", keys)

        asyncio.run(_scenario())


if __name__ == "__main__":
    unittest.main()
