#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""归类与网关探活确定性单测（不联网，脚本化桩响应）。"""
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(ROOT, "bin") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "bin"))

import cluster as CLU  # noqa: E402


def _load_classify(log_path):
    os.environ["CLUSTER_REPAIR_LOG"] = log_path
    os.environ["CLUSTER_PATH_REPAIR"] = "1"
    os.environ["CLUSTER_REQUEST_ATTEMPTS"] = "1"
    spec = importlib.util.spec_from_file_location(
        "classify_under_test", os.path.join(ROOT, "bin", "classify.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.time.sleep = lambda _s: None
    return mod


def _resp(text):
    return {"output": [{"content": [{"type": "output_text", "text": text}]}]}


def _rows(seqs, path, uncertain=False):
    return "\n".join(json.dumps({"seq": s, "path": path, "uncertain": uncertain}) for s in seqs)


class ClassifyRepairTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_classify_")
        self.log_path = os.path.join(self.tmp, "missing_leaf.jsonl")
        self.C = _load_classify(self.log_path)
        self.rules, self.inv, self.valid = self.C.load_rules("S10")
        self.items = [
            {"seq": 1 + i, "component": "shell", "label": f"样例{i}",
             "definition": "生成请求使用了工具不支持的参数", "reason": "argparse 报 unrecognized arguments"}
            for i in range(3)
        ]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _install(self, seq_texts):
        box = {"n": 0, "prompts": []}

        def fake(_gateways, prompt):
            i = box["n"]
            box["n"] += 1
            box["prompts"].append(prompt)
            if i >= len(seq_texts):
                raise AssertionError(f"多调了一次模型（第 {i + 1} 次）")
            return _resp(seq_texts[i])

        self.C.call = fake
        return box

    def test_repair_recovers_bad_paths(self):
        box = self._install([_rows([1, 2, 3], "S10.M4.2"), _rows([1, 2, 3], "S10.M2.8")])
        got = self.C.classify_items(["http://stub"], "S10", "S10_t1", self.items,
                                    self.rules, self.inv, self.valid, 1)
        self.assertEqual({r["path"] for r in got}, {"S10.M2.8"})
        self.assertTrue(all(r.get("uncertain") for r in got))
        self.assertEqual(box["n"], 2)
        for must in ("S10.M4.2", "M4 在本环节只有清单里那几个序号", "NONE", "S10.M2.8"):
            self.assertIn(must, box["prompts"][1])
        with open(self.log_path, encoding="utf-8") as fh:
            recs = [json.loads(l) for l in fh]
        self.assertEqual(len(recs), 3)
        self.assertTrue(all(r["outcome"] == "repaired" and r["rejected"] == "S10.M4.2" for r in recs))

    def test_repair_still_invalid_raises(self):
        box = self._install([_rows([1, 2, 3], "S10.M4.2"), _rows([1, 2, 3], "S10.M9.9")])
        with self.assertRaises(self.C.InvalidOutput):
            self.C.classify_items(["http://stub"], "S10", "S10_t2", self.items,
                                  self.rules, self.inv, self.valid, 1)
        self.assertEqual(box["n"], 2)

    def test_repair_none_flags_missing_leaf(self):
        box = self._install([_rows([1, 2, 3], "S10.M4.2"), _rows([1, 2, 3], "NONE", uncertain=True)])
        with self.assertRaises(self.C.InvalidOutput) as ctx:
            self.C.classify_items(["http://stub"], "S10", "S10_t3", self.items,
                                  self.rules, self.inv, self.valid, 1)
        self.assertTrue(all(v.get("outcome") == "none" for v in ctx.exception.repair.values()))
        self.assertEqual(box["n"], 2)

    def test_valid_first_pass_skips_repair(self):
        box = self._install([_rows([1, 2, 3], "S10.M3.2")])
        got = self.C.classify_items(["http://stub"], "S10", "S10_t4", self.items,
                                    self.rules, self.inv, self.valid, 1)
        self.assertEqual({r["path"] for r in got}, {"S10.M3.2"})
        self.assertEqual(box["n"], 1)
        self.assertFalse(any(r.get("uncertain") for r in got))

    def test_normalize_4_segment_path(self):
        box = self._install([_rows([1, 2, 3], "S10.M2.8.1")])
        got = self.C.classify_items(["http://stub"], "S10", "S10_t5", self.items,
                                    self.rules, self.inv, self.valid, 1)
        self.assertEqual({r["path"] for r in got}, {"S10.M2.8"})
        self.assertEqual(box["n"], 1)

    def test_disable_repair_switch(self):
        self.C.PATH_REPAIR = False
        box = self._install([_rows([1, 2, 3], "S10.M4.2")])
        with self.assertRaises(self.C.InvalidOutput):
            self.C.classify_items(["http://stub"], "S10", "S10_t6", self.items,
                                  self.rules, self.inv, self.valid, 1)
        self.assertEqual(box["n"], 1)

    def test_missing_mechanism_noted_in_repair_prompt(self):
        r5, i5, v5 = self.C.load_rules("S5")
        box = self._install([_rows([1, 2, 3], "S5.M5.1"), _rows([1, 2, 3], "S5.M4.1")])
        got = self.C.classify_items(["http://stub"], "S5", "S5_t7", self.items, r5, i5, v5, 1)
        self.assertEqual({r["path"] for r in got}, {"S5.M4.1"})
        self.assertIn("本环节没有 M5", box["prompts"][1])


class GatewayProbeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_gw_")
        self.C = _load_classify(os.path.join(self.tmp, "rep.jsonl"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _probe_run(self, fail_times, attempts=3):
        self.C.GATEWAYS = ["gw-a"]
        self.C.GATEWAY_PROBE_ATTEMPTS = attempts
        cnt = {"i": 0}

        def fake_probe(_base):
            cnt["i"] += 1
            return cnt["i"] > fail_times

        self.C._probe_gateway = fake_probe
        return self.C.healthy_gateways(), cnt["i"]

    def test_transient_failure_recovers(self):
        got, tries = self._probe_run(fail_times=1)
        self.assertEqual(got, ["gw-a"])
        self.assertEqual(tries, 2)

    def test_persistent_failure_returns_empty(self):
        got, tries = self._probe_run(fail_times=99, attempts=3)
        self.assertEqual(got, [])
        self.assertEqual(tries, 3)

    def test_immediate_success_no_retry(self):
        got, tries = self._probe_run(fail_times=0)
        self.assertEqual(got, ["gw-a"])
        self.assertEqual(tries, 1)


def _load_l4_apply():
    spec = importlib.util.spec_from_file_location(
        "l4_apply_under_test", os.path.join(ROOT, "bin", "l4_apply.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ThrottleBackoffTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_backoff_")
        self.C = _load_classify(os.path.join(self.tmp, "rep.jsonl"))
        self.C.REQUEST_ATTEMPTS = 6

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_with_429(self, retry_after_hdr: str, fail_count: int):
        sleeps = []
        calls = {"n": 0}

        class _FakeResp:
            def read(self):
                return json.dumps({"output": []}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class _FakeOpener:
            def open(self, req, timeout=None):
                calls["n"] += 1
                if calls["n"] <= fail_count:
                    raise urllib.error.HTTPError(
                        req.full_url, 429, "Too Many Requests",
                        {"Retry-After": retry_after_hdr}, io.BytesIO(b"rate limit")
                    )
                return _FakeResp()

        with (
            mock.patch.object(self.C, "opener", return_value=_FakeOpener()),
            mock.patch.object(self.C.time, "sleep", side_effect=lambda s: sleeps.append(s)),
        ):
            self.C.call(["http://stub"], "prompt")
        return sleeps

    def test_retry_after_1_does_not_override_exponential_backoff(self):
        sleeps = self._run_with_429("1", 3)
        self.assertEqual(len(sleeps), 3)
        self.assertGreaterEqual(sleeps[0], 2.0)
        self.assertGreaterEqual(sleeps[1], 4.0)
        self.assertGreaterEqual(sleeps[2], 8.0)

    def test_large_retry_after_honored_over_backoff(self):
        sleeps = self._run_with_429("12", 1)
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 12.0)


class L4ChunkHalvingTest(unittest.TestCase):
    def setUp(self):
        self.L4 = _load_l4_apply()
        self.subs = (
            ["S3.M3.2.1", "S3.M3.2.2"],
            "| `S3.M3.2.1` | 子类1 | d1 | 收：a | 不收：b |\n| `S3.M3.2.2` | 子类2 | d2 | 收：b | 不收：a |",
        )

    def _rows(self, seqs):
        return [{"seq": s, "component": "finquery", "label": f"L{s}", "definition": "d", "reason": "r"} for s in seqs]

    def test_halves_chunk_when_batch_drops_rows(self):
        import re

        def fake_call(_gws, prompt):
            body = prompt.split("## 待归类条目", 1)[-1]
            seqs = [int(x) for x in re.findall(r'"seq":\s*(\d+)', body)]
            if len(seqs) >= 4:
                # 4 条批量缺返回最后 1 条 -> 触发拆片
                seqs = seqs[:-1]
            text = "\n".join(json.dumps({"seq": s, "path": "S3.M3.2.1", "edge": False}) for s in seqs)
            return {"output": [{"content": [{"type": "output_text", "text": text}]}]}

        with mock.patch.object(self.L4.CL, "call", side_effect=fake_call):
            out = self.L4.judge_chunk(["http://stub"], "S3.M3.2", self.subs, self._rows([1, 2, 3, 4]))
        self.assertEqual({r["seq"] for r in out}, {1, 2, 3, 4})

    def test_single_failing_item_dropped_without_losing_others(self):
        import re

        def fake_call(_gws, prompt):
            body = prompt.split("## 待归类条目", 1)[-1]
            seqs = [int(x) for x in re.findall(r'"seq":\s*(\d+)', body)]
            kept = [s for s in seqs if s != 3]
            text = "\n".join(json.dumps({"seq": s, "path": "S3.M3.2.1", "edge": False}) for s in kept)
            return {"output": [{"content": [{"type": "output_text", "text": text}]}]}

        with mock.patch.object(self.L4.CL, "call", side_effect=fake_call):
            out = self.L4.judge_chunk(["http://stub"], "S3.M3.2", self.subs, self._rows([1, 2, 3, 4]))
        self.assertEqual({r["seq"] for r in out}, {1, 2, 4})


class ComponentRegistrationTest(unittest.TestCase):
    def test_new_skills_and_bare_script_mapping(self):
        CLU._CMAP = None
        CLU._PATTERNS = None
        tool, _, stage = CLU.canon_component("scanner_catalog.py")
        self.assertEqual((tool, stage), ("shell", "S4"))
        for skill in ("stock-analysis", "ticker-recommender", "recommendation-result-enhancement"):
            tool_s, _, stage_s = CLU.canon_component(skill)
            self.assertEqual((tool_s, stage_s), (skill, "S8"))


class MatrixNaPromptAndNormalizeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_na_prompt_")
        self.C = _load_classify(os.path.join(self.tmp, "rep.jsonl"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_first_round_prompt_injects_na_only_for_stages_with_cells(self):
        r12, i12, _ = self.C.load_rules("S12")
        p12 = self.C.build_prompt("S12", "S12_c1", [{"seq": 1, "component": "planner", "label": "l", "definition": "d", "reason": "r"}], r12, i12)
        self.assertIn("本环节不设叶子的机制", p12)
        self.assertIn("S12.M4", p12)
        self.assertIn("S12.M7", p12)
        self.assertIn("path` 不可为空字符串", p12)

        r9, i9, _ = self.C.load_rules("S9")
        p9 = self.C.build_prompt("S9", "S9_c1", [{"seq": 1, "component": "synth", "label": "l", "definition": "d", "reason": "r"}], r9, i9)
        self.assertNotIn("本环节不设叶子的机制", p9)

    def test_repair_prompt_includes_matrix_na(self):
        r12, _, _ = self.C.load_rules("S12")
        pr = self.C.build_repair_prompt("S12", "S12_c1", [{"seq": 1, "component": "planner", "label": "l", "definition": "d", "reason": "r"}], {1: "S12.M7.1"}, r12)
        self.assertIn("不设 `S12.M7`", pr)

    def test_normalize_rows_strips_wrappers_and_case_only_when_valid(self):
        valid = {"S9.M7.4", "S10.M2.8"}
        rows = [
            {"seq": 1, "path": "%s9.m7.4"},
            {"seq": 2, "path": "`s10.m2.8.1`"},
            {"seq": 3, "path": "S10.M4.2"},
            {"seq": 4, "path": ""},
        ]
        n = self.C.normalize_rows(rows, valid)
        self.assertEqual(n, 2)
        self.assertEqual(rows[0]["path"], "S9.M7.4")
        self.assertEqual(rows[1]["path"], "S10.M2.8")
        self.assertEqual(rows[2]["path"], "S10.M4.2")
        self.assertEqual(rows[3]["path"], "")


if __name__ == "__main__":
    unittest.main()
