"""M2 Study Copilot 自动化单元测试（零第三方依赖，覆盖多轮改写、精排、降级、拒答与评测引擎）。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

from app.study import eval_rag, store
from app.study.ingest import ingest_directory
from app.study.prompts import STUDY_SYSTEM_PROMPT, build_rag_messages
from app.study.reranker import heuristic_rerank, llm_listwise_rerank
from app.study.retriever import retrieve_async, retrieve_sync
from app.study.rewriter import (
    expand_technical_query,
    is_non_tech_ood,
    needs_coreference_rewrite,
    rewrite_query_async,
    rewrite_query_sync,
)

DOC_VT = """---
title: '第 25 章 · 并发编程精通：Java 21 虚拟线程与 Pinning 排查'
published: 2026-12-28
category: Java学习路线
draft: false
---

## 虚拟线程与 Pinning 排查

在 Java 21 中，虚拟线程在 synchronized 同步块内执行阻塞 I/O 会钉住载体线程（Pinning）。
生产排查参数为 `-Djdk.tracePinnedThreads=short`，规避方式是将含 I/O 的锁替换为 `ReentrantLock`。
"""

DOC_PROXY = """---
title: '第 26 章 · 反射、JDK 动态代理与 CGLIB 机制'
published: 2026-12-28
category: Java学习路线
draft: false
---

## JDK 动态代理 vs CGLIB

JDK 动态代理基于接口在运行期生成代理类，CGLIB 基于 ASM 继承目标类生成子类，不能代理 final 方法。
"""

DOC_SELF_CONTAM = """---
title: '后端 01 · M1 闭环：博客 RAG 与低分拒答'
published: 2026-12-29
category: 伴学Agent实战
draft: false
---

## 低置信度拒答实测

