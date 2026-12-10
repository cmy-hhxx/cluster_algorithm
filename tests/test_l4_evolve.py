#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""动态 L4 注册表与演化引擎确定性单测（零联网、全门禁覆盖）。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bin"))

import l4_evolve  # noqa: E402
import l4_registry  # noqa: E402


class _FakeEvolveBackend:
    def __init__(self, data_root: str, l3_rows: list[dict]):
        self.data_root = data_root
        self._l3_rows = l3_rows
        self.bind_calls: list[list[dict]] = []

    def query_clusters(self, *, models=None, group_by="l3", limit=500):
        return list(self._l3_rows)

    def bind_clusters(self, bindings, **kwargs):
        self.bind_calls.append(list(bindings))
        return {"updated": len(bindings), "changes_emitted": len(bindings)}


def _resp_json(obj: dict) -> dict:
    return {"output": [{"content": [{"type": "output_text", "text": json.dumps(obj, ensure_ascii=False)}]}]}


class L4RegistryAndEvolveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_l4_evolve_")
        self._old_env = os.environ.get("CLUSTER_L4_RUNTIME_DIR")
        os.environ["CLUSTER_L4_RUNTIME_DIR"] = self.tmp

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("CLUSTER_L4_RUNTIME_DIR", None)
        else:
            os.environ["CLUSTER_L4_RUNTIME_DIR"] = self._old_env
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_registry_overlay_snapshot_and_rollback(self):
        static = l4_registry.load_static_l4()
        self.assertIn("S9.M2.1.1", static)
        # 基线不可被动态覆盖，动态新叶合并进来
        l4_registry.save_dynamic_l4(
            {
                "S9.M2.1.1": {"name": "越权覆盖基线", "definition": "x", "include": "x", "exclude": "y", "plain": "x"},
                "S5.M4.2.1": {"name": "日期彻底缺失", "definition": "d1", "include": "i1", "exclude": "S5.M4.2.2", "plain": "p1"},
                "S5.M4.2.2": {"name": "抓取远早于目标期", "definition": "d2", "include": "i2", "exclude": "S5.M4.2.1", "plain": "p2"},
            },
            reason="unit-test",
        )
        eff = l4_registry.load_effective_l4()
        self.assertEqual(eff["S9.M2.1.1"]["name"], static["S9.M2.1.1"]["name"])
        self.assertIn("S5.M4.2.1", eff)
        leaves = l4_registry.effective_l4_leaves(["S9.M2.1"])
        self.assertEqual(leaves, ["S9.M2.1", "S5.M4.2"])

        removed = l4_registry.rollback_dynamic_l4("S5.M4.2")
        self.assertEqual(removed, ["S5.M4.2.1", "S5.M4.2.2"])
        self.assertNotIn("S5.M4.2", l4_registry.effective_l4_leaves(["S9.M2.1"]))
        snaps = os.listdir(os.path.join(self.tmp, "snapshots"))
        self.assertGreaterEqual(len(snaps), 1)

    def test_unfit_log_append_and_consumed_filter(self):
        l4_registry.append_unfit_candidates(
            [
                {"problem_id": 10, "leaf": "S9.M2.1", "session_id": "s1", "definition": "d10"},
                {"problem_id": 11, "leaf": "S9.M2.1", "session_id": "s2", "definition": "d11"},
            ]
        )
        rb2 = l4_registry.load_unfit_candidates(consumed_ids={10})
        self.assertEqual([r["problem_id"] for r in rb2], [11])

    def test_registry_accepts_pathlike_data_root(self):
        old = os.environ.pop("CLUSTER_L4_RUNTIME_DIR", None)
        try:
            p_root = Path(self.tmp) / "aime_root"
            self.assertEqual(l4_registry.runtime_dir(p_root), p_root / "taxonomy_runtime")
            self.assertEqual(l4_registry.effective_l4_leaves(["S9.M2.1"], data_root=p_root), ["S9.M2.1"])
            n = l4_registry.append_unfit_candidates(
                [{"problem_id": 99, "leaf": "S9.M2.1", "session_id": "s99"}],
                data_root=p_root,
            )
            self.assertEqual(n, 1)
            self.assertTrue((p_root / "taxonomy_runtime" / "l4_unfit_candidates.jsonl").is_file())
        finally:
            if old is not None:
                os.environ["CLUSTER_L4_RUNTIME_DIR"] = old

    def test_gate2_lint_and_jaccard_dedup(self):
        ok, _, _ = l4_evolve.validate_candidate_children(
            "S5.M4.2",
            [
                {"id": "S5.M4.2.1", "name": "发布日字段为空", "plain": "缺发布日", "definition": "网页完全没有 publish_time", "include": "无时间戳", "exclude": "日期太旧 → S5.M4.2.2"},
                {"id": "S5.M4.2.2", "name": "引用旧年历史文章", "plain": "文章过时", "definition": "带明确旧时间戳但早于目标窗口", "include": "旧年份", "exclude": "无时间戳 → S5.M4.2.1"},
            ],
            mode="split",
        )
        self.assertTrue(ok)

        # 禁用词 + 其他兜底拒收
        ok_bad, msg, _ = l4_evolve.validate_candidate_children(
            "S5.M4.2",
            [
                {"id": "S5.M4.2.1", "name": "其他原因", "plain": "p", "definition": "d", "include": "i", "exclude": "→ S5.M4.2.2"},
                {"id": "S5.M4.2.2", "name": "日期太旧", "plain": "p", "definition": "d2", "include": "i2", "exclude": "→ S5.M4.2.1"},
            ],
            mode="split",
        )
        self.assertFalse(ok_bad)
        self.assertIn("禁用模糊词", msg)

        # 语义高度重复拒收（bigram Jaccard >= 0.65）
        same_def = "页面完全缺少发布时间字段并且无法核验内容日期是否满足要求"
        ok_dup, msg_dup, _ = l4_evolve.validate_candidate_children(
            "S5.M4.2",
            [
                {"id": "S5.M4.2.1", "name": "缺少发布日期信息", "plain": "p1", "definition": same_def, "include": "i1", "exclude": "→ S5.M4.2.2"},
                {"id": "S5.M4.2.2", "name": "缺少发布日期信息二", "plain": "p2", "definition": same_def, "include": "i2", "exclude": "→ S5.M4.2.1"},
            ],
            mode="split",
        )
        self.assertFalse(ok_dup)
        self.assertIn("Jaccard", msg_dup)

        # 整改祈使动词开头拒收
        ok_imp, msg_imp, _ = l4_evolve.validate_candidate_children(
            "S5.M4.1",
            [
                {"id": "S5.M4.1.1", "name": "修正实体错配", "plain": "p1", "definition": "查询目标没出现在回执中", "include": "i1", "exclude": "→ S5.M4.1.2"},
                {"id": "S5.M4.1.2", "name": "通用首页顶替", "plain": "p2", "definition": "只抓回站点首页导航页", "include": "i2", "exclude": "→ S5.M4.1.1"},
            ],
            mode="split",
        )
        self.assertFalse(ok_imp)
        self.assertIn("整改动词", msg_imp)

        # 侵占同环节兄弟 L3 叶子拒收
        ok_sib, msg_sib, _ = l4_evolve.validate_candidate_children(
            "S5.M4.1",
            [
                {"id": "S5.M4.1.1", "name": "他公司页面误召", "plain": "p1", "definition": "抓成别的上市公司的条目内容", "include": "i1", "exclude": "→ S5.M4.1.2"},
                {"id": "S5.M4.1.2", "name": "搜回过期页面", "plain": "p2", "definition": "抓取到的网页时间远早于目标期", "include": "i2", "exclude": "→ S5.M4.1.1"},
            ],
            mode="split",
            parent_meta={"id": "S5.M4.1", "name": "搜回错误对象", "definition": "抓取到的网页与查询主体不符"},
            sibling_l3_nodes=[{"id": "S5.M4.2", "name": "搜回过期页面", "definition": "网页日期早于目标期"}],
        )
        self.assertFalse(ok_sib)
        self.assertIn("S5.M4.2", msg_sib)

    def test_gate3_trial_gates_reject_bad_edge_or_low_absorb(self):
        samples = [{"seq": i, "component": "web_search", "label": "l", "definition": "d", "reason": "r"} for i in range(1, 25)]
        cands = {
            "S5.M4.2.1": {"name": "缺时间戳", "definition": "d1", "include": "i1", "exclude": "S5.M4.2.2", "plain": "p1"},
            "S5.M4.2.2": {"name": "历史过期", "definition": "d2", "include": "i2", "exclude": "S5.M4.2.1", "plain": "p2"},
        }
        # 高 edge 率拒绝
        ok_hi, msg_hi, _ = l4_evolve.verify_trial_split(
            ["http://gw"], "S5.M4.2", cands, samples, max_trial_edge=0.20,
            judge_fn=lambda _g, _l, _s, rows: [{"seq": r["seq"], "path": "S5.M4.2.1" if r["seq"] % 2 else "S5.M4.2.2", "edge": True} for r in rows],
        )
        self.assertFalse(ok_hi)
        self.assertIn("edge 率过高", msg_hi)

        # 正常均衡 + 低 edge 通过
        ok_good, _, info = l4_evolve.verify_trial_split(
            ["http://gw"], "S5.M4.2", cands, samples, max_trial_edge=0.20,
            judge_fn=lambda _g, _l, _s, rows: [{"seq": r["seq"], "path": "S5.M4.2.1" if r["seq"] % 2 else "S5.M4.2.2", "edge": False} for r in rows],
        )
        self.assertTrue(ok_good)
        self.assertEqual(info["edge_rate"], 0.0)

    def test_end_to_end_evolve_split_extend_and_propose_only(self):
        # 准备 Scenario B (S9.M2.1 累计 5 条测试阈值下的 unfit) 与 Scenario A (S5.M4.2 大叶)
        unfit = [
            {"problem_id": 1000 + i, "leaf": "S9.M2.1", "session_id": f"sess_{i}", "component": "synth", "label": "权证错配", "definition": "权证当正股", "reason": "r"}
            for i in range(6)
        ]
        l4_registry.append_unfit_candidates(unfit)
        backend = _FakeEvolveBackend(self.tmp, [{"l3_leaf": "S5.M4.2", "problem_cnt": 5000}])

        seen_prompts = []

        def fake_llm(_gw, prompt):
            seen_prompts.append(prompt)
            if "增量扩类" in prompt or "06 L4" in prompt:
                return _resp_json(
                    {
                        "leaf": "S9.M2.1",
                        "extendable": True,
                        "reason": "权证/认股证误用成独立高频模式",
                        "children": [
                            {
                                "id": "S9.M2.1.4",
                                "name": "权证或结构化票据混用",
                                "plain": "把权证/CBBC/结构化票据行情当成目标正股输出",
                                "definition": "将涡轮、牛熊证或结构化票据报价当正股使用",
                                "include": "回执证券为 warrant/CBBC 而用户问正股",
                                "exclude": "普通股票代码错配 → S9.M2.1.1；同一集团母子公司 → S9.M2.1.2；ETF/期货/代币 → S9.M2.1.3",
                            }
                        ],
                    }
                )
            return _resp_json(
                {
                    "leaf": "S5.M4.2",
                    "splittable": True,
                    "reason": "缺少时间戳与文章过时修复路径不同",
                    "children": [
                        {
                            "id": "S5.M4.2.1",
                            "name": "页面无发布日期戳",
                            "plain": "抓取正文未带 publish_time，无法核对时效",
                            "definition": "来源页缺失 publish_time 元数据导致无法验证是否最新",
                            "include": "publish_time 为空且正文无日期标记",
                            "exclude": "已有明确早于目标窗口的发布时间 → S5.M4.2.2",
                        },
                        {
                            "id": "S5.M4.2.2",
                            "name": "抓取远早于目标期",
                            "plain": "抓取到历史年份或上一周期的旧报道",
                            "definition": "页面携带明确历史日期但大幅早于用户所问交易期",
                            "include": "publish_time 明确存在但早于目标窗口",
                            "exclude": "完全没有 publish_time 字段 → S5.M4.2.1",
                        },
                    ],
                }
            )

        def fake_judge(_gw, leaf, _subs, rows):
            if leaf == "S9.M2.1":
                return [
                    {"seq": r["seq"], "path": "S9.M2.1.4" if r["seq"] >= 1000 else "S9.M2.1.1", "edge": False}
                    for r in rows
                ]
            return [
                {"seq": r["seq"], "path": "S5.M4.2.1" if i % 2 == 0 else "S5.M4.2.2", "edge": False}
                for i, r in enumerate(rows)
            ]

        samples_542 = [{"seq": i, "component": "web_search", "label": "l", "definition": "d", "reason": "r"} for i in range(1, 25)]
        ctrl_921 = [{"seq": i, "component": "synth", "label": "c", "definition": "d", "reason": "r"} for i in range(1, 6)]
        backfills, publishes = [], []
        th = {"min_split_size": 3000, "max_parents": 30, "max_splits_per_run": 1, "min_unfit": 5, "min_unfit_sessions": 5, "max_children": 6, "max_trial_edge": 0.20, "cooldown_days": 14, "new_split_backfill": 2000}

        # 1) --propose-only 不写盘
        res_prop = l4_evolve.run_evolve(
            backend, ["aime_fast"], propose_only=True, thresholds=th,
            gateway_checker=lambda: ["http://gw"], llm_call=fake_llm, judge_fn=fake_judge,
            sample_fetcher=lambda _lf, _lim: samples_542, control_fetcher=lambda _lf, _eids, _lim: ctrl_921,
            backfill_fn=lambda *a, **k: backfills.append(a), publish_fn=lambda *a, **k: publishes.append(a),
        )
        self.assertEqual(len(res_prop["accepted"]), 2)
        self.assertTrue(any("5,000 条（已满足准入 A" in p for p in seen_prompts))
        self.assertFalse(l4_registry.dynamic_l4_path().exists())
        self.assertEqual(backfills, [])

        # 2) 正式执行：原子落盘 + rebind unfit + 限量回补 + 发版
        res_real = l4_evolve.run_evolve(
            backend, ["aime_fast"], propose_only=False, thresholds=th,
            gateway_checker=lambda: ["http://gw"], llm_call=fake_llm, judge_fn=fake_judge,
            sample_fetcher=lambda _lf, _lim: samples_542, control_fetcher=lambda _lf, _eids, _lim: ctrl_921,
            backfill_fn=lambda _b, m, leaves, **kw: backfills.append((m, leaves, kw.get("limit"))),
            publish_fn=lambda _b, m, **kw: publishes.append((m, kw.get("reason"))),
        )
        self.assertEqual(len(res_real["accepted"]), 2)
        dyn = l4_registry.load_dynamic_l4()
        self.assertIn("S9.M2.1.4", dyn)
        self.assertIn("S5.M4.2.1", dyn)
        self.assertEqual(len(backend.bind_calls), 1)
        self.assertEqual(len(backend.bind_calls[0]), 6)
        self.assertEqual(backfills, [("aime_fast", ["S5.M4.2"], 2000)])
        self.assertEqual(publishes, [("aime_fast", "l4-evolve")])
        # consumed unfit 已标完，不会重复触发
        self.assertEqual(l4_registry.load_unfit_candidates(consumed_ids=set(l4_registry.load_evolve_state()["consumed_unfit_pids"])), [])

    def test_taxonomy_lint_catches_bad_l4_nodes(self):
        from cluster_pkg.tax_store import TaxonomyStore

        tax = TaxonomyStore(os.path.join(ROOT, "taxonomy"))
        bad_l4 = dict(tax.l4_nodes)
        bad_l4["S5.M4.1.1"] = {
            "name": "修正实体错配",
            "definition": "抓成别家公司",
            "include": "他公司",
            "exclude": "过期 → S5.M4.1.99",
            "plain": "错实体",
        }
        bad_l4["S5.M4.1.2"] = {
            "name": "搜回过期页面",
            "definition": "网页日期早于目标期",
            "include": "过期网页",
            "exclude": "→ S5.M4.1.1",
            "plain": "过期",
        }
        errs, _ = tax.lint(l4_nodes=bad_l4)
        codes = {e["code"] for e in errs}
        self.assertIn("l4_imperative_name", codes)
        self.assertIn("l4_dangling_ref", codes)
        self.assertIn("l4_sibling_l3_overlap", codes)


if __name__ == "__main__":
    unittest.main()
