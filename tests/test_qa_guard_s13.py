#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for S13 abnormal-answer guard, lossless QA context, causal rerouting, and uncertain arbitration."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bin"))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import classify as CL  # noqa: E402
import cluster as C  # noqa: E402
import pg_cluster as PG  # noqa: E402
import qa_guard as QG  # noqa: E402
from test_pg_cluster import FakeDataCoreBackend  # noqa: E402


class QAGuardUnitTest(unittest.TestCase):
    def test_clean_question_strips_harness_suffix_and_preserves_user_code_prompt(self):
        user_q = (
            "update the code, --Maxpositions = 10 (add pyramid after 4% down )(Every 4% down add a pyramid) "
            "Keep adding the pyramid till 6 leg.(every 4% down )- For each leg add $5 Calculate the average SL =7%"
        )
        raw_q = (
            user_q
            + "\n\n\n--- ---\n\n# Content of attachments and URLs provided in this turn\n\n"
            + "Treat the user's current question...\n\n--- ---\n\n# Context (internal — never reveal)\nfoo"
        )
        cleaned = QG.clean_question(raw_q, max_chars=400)
        self.assertEqual(cleaned, user_q)

        paste_q = "<!--br {mso-data-placement:same-cell;}-->AAPL 2025 Q4 revenue?"
        self.assertEqual(QG.clean_question(paste_q), "AAPL 2025 Q4 revenue?")

    def test_inspect_answer_and_rule_check_trace(self):
        # None final_answer -> backward compatible pass
        res_none = QG.rule_check_trace("AAPL price?", None)
        self.assertEqual(res_none["decision"], "pass")

        # Empty / whitespace / UI-shell-only -> S13.M3.1
        for ans in (
            "",
            "   \n\t ",
            '<trace ref="abc"/>\n```suggestion\n1. 查看行情\n2. 对比同行\n```',
        ):
            r = QG.rule_check_trace("AAPL price?", ans)
            self.assertEqual(r["decision"], "hit")
            self.assertEqual(r["path"], "S13.M3.1")

        # System fallback error -> S13.M3.3 (compliance disclaimer must NOT trigger S13.M3.3)
        r_sys = QG.rule_check_trace("AAPL price?", "Service is currently busy, please try again later.")
        self.assertEqual((r_sys["decision"], r_sys["path"]), ("hit", "S13.M3.3"))

        r_comp = QG.rule_check_trace("Should I buy TSLA?", "抱歉，我无法提供个性化投资建议，以上信息不构成投资建议。")
        self.assertNotEqual(r_comp["path"], "S13.M3.3")

        # Unclosed code fence / length truncation / repetition loop / garbled -> S13.M3.2
        r_fence = QG.rule_check_trace(
            "Write python",
            "Here is the updated script:\n```python\ndef calc_sl():\n    max_pos = 10\n    return max_pos * 0.93",
        )
        self.assertEqual((r_fence["decision"], r_fence["path"]), ("hit", "S13.M3.2"))

        r_len = QG.rule_check_trace(
            "Explain NVDA earnings",
            "NVDA reported strong revenue growth in data center segment driven by Blackwell demand",
            finish_reason="length",
        )
        self.assertEqual((r_len["decision"], r_len["path"]), ("hit", "S13.M3.2"))

        r_rep = QG.rule_check_trace("Analyze", "Revenue grew. " + ("repeating block 12345 " * 8))
        self.assertEqual((r_rep["decision"], r_rep["path"]), ("hit", "S13.M3.2"))

        r_garb = QG.rule_check_trace("Analyze", "正常开头之后出现乱码 " + ("\ufffd" * 10))
        self.assertEqual((r_garb["decision"], r_garb["path"]), ("hit", "S13.M3.2"))

        # Only tool_call or <think> -> S13.M1.1, and answer_preview preserves tags verbatim
        tc_ans = '<tool_call>shell<arg_key>command</arg_key><arg_value>python run.py</arg_value></tool_call>'
        r_tc = QG.rule_check_trace("Update pyramid code", tc_ans)
        self.assertEqual((r_tc["decision"], r_tc["path"]), ("hit", "S13.M1.1"))
        self.assertIn("<tool_call>", r_tc["metrics"]["answer_preview"])

        th_ans = "<think>First I should check positions and calculate 4% drop levels.</think>"
        r_th = QG.rule_check_trace("Update pyramid code", th_ans)
        self.assertEqual((r_th["decision"], r_th["path"]), ("hit", "S13.M1.1"))
        self.assertIn("<think>", r_th["metrics"]["answer_preview"])

        # Diagnostic tags like <vis-html> in normal answers are preserved verbatim
        vis_ans = "NVDA 2025Q4 营收达到 393 亿美元，同比增长 78%。<vis-html ref=\"html-123\" />"
        r_ok = QG.rule_check_trace("NVDA 2025Q4 revenue?", vis_ans, finish_reason="stop")
        self.assertEqual(r_ok["decision"], "pass")
        self.assertIn("<vis-html", r_ok["metrics"]["answer_preview"])

        # Short valid factual answer -> pass (no false positive)
        r_short = QG.rule_check_trace("AAPL closing price yesterday?", "$189.42", finish_reason="stop")
        self.assertEqual(r_short["decision"], "pass")

        # Gray-zone triggers
        r_gray_clue = QG.rule_check_trace(
            "update the code, --Maxpositions = 10",
            "我将为您处理这个策略代码调整需求，请查看相关说明。",
            finish_reason="stop",
            attr_items=[{"label": "整份答复没有结论也没有数据", "definition": "整份答复没有结论也没有数据", "reason": "空话"}],
        )
        self.assertEqual(r_gray_clue["decision"], "gray")

        r_gray_proc = QG.rule_check_trace("Check AAPL dividend", "正在读取最新股息历史数据，马上就好。")
        self.assertEqual(r_gray_proc["decision"], "gray")

        r_gray_tail = QG.rule_check_trace(
            "Compare AAPL and MSFT",
            "AAPL and MSFT both expanded cloud margins significantly in fiscal year 2025, with",
        )
        self.assertEqual(r_gray_tail["decision"], "gray")

        # Production real patterns: empty JSON shell -> S13.M1.1; mid-word English truncation -> gray; promise-only -> gray
        r_json_empty = QG.rule_check_trace("List ETFs", "```json\n[]\n```")
        self.assertEqual((r_json_empty["decision"], r_json_empty["path"]), ("hit", "S13.M1.1"))

        r_en_midword = QG.rule_check_trace(
            "Valuation analysis",
            "from a bank that still rates it a buy is not a valuation-dislocation signal; it is the market conced",
        )
        self.assertEqual(r_en_midword["decision"], "gray")

        r_en_promise = QG.rule_check_trace(
            "Give me entry price",
            "I'll verify these against live quotes and volume, then give you a ranked entry table.",
        )
        self.assertEqual(r_en_promise["decision"], "gray")

        # Closed multi-line code block ending with ``` (even with inline ``` in string literals) must pass
        r_closed_code = QG.rule_check_trace(
            "التاني",
            (
                '```python\ndef build_ctx(sym):\n    prompt = "return ```json here"\n'
                '    return sym\n\n\n# ==================== تيليجرام ====================\n```'
            ),
        )
        self.assertEqual(r_closed_code["decision"], "pass")

        # Long substantive report (>= 1200 chars) with minor tail cutoff (no unclosed fence / no attr cue) -> pass
        long_report = (
            "## Full Financial Analysis\n\n"
            + "".join(
                f"Quarter Q{i} segment metrics delivered ${30 + i}.3B revenue (+{20 + i}% YoY) with {65 + (i % 10)}% gross margin. "
                for i in range(20)
            )
            + "Additional risk factors include supply chain constraints and"
        )
        r_long_tail = QG.rule_check_trace("Full NVDA brief", long_report)
        self.assertEqual(r_long_tail["decision"], "pass")

    def test_extract_final_answer_from_trace_doc(self):
        self.assertIsNone(QG.extract_final_answer_from_trace_doc(None))
        self.assertEqual(
            QG.extract_final_answer_from_trace_doc({
                "traces": [{"messages": [{"type": "user_question", "content": "hi"}, {"type": "final_answer", "content": "Hello!"}]}]
            }),
            "Hello!",
        )
        self.assertEqual(
            QG.extract_final_answer_from_trace_doc({
                "traces": [{"messages": [{"type": "user_question", "content": "hi"}]}]
            }),
            "",
        )

        # Trailing suggestion card overwrote final_answer, but prior non-planner llm_turn has real answer -> recover
        real_report = (
            "**Amazon (AMZN):** at the last close of $254.52 (-1.65%), market cap $2.75T, "
            "TTM revenue $797.455B, operating cash flow $130.7B."
        )
        sug_card = "```suggestion\nHow does AMZN 31x P/E compare with MSFT?\n```"
        recovered = QG.extract_final_answer_from_trace_doc({
            "traces": [{
                "messages": [
                    {"type": "llm_turn", "name": "llm-call-6", "output": [{"role": "assistant", "content": real_report}]},
                    {"type": "llm_turn", "name": "llm-call-7", "output": [{"role": "assistant", "content": sug_card}]},
                    {"type": "final_answer", "content": sug_card},
                ]
            }]
        })
        self.assertIn(real_report, recovered)
        self.assertIn(sug_card, recovered)
        self.assertEqual(QG.rule_check_trace("Amazon", recovered)["decision"], "pass")

        # Planner JSON or short status preamble before whitespace final_answer must NOT be promoted
        not_recovered = QG.extract_final_answer_from_trace_doc({
            "traces": [{
                "messages": [
                    {"type": "llm_turn", "name": "planner-finquery", "output": [{"role": "assistant", "content": '```json\n["Stock AAPL price and market cap comparison across peers for the last four quarters"]\n```'}]},
                    {"type": "llm_turn", "name": "llm-call-2", "output": [{"role": "assistant", "content": "I'll pull fresh quotes, recent price action, and fundamentals now across all requested tickers and timeframes."}]},
                    {"type": "final_answer", "content": "\n\n"},
                ]
            }]
        })
        self.assertEqual(not_recovered, "\n\n")
        self.assertEqual(
            (QG.rule_check_trace("AAPL?", not_recovered)["decision"], QG.rule_check_trace("AAPL?", not_recovered)["path"]),
            ("hit", "S13.M3.1"),
        )

    def test_extract_trace_signals_and_enhanced_l1_rules(self):
        # 1) last llm_turn output=None + short preamble -> output_none -> L1 S13.M1.1
        fa_none, ts_none = QG.extract_trace_signals({
            "traces": [{
                "messages": [
                    {"type": "llm_turn", "name": "llm-call-0", "output": [{"role": "assistant", "content": "Checking options.", "tool_calls": [{"function": {"name": "shell"}}]}]},
                    {"type": "llm_turn", "name": "llm-call-1", "output": None},
                    {"type": "final_answer", "content": "The dividend artifact is ready — reading it now."},
                ]
            }]
        })
        self.assertEqual(ts_none, "output_none")
        r_none = QG.rule_check_trace("Check dividend", fa_none, trace_status=ts_none)
        self.assertEqual((r_none["decision"], r_none["path"], r_none["reason"]), ("hit", "S13.M1.1", "trace_output_none"))

        # 2) last llm_turn ended on non-interactive tool_calls (e.g. shell) -> aborted_on_tool_call -> L1 S13.M1.1
        fa_tc, ts_tc = QG.extract_trace_signals({
            "traces": [{
                "messages": [
                    {"type": "llm_turn", "name": "llm-call-1", "output": [{"role": "assistant", "content": "我來查標普500指數成分股。", "tool_calls": [{"function": {"name": "shell"}}]}]},
                    {"type": "final_answer", "content": "我來查標普500指數成分股。"},
                ]
            }]
        })
        self.assertEqual(ts_tc, "aborted_on_tool_call")
        r_tc = QG.rule_check_trace("Top 10 SP500", fa_tc, trace_status=ts_tc)
        self.assertEqual((r_tc["decision"], r_tc["path"], r_tc["reason"]), ("hit", "S13.M1.1", "trace_aborted_on_tool_call"))

        # 3) last llm_turn ended on ask_user with <500 chars -> ended_on_ask_user -> L1 S13.M1.2
        fa_ask, ts_ask = QG.extract_trace_signals({
            "traces": [{
                "messages": [
                    {"type": "llm_turn", "name": "llm-call-1", "output": [{"role": "assistant", "content": "Which ticker and timeframe do you want me to analyze?", "tool_calls": [{"function": {"name": "ask_user"}}]}]},
                    {"type": "final_answer", "content": "Which ticker and timeframe do you want me to analyze?"},
                ]
            }]
        })
        self.assertEqual(ts_ask, "ended_on_ask_user")
        r_ask = QG.rule_check_trace("Analyze stock", fa_ask, trace_status=ts_ask)
        self.assertEqual((r_ask["decision"], r_ask["path"], r_ask["reason"]), ("hit", "S13.M1.2", "trace_ended_on_ask_user"))

        # 3b) last llm_turn ended on ask_user AFTER >=500 chars real answer -> pass (not S13)
        long_ans_ask = (
            "## Summary\n\n"
            + "".join(
                f"Segment {i}: NVDA revenue grew {20 + i}% YoY with ${10 + i}.2B bookings. "
                for i in range(10)
            )
            + "Which peer set would you like to compare next?"
        )
        r_ask_long = QG.rule_check_trace("Analyze NVDA", long_ans_ask, trace_status="ended_on_ask_user")
        self.assertEqual(r_ask_long["decision"], "pass")

        # 4) >600-char planner JSON leak -> L1 S13.M1.1 (planner_json_leaked)
        big_planner_json = (
            '```json\n[\n  {\n    "type": "finquery",\n    "content": [\n'
            + '      "Stock NVDA, AVGO, AMD, TSM, MU: Closing Price, P/E(TTM), Forward P/E, Revenue Growth YoY, Free Cash Flow",\n' * 6
            + '      "Compare valuations"\n    ]\n  }\n]\n```'
        )
        self.assertGreater(len(big_planner_json), 600)
        r_pjson = QG.rule_check_trace("Compare semis", big_planner_json)
        self.assertEqual((r_pjson["decision"], r_pjson["path"], r_pjson["reason"]), ("hit", "S13.M1.1", "planner_json_leaked"))

        # 5) Encountered an issue fallback -> L1 S13.M3.3
        r_issue = QG.rule_check_trace("AAPL?", "I'm sorry, but I encountered an issue in processing your request. Please try again later.")
        self.assertEqual((r_issue["decision"], r_issue["path"]), ("hit", "S13.M3.3"))

        # 6) >2000-char repetitive paraphrase filler narration -> L1 S13.M3.2
        filler_lines = [
            "I'll pull the latest price action and Q3 numbers before giving you a verdict.",
            "Let me check the technicals and current valuation levels first.",
            "Working on retrieving the latest institutional flow data now.",
        ] * 15
        filler_ans = "\n".join(filler_lines)
        self.assertGreater(len(filler_ans), 2000)
        r_filler = QG.rule_check_trace("Buy NVDA?", filler_ans)
        self.assertEqual((r_filler["decision"], r_filler["path"]), ("hit", "S13.M3.2"))

    def test_verify_gray_traces_llm_fail_open(self):
        gray = [
            {"trace_id": "t_bad", "question": "Q1", "answer_preview": "正在读取数据", "raw_len": 12, "effective_len": 12},
            {"trace_id": "t_ok", "question": "Q2", "answer_preview": "EPS is $2.1.", "raw_len": 12, "effective_len": 12},
            {"trace_id": "t_missing", "question": "Q3", "answer_preview": "something", "raw_len": 9, "effective_len": 9},
        ]

        def fake_call(_prompt):
            return "\n".join([
                json.dumps({"trace_id": "t_bad", "verdict": "S13.M1.1", "edge": False}),
                json.dumps({"trace_id": "t_ok", "verdict": "PASS", "edge": False}),
                "not-json-line",
            ])

        hits = QG.verify_gray_traces_llm(gray, fake_call, "verify prompt")
        self.assertEqual(hits, {"t_bad": ("S13.M1.1", False)})

    def test_pre_reroute_causal_stage(self):
        new_l1, old_l1 = QG.pre_reroute_causal_stage({
            "l1": "S4", "component": "shell",
            "label": "脚本执行失败", "definition": "生成的Python脚本报 SyntaxError 无法运行", "reason": "第12行语法错",
        })
        self.assertEqual((new_l1, old_l1), ("S10", "S4"))

        new_l1, old_l1 = QG.pre_reroute_causal_stage({
            "l1": "S3", "component": "finquery",
            "label": "取数失败", "definition": "请求缺少必填参数 ticker 导致参数类型违反契约", "reason": "schema校验拒绝",
        })
        self.assertEqual((new_l1, old_l1), ("S10", "S3"))

        new_l1, old_l1 = QG.pre_reroute_causal_stage({
            "l1": "S10", "component": "planner-finquery",
            "label": "未调用", "definition": "取数规划阶段规划输出为空数组", "reason": "判定无需取数",
        })
        self.assertEqual((new_l1, old_l1), ("S1", "S10"))

        # Non-chain stages remain untouched
        self.assertEqual(
            QG.pre_reroute_causal_stage({"l1": "S9", "component": "答案合成", "definition": "SyntaxError"})[0],
            "S9",
        )


class ClassifyEnhancementTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_cls_enh_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _setup_work(self, l1: str, items: list[dict]) -> dict:
        assign_dir = os.path.join(self.tmp, "assign")
        os.makedirs(assign_dir, exist_ok=True)
        cid = f"{l1}_c001"
        with open(os.path.join(assign_dir, f"{cid}.jsonl"), "w", encoding="utf-8") as fh:
            for it in items:
                fh.write(json.dumps(it, ensure_ascii=False) + "\n")
        return {"chunk": cid, "l1": l1, "n": len(items), "seqs": [x["seq"] for x in items]}

    def test_prompt_includes_question_and_answer_preview(self):
        r9, i9, _ = CL.load_rules("S9")
        p9 = CL.build_prompt(
            "S9", "S9_c1",
            [{
                "seq": 1, "component": "答案合成", "label": "l", "definition": "d", "reason": "r",
                "question": "What is AAPL PE?", "answer_preview": "<vis-html ref='1'/>", "answer_len": 21,
            }],
            r9, i9,
        )
        self.assertIn("What is AAPL PE?", p9)
        self.assertIn("answer_preview", p9)

    def test_reroute_escape_hatch_and_circuit_breaker(self):
        # 1) Normal controlled reroute S3 -> S10 (1/10 = 10% <= 15%)
        items = [
            {"seq": i, "component": "finquery", "label": f"L{i}", "definition": "d", "reason": "r"}
            for i in range(1, 11)
        ]
        meta = self._setup_work("S3", items)
        prompts_seen = []

        def fake_call(_gws, prompt):
            prompts_seen.append(prompt)
            if "环节 S3：" in prompt:
                rows = []
                for i in range(1, 11):
                    obj = {"seq": i, "path": "S3.M3.2", "uncertain": False}
                    if i == 1:
                        obj["reroute_stage"] = "S10"
                    elif i == 2:
                        obj["reroute_stage"] = "S9"  # outside {S1,S10,S3,S4} -> must be ignored
                    rows.append(json.dumps(obj))
                text = "\n".join(rows)
            else:
                self.assertIn("环节 S10：", prompt)
                text = json.dumps({"seq": 1, "path": "S10.M2.8", "uncertain": False})
            return {"output": [{"content": [{"type": "output_text", "text": text}]}]}

        args = type("Args", (), {"force": True, "consensus": 1, "retries": 1})()
        with (
            mock.patch.object(CL, "call", side_effect=fake_call),
            mock.patch.object(CL, "UNCERTAIN_ARBITRATE", False),
            mock.patch.object(CL, "CAUSAL_REROUTE", True),
        ):
            n = CL.run_chunk(["http://stub"], self.tmp, meta, args)
        self.assertEqual(n, 10)
        out = [json.loads(l) for l in open(os.path.join(self.tmp, "assign", "S3_c001.out.jsonl"), encoding="utf-8")]
        by_seq = {r["seq"]: r for r in out}
        self.assertEqual(by_seq[1]["path"], "S10.M2.8")
        self.assertEqual(by_seq[1]["rerouted_from"], "S3")
        self.assertEqual(by_seq[2]["path"], "S3.M3.2")
        self.assertNotIn("rerouted_from", by_seq[2])

        # 2) Circuit breaker: >15% reroute in chunk of >=10 items -> ignored
        def fake_call_breaker(_gws, prompt):
            text = "\n".join(
                json.dumps({"seq": i, "path": "S3.M3.2", "uncertain": False, "reroute_stage": "S10"})
                for i in range(1, 11)
            )
            return {"output": [{"content": [{"type": "output_text", "text": text}]}]}

        with (
            mock.patch.object(CL, "call", side_effect=fake_call_breaker),
            mock.patch.object(CL, "UNCERTAIN_ARBITRATE", False),
            mock.patch.object(CL, "CAUSAL_REROUTE", True),
        ):
            CL.run_chunk(["http://stub"], self.tmp, meta, args)
        out2 = [json.loads(l) for l in open(os.path.join(self.tmp, "assign", "S3_c001.out.jsonl"), encoding="utf-8")]
        self.assertTrue(all(r["path"] == "S3.M3.2" for r in out2))

    def test_uncertain_secondary_arbitration_uses_low_effort(self):
        items = [
            {"seq": 1, "component": "答案合成", "label": "L1", "definition": "d1", "reason": "r1"},
            {"seq": 2, "component": "答案合成", "label": "L2", "definition": "d2", "reason": "r2"},
        ]
        meta = self._setup_work("S9", items)
        efforts_used = []

        def fake_call(_gws, prompt):
            efforts_used.append(getattr(CL._tls, "effort", None) or CL.REASONING)
            if "资深复核归类员" in prompt:
                body_part = prompt.split("## 待仲裁条目", 1)[-1]
                self.assertIn('"seq": 2', body_part)
                self.assertNotIn('"seq": 1', body_part)
                text = json.dumps({"seq": 2, "path": "S9.M6.4", "uncertain": False})
            else:
                text = "\n".join([
                    json.dumps({"seq": 1, "path": "S9.M2.1", "uncertain": False}),
                    json.dumps({"seq": 2, "path": "S9.M5.3", "uncertain": True}),
                ])
            return {"output": [{"content": [{"type": "output_text", "text": text}]}]}

        args = type("Args", (), {"force": True, "consensus": 1, "retries": 1})()
        with (
            mock.patch.object(CL, "call", side_effect=fake_call),
            mock.patch.object(CL, "REASONING", "none"),
            mock.patch.object(CL, "UNCERTAIN_ARBITRATE", True),
            mock.patch.object(CL, "ARBITRATE_EFFORT", "low"),
        ):
            CL.run_chunk(["http://stub"], self.tmp, meta, args)
        self.assertEqual(efforts_used, ["none", "low"])
        out = [json.loads(l) for l in open(os.path.join(self.tmp, "assign", "S9_c001.out.jsonl"), encoding="utf-8")]
        by_seq = {r["seq"]: r for r in out}
        self.assertEqual(by_seq[1]["path"], "S9.M2.1")
        self.assertEqual((by_seq[2]["path"], by_seq[2]["edge"]), ("S9.M6.4", False))