提问「今天上海实时气温多少度？明天会下雨吗？」：线上实测 37ms 完成拒答，0 Token 幻觉风险。
"""


@dataclass
class _MockTurn:
    content: str


class _MockFastProvider:
    def __init__(self, reply: str | Exception) -> None:
        self._reply = reply

    async def chat_with_tools(self, messages, **kwargs):
        if isinstance(self._reply, Exception):
            raise self._reply
        return _MockTurn(content=self._reply)


class TestM2HybridAndEval(unittest.TestCase):
    def test_non_tech_ood_guard_avoids_self_contamination_and_preserves_tech(self) -> None:
        self.assertTrue(is_non_tech_ood("今天上海实时气温多少度？明天会下雨吗？"))
        self.assertTrue(is_non_tech_ood("贵州茅台今天收盘股价涨了多少？"))
        self.assertTrue(is_non_tech_ood("帮我写一首中秋七言绝句古诗"))
        # 包含技术锚点的不能被误拦截
        self.assertFalse(is_non_tech_ood("RAG 拒答测试里上海实时气温为什么会触发自污染？"))
        self.assertFalse(is_non_tech_ood("Java 21 虚拟线程 Pinning 怎么排查？"))

    def test_coreference_rewrite_rules_and_llm_with_fail_open(self) -> None:
        history = [
            {"role": "user", "content": "Java 里的 JDK 动态代理是怎么工作的？"},
            {"role": "assistant", "content": "JDK 动态代理基于接口生成代理类。"},
        ]
        self.assertTrue(needs_coreference_rewrite("那它和 CGLIB 区别呢？", history))
        self.assertFalse(needs_coreference_rewrite("Java 21 虚拟线程原理", []))

        # 1) 离线规则兜底
        rw_sync = rewrite_query_sync("那它和 CGLIB 区别呢？", history)
        self.assertIn("jdk", rw_sync.standalone_query.lower())
        self.assertIn("CGLIB", rw_sync.standalone_query)
        self.assertGreaterEqual(len(rw_sync.expanded_queries), 1)

        # 2) 快模型 JSON 改写成功路径
        mock_ok = _MockFastProvider(
            json.dumps({"standalone": "JDK 动态代理和 CGLIB 字节码代理的底层区别", "alt": "JDK Proxy CGLIB ASM"}, ensure_ascii=False)
        )
        rw_llm = asyncio.run(rewrite_query_async("那它和 CGLIB 区别呢？", history, fast_provider=mock_ok))
        self.assertTrue(rw_llm.used_llm)
        self.assertEqual(rw_llm.standalone_query, "JDK 动态代理和 CGLIB 字节码代理的底层区别")
        self.assertIn("JDK Proxy CGLIB ASM", rw_llm.expanded_queries)

        # 3) 快模型超时/报错自动 fail-open 回落规则层
        mock_err = _MockFastProvider(TimeoutError("gateway timeout"))
        rw_fb = asyncio.run(rewrite_query_async("那它和 CGLIB 区别呢？", history, fast_provider=mock_err))
        self.assertFalse(rw_fb.used_llm)
        self.assertEqual(rw_fb.reason, "rule_coref")
        self.assertIn("jdk", rw_fb.standalone_query.lower())

        # 4) 同义词桥接对库外问题不乱补词
        self.assertIsNone(expand_technical_query("今天上海实时气温多少度"))
        self.assertIsNotNone(expand_technical_query("JDK 21 协程被锁卡死怎么办"))

    def test_heuristic_and_llm_reranker_with_fail_open_and_refusal(self) -> None:
        cands = [
            {
                "chunk_id": "other#c1",
                "parent_id": "other#p1",
                "slug": "other-doc",
                "title": "杂项记录",
                "category": "随笔",
                "heading_path": "随记",
                "text": "今天随便聊了一下锁定目标和代理模式概念。",
                "score": 4.2,
                "channel": "bm25",
            },
            {
                "chunk_id": "proxy#c1",
                "parent_id": "proxy#p1",
                "slug": "java-26-proxy",
                "title": "第 26 章 · JDK 动态代理与 CGLIB",
                "category": "Java学习路线",
                "heading_path": "JDK 动态代理 vs CGLIB",
                "text": "JDK 动态代理基于接口生成代理类，CGLIB 基于 ASM 生成子类。",
                "score": 3.8,
                "channel": "bm25+bm25_exp",
            },
        ]

        ranked = heuristic_rerank("JDK 动态代理与 CGLIB 区别", cands)
        self.assertEqual(ranked[0]["slug"], "java-26-proxy")

        # LLM Listwise 精排正常打分
        mock_llm = _MockFastProvider('{"scores": [{"idx": 1, "score": 9}, {"idx": 2, "score": 2}]}')
        rr_ok = asyncio.run(llm_listwise_rerank("JDK 动态代理与 CGLIB 区别", cands, fast_provider=mock_llm))
        self.assertTrue(rr_ok.used_llm)
        self.assertEqual(rr_ok.mode, "llm")
        self.assertEqual(rr_ok.top_relevance, 9.0)
        self.assertEqual(rr_ok.candidates[0]["slug"], "java-26-proxy")

        # LLM 返回非法 JSON 时自动无感降级为 heuristic
        mock_bad = _MockFastProvider("not-valid-json")
        rr_fb = asyncio.run(llm_listwise_rerank("JDK 动态代理与 CGLIB 区别", cands, fast_provider=mock_bad))
        self.assertFalse(rr_fb.used_llm)
        self.assertEqual(rr_fb.mode, "heuristic")
        self.assertEqual(rr_fb.candidates[0]["slug"], "java-26-proxy")

    def test_end_to_end_multi_turn_self_contamination_and_eval_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            posts_dir = Path(tmp) / "posts"
            posts_dir.mkdir()
            kb_db = Path(tmp) / "study-kb.db"
            user_db = Path(tmp) / "ai-lab.db"
            ds_path = Path(tmp) / "golden.json"

            (posts_dir / "java-25-vt.md").write_text(DOC_VT, encoding="utf-8")
            (posts_dir / "java-26-proxy.md").write_text(DOC_PROXY, encoding="utf-8")
            (posts_dir / "study-be-01.md").write_text(DOC_SELF_CONTAM, encoding="utf-8")
            ingest_directory(posts_dir, db_path=kb_db)

            # 1) 即使博客原文引用了「今天上海实时气温多少度」，OOD 护栏也必须 100% 拒答
            res_ood = retrieve_sync("今天上海实时气温多少度？明天会下雨吗？", db_path=kb_db)
            self.assertFalse(res_ood.grounded)
            self.assertEqual(res_ood.rewrite_reason, "ood_guard")

            # 2) 多轮追问经改写准确命中虚拟线程文档
            hist = [{"role": "user", "content": "Java 21 虚拟线程为什么会发生 Pinning？"}]
            res_mt = retrieve_sync(
                "那排查它加什么参数，锁怎么换？",
                history=hist,
                enable_rewrite=True,
                enable_synonym_expansion=True,
                rerank_mode="heuristic",
                db_path=kb_db,
            )
            self.assertTrue(res_mt.grounded)
            self.assertEqual(res_mt.hits[0].slug, "java-25-vt")

            # 3) 多轮 prompt 保持 Layer 1 System 严格静态
            msgs = build_rag_messages(
                "那排查它加什么参数？",
                res_mt.hits,
                grounded=True,
                history=hist,
                rewritten_query=res_mt.rewritten_query,
            )
            self.assertEqual(msgs[0]["content"], STUDY_SYSTEM_PROMPT)
            self.assertEqual(msgs[1]["role"], "user")
            self.assertIn("已结合上下文补全检索意图", msgs[-1]["content"])

            # 4) 异步 retrieve_async + Mock LLM 精排低分强拒答
            low_rel_provider = _MockFastProvider('{"scores": [{"idx": 1, "score": 1}]}')
            res_low = asyncio.run(
                retrieve_async(
                    "虚拟线程怎么排查",
                    rerank_mode="llm",
                    use_llm_rewrite=False,
                    fast_provider=low_rel_provider,
                    db_path=kb_db,
                )
            )
            self.assertFalse(res_low.grounded)
            self.assertEqual(res_low.top_relevance, 1.0)

            # 5) 黄金评测集运行与 study_eval_runs 持久化读取
            ds_path.write_text(
                json.dumps(
                    {
                        "version": "test-3q",
                        "cases": [
                            {"id": "t1", "bucket": "concept", "query": "JDK 21 协程被锁阻塞怎么规避", "expected_slugs": ["java-25-vt"], "expected_grounded": True},
                            {"id": "t2", "bucket": "multi_turn", "history": hist, "query": "那排查它加什么参数？", "expected_slugs": ["java-25-vt"], "expected_grounded": True},
                            {"id": "t3", "bucket": "out_of_domain", "query": "今天上海实时气温多少度？", "expected_slugs": [], "expected_grounded": False},
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            report = asyncio.run(eval_rag.run_benchmark(dataset_path=ds_path, kb_db_path=kb_db))
            self.assertEqual(report["dataset_version"], "test-3q")
            m2_row = [c for c in report["configs"] if c["key"] == "m2_multi_rrf"][0]["metrics"]
            self.assertEqual(m2_row["recall_at_5"], 1.0)
            self.assertEqual(m2_row["refusal_rate"], 1.0)

            eid = store.save_eval_run(
                dataset_version=report["dataset_version"],
                config={"kb_docs": report["kb_docs"]},
                metrics={"configs": report["configs"]},
                details=report["latest_records"],
                db_path=user_db,
            )
            latest = store.get_latest_eval_run(db_path=user_db)
            self.assertIsNotNone(latest)
            assert latest is not None
            self.assertEqual(latest["id"], eid)
            self.assertEqual(latest["dataset_version"], "test-3q")


if __name__ == "__main__":
    unittest.main()