class PGClusterS13Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_pg_s13_")
        self.data_root = os.path.join(self.tmp, "data")
        os.makedirs(self.data_root, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_incremental_intercepts_whole_trace_into_s13(self):
        pending = [
            # Trace t_empty: 3 problems across S1, S3, S9 -> all must go to S13.M3.1
            {
                "problem_id": 101, "model": "aime_fast", "trace_id": "t_empty", "session_id": "s1",
                "component": "planner-finquery", "label": "取数为空", "question_text": "Q1",
                "final_answer": "", "finish_reason": "error",
                "problem_detail": {"component": "planner-finquery", "label": "取数为空", "definition": "空", "reason": "空"},
            },
            {
                "problem_id": 102, "model": "aime_fast", "trace_id": "t_empty", "session_id": "s1",
                "component": "finquery", "label": "SQL失败", "question_text": "Q1",
                "final_answer": "", "finish_reason": "error",
                "problem_detail": {"component": "finquery", "label": "SQL失败", "definition": "失败", "reason": "超时"},
            },
            {
                "problem_id": 103, "model": "aime_fast", "trace_id": "t_empty", "session_id": "s1",
                "component": "答案合成", "label": "无回答", "question_text": "Q1",
                "final_answer": "", "finish_reason": "error",
                "problem_detail": {"component": "答案合成", "label": "无回答", "definition": "空回答", "reason": "空"},
            },
            # Trace t_normal: valid answer -> classified normally
            {
                "problem_id": 104, "model": "aime_fast", "trace_id": "t_normal", "session_id": "s2",
                "component": "finquery", "label": "SQL报错", "question_text": "NVDA PE?",
                "final_answer": "NVDA trailing PE is 48.2x as of Q4.", "finish_reason": "stop",
                "problem_detail": {"component": "finquery", "label": "SQL报错", "definition": "SQL语法错误", "reason": "bad sql"},
            },
        ]
        backend = FakeDataCoreBackend(
            data_root=self.data_root,
            pending_rows=pending,
            trees=[{"tree_id": 1, "model": "aime_fast", "nodes": [{"code": "S3.M3.2"}]}],
            models=["aime_fast"],
        )
        seen_normal_pids = []

        def fake_classify(work_dir, _conc, _rep_log):
            items = [json.loads(l) for l in open(os.path.join(work_dir, "items.jsonl"), encoding="utf-8")]
            seen_normal_pids.extend(it["problem_id"] for it in items)
            os.makedirs(os.path.join(work_dir, "assign"), exist_ok=True)
            with open(os.path.join(work_dir, "assign", "S3_c001.out.jsonl"), "w", encoding="utf-8") as fh:
                for it in items:
                    fh.write(json.dumps({"seq": it["seq"], "path": "S3.M3.2", "edge": False}) + "\n")
            return 0

        res = PG.run_incremental_model(
            backend,
            "aime_fast",
            l4_leaves=[],
            auto_publish_new_leaf=False,
            classify_runner=fake_classify,
            gateway_checker=lambda: ["http://stub"],
        )
        self.assertEqual(res["rc"], 0)
        self.assertEqual(res["s13_traces"], 1)
        self.assertEqual(res["s13_items"], 3)
        self.assertEqual(seen_normal_pids, [104])
        bound_map = {b["problem_id"]: b["cluster_code"] for call in backend.bind_calls for b in call["bindings"]}
        self.assertEqual(bound_map, {101: "S13.M3.1", 102: "S13.M3.1", 103: "S13.M3.1", 104: "S3.M3.2"})

    def test_backfill_s13_dry_run_and_apply_idempotent(self):
        answers_path = os.path.join(self.tmp, "answers.jsonl")
        with open(answers_path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "trace_id": "t1", "model": "aime_fast",
                "question": "update the code, --Maxpositions = 10",
                "final_answer": "", "finish_reason": "error",
                "problems": [
                    {"problem_id": 1, "cluster_code": "S9.M1.1", "component": "答案合成", "label": "无回答"},
                    {"problem_id": 2, "cluster_code": "S1.M1.1", "component": "planner-finquery", "label": "空"},
                ],
            }) + "\n")
            fh.write(json.dumps({
                "trace_id": "t2", "model": "aime_fast",
                "question": "Already S13",
                "final_answer": "",
                "problems": [{"problem_id": 3, "cluster_code": "S13.M3.1", "component": "答案合成", "label": "空"}],
            }) + "\n")
            fh.write(json.dumps({
                "trace_id": "t3", "model": "aime_fast",
                "question": "AAPL PE?",
                "final_answer": "AAPL trailing PE is 31.2x.", "finish_reason": "stop",
                "problems": [{"problem_id": 4, "cluster_code": "S9.M5.1", "component": "答案合成", "label": "旧值"}],
            }) + "\n")

        backend = FakeDataCoreBackend(
            data_root=self.data_root,
            trees=[{"tree_id": 1, "model": "aime_fast", "nodes": []}],
            models=["aime_fast"],
        )
        rep_path = os.path.join(self.tmp, "backfill_report.json")
        dry = PG.run_backfill_s13_model(
            backend, "aime_fast", answers_jsonl=answers_path, apply=False, report_out=rep_path
        )
        self.assertEqual(dry["mode"], "dry_run")
        self.assertEqual(dry["scanned_traces"], 3)
        self.assertEqual(dry["skipped_already_s13"], 1)
        self.assertEqual(dry["total_hit_traces"], 1)
        self.assertEqual(dry["total_hit_problems"], 2)
        self.assertEqual(dry["bound_updated"], 0)
        self.assertEqual(len(backend.bind_calls), 0)
        self.assertTrue(os.path.isfile(dry["report_md"]))

        applied = PG.run_backfill_s13_model(
            backend, "aime_fast", answers_jsonl=answers_path, apply=True, report_out=rep_path
        )
        self.assertEqual(applied["mode"], "apply")
        self.assertEqual(applied["bound_updated"], 2)
        self.assertEqual(
            {b["problem_id"]: b["cluster_code"] for b in backend.bind_calls[0]["bindings"]},
            {1: "S13.M3.1", 2: "S13.M3.1"},
        )
        self.assertTrue(os.path.isfile(applied["backup_jsonl"]))

    def test_rollback_s13_restores_l3_and_l4_bindings(self):
        backup_path = os.path.join(self.tmp, "backup_s13.jsonl")
        with open(backup_path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"problem_id": 10, "prev_cluster_code": "S9.M1.1"}) + "\n")
            fh.write(json.dumps({"problem_id": 11, "prev_cluster_code": "S9.M7.4.3"}) + "\n")
            fh.write(json.dumps({"problem_id": 11, "prev_cluster_code": "S1.M1.1"}) + "\n")  # duplicate pid skipped
            fh.write(json.dumps({"problem_id": 12, "prev_cluster_code": ""}) + "\n")
        backend = FakeDataCoreBackend(
            data_root=self.data_root,
            trees=[{"tree_id": 7, "model": "aime_fast", "nodes": []}],
            models=["aime_fast"],
        )
        res = PG.run_rollback_s13_model(backend, "aime_fast", backup_path, publish=False)
        self.assertEqual(res["total_rows"], 4)
        self.assertEqual(res["restored_bindings"], 2)
        self.assertEqual(res["skipped_empty"], 1)
        self.assertEqual(res["bound_updated"], 2)
        restored = {b["problem_id"]: b["cluster_code"] for b in backend.bind_calls[0]["bindings"]}
        self.assertEqual(restored, {10: "S9.M1.1", 11: "S9.M7.4.3"})

    def test_hydrate_final_answers_ro_fallback(self):
        class _ROStub:
            def lookup_input_blobs_ro(self, input_ids):
                return {501: ("eval_input/f.jsonl.zst", 10, 20)}

            def pread_attr(self, rel, off, ln):
                return {"traces": [{"messages": [{"type": "final_answer", "content": "Hydrated answer."}]}]}

        got = PG.hydrate_final_answers_ro(
            [{"problem_id": 1, "input_id": 501}, {"problem_id": 2, "input_id": 502, "final_answer": ""}],
            _ROStub(),
        )
        self.assertEqual(got, {501: "Hydrated answer."})

    def test_cluster_brief_isolates_s13_from_top_business_ranking(self):
        with C.jload(os.path.join(ROOT, "taxonomy", "inventory.json")) and mock.patch.object(C, "taxonomy", wraps=C.taxonomy):
            tree_doc = {
                "meta": {
                    "title": "test", "total_items": 120, "total_sessions": 100,
                    "data_cutoff": "2026-12-16", "edge_flagged": 2, "edge_rate": 0.02,
                    "low_sample_threshold": 10,
                },
                "tree": {
                    "children": [
                        {
                            "id": "S13", "name": "答案未正常生成", "count": 80, "sessions": 70, "share": 0.667,
                            "children": [{
                                "mechanism": "M3", "name": "执行失败", "count": 80, "sessions": 70,
                                "children": [{
                                    "id": "S13.M3.1", "name": "答复空白中断", "count": 80, "sessions": 70,
                                    "share": 0.667, "plain": "空白中断", "samples": [{"label": "空"}],
                                }],
                            }],
                        },
                        {
                            "id": "S3", "name": "结构化取数", "count": 40, "sessions": 30, "share": 0.333,
                            "children": [{
                                "mechanism": "M3", "name": "执行失败", "count": 40, "sessions": 30,
                                "children": [{
                                    "id": "S3.M3.2", "name": "SQL 执行报错", "count": 40, "sessions": 30,
                                    "share": 0.333, "plain": "SQL报错", "samples": [{"label": "报错"}],
                                }],
                            }],
                        },
                    ]
                },
                "mechanism_rollup": [
                    {"mechanism": "M3", "name": "执行失败", "count": 120, "sessions": 100, "share": 1.0},
                ],
            }
            C.write_brief(tree_doc, self.tmp)
            brief = open(os.path.join(self.tmp, "cluster_brief.md"), encoding="utf-8").read()
            top_section = brief.split("## 异常生成隔离", 1)[0]
            self.assertIn("SQL 执行报错", top_section)
            self.assertNotIn("答复空白中断", top_section)
            self.assertIn("## 异常生成隔离（答案未正常生成）", brief)
            self.assertIn("答复空白中断", brief)


class ClusterPkgS13Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_pkg_s13_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_cluster_pkg_end_to_end_s13_and_brief_isolation(self):
        from cluster_pkg import run_cluster
        from cluster_pkg.llm_client import ResponsesClient

        def fake_complete_text(client_self, prompt):
            if "待判定条目" in prompt:
                body = prompt.split("## 待判定条目", 1)[-1]
                rows = []
                for ln in body.splitlines():
                    if ln.strip().startswith('{"seq":'):
                        d = json.loads(ln)
                        rows.append(json.dumps({"seq": d["seq"], "path": "S3.M3.2", "uncertain": False}))
                return "\n".join(rows)
            return ""

        out_dir = os.path.join(self.tmp, "tree_out")
        with (
            mock.patch.object(ResponsesClient, "check_ready", return_value=["http://stub/v1/responses"]),
            mock.patch.object(ResponsesClient, "complete_text", fake_complete_text),
        ):
            res = run_cluster({
                "api": {"base_url": "http://stub/v1", "api_key": "sk-test", "model": "mock"},
                "l4": {"enabled": False},
                "tree_dir": out_dir,
                "records": [
                    {
                        "trace_id": "t_s13", "session_id": "s_s13", "component": "finquery",
                        "question": "AAPL PE?", "final_answer": "", "finish_reason": "error",
                        "label": "空答复", "definition": "网络中断", "reason": "空",
                    },
                    {
                        "trace_id": "t_ask", "session_id": "s_ask", "component": "finquery",
                        "question": "Analyze stock?", "final_answer": "Which ticker do you mean?", "trace_status": "ended_on_ask_user",
                        "label": "反问澄清", "definition": "未给结论", "reason": "反问",
                    },
                    {
                        "trace_id": "t_abort", "session_id": "s_abort", "component": "shell",
                        "question": "Compare ETFs?", "final_answer": "Let me pull the chart.", "trace_status": "aborted_on_tool_call",
                        "label": "无结论", "definition": "停在工具轮", "reason": "中断",
                    },
                    {
                        "trace_id": "t_ok", "session_id": "s_ok", "component": "finquery",
                        "question": "NVDA PE?", "final_answer": "NVDA trailing PE is 48.2x.", "finish_reason": "stop",
                        "label": "SQL报错", "definition": "SQL语法错误", "reason": "err",
                    },
                ],
            })
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["verify"]["errors"], 0)
        idx = [json.loads(l) for l in open(os.path.join(out_dir, "item_index.jsonl"), encoding="utf-8")]
        by_tid = {r["trace_id"]: r["path"] for r in idx}
        self.assertEqual(by_tid, {"t_s13": "S13.M3.1", "t_ask": "S13.M1.2", "t_abort": "S13.M1.1", "t_ok": "S3.M3.2"})
        brief = open(os.path.join(out_dir, "cluster_brief.md"), encoding="utf-8").read()
        self.assertIn("## 异常生成隔离（答案未正常生成）", brief)
        self.assertIn("反问澄清未交付", brief)
        self.assertIn("空壳无实质答复", brief)
        self.assertNotIn("答复空白中断", brief.split("## 异常生成隔离", 1)[0])


if __name__ == "__main__":
    unittest.main()
