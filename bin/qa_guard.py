# -*- coding: utf-8 -*-
"""Shared QA preprocessing, trace-level S13 abnormal-answer guard, and causal-chain pre-rerouting.

Zero third-party dependencies. Used by both bin/ (pg_cluster / cluster / classify)
and cluster_pkg/ (kept byte-identical via bin/pack_cluster_pkg.py).
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable

S13_LEAVES = ("S13.M1.1", "S13.M1.2", "S13.M3.1", "S13.M3.2", "S13.M3.3")
S13_LEAF_SET = frozenset(S13_LEAVES)
CAUSAL_CHAIN_STAGES = frozenset({"S1", "S10", "S3", "S4"})

# Verified AIME question-harness boilerplate suffixes & Office HTML paste comments.
_Q_ATTACH_RE = re.compile(
    r"\n*---\s*---\s*\n+#\s*Content of attachments and URLs provided in this turn[\s\S]*$",
    re.IGNORECASE,
)
_Q_CONTEXT_RE = re.compile(
    r"\n*---\s*---\s*\n+#\s*Context\s*\(internal[\s\S]*$",
    re.IGNORECASE,
)
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_WS_MULTI_RE = re.compile(r"[ \t\r\f\v]+")
_NL_MULTI_RE = re.compile(r"\n{3,}")

# Read-only UI boilerplate stripped ONLY when measuring effective_len (never mutates raw answer).
_TRACE_TAG_RE = re.compile(r"<trace\s+(?:ref|anchor)=[^>]*/?>", re.IGNORECASE)
_OAI_CITE_RE = re.compile(r"\ue200[^\ue201]*\ue201")
_UI_CARD_RE = re.compile(r"```(?:suggestion|auth)\b[\s\S]*?(?:```|$)", re.IGNORECASE)
_THINK_BLOCK_RE = re.compile(r"<think\b[^>]*>[\s\S]*?(?:</think>|$)", re.IGNORECASE)
_TOOL_CALL_RE = re.compile(r"<tool_call\b[^>]*>[\s\S]*?(?:</tool_call>|$)", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^[ \t]*```", re.MULTILINE)

_SYSTEM_FALLBACK_RE = re.compile(
    r"(?:"
    r"something went wrong|"
    r"service\s+(?:is\s+)?(?:currently\s+)?(?:busy|unavailable)|"
    r"internal\s+server\s+error|"
    r"bad\s+gateway|"
    r"gateway\s+time[\s-]?out|"
    r"request\s+timed\s+out|"
    r"too\s+many\s+requests|"
    r"rate\s+limit\s+exceeded|"
    r"network\s+(?:error|timeout|connection\s+lost)|"
    r"traceback\s*\(most recent call last\)|"
    r"encountered\s+an\s+issue\s+in\s+processing\s+your\s+request|"
    r"系统繁忙|服务(?:暂时)?不可用|服务异常|网络异常[^。\n]{0,20}(?:重试|稍后)|请求超时[^。\n]{0,20}(?:重试|稍后)"
    r")",
    re.IGNORECASE,
)

_COMPLIANCE_DISCLAIMER_RE = re.compile(
    r"(?:不构成投资建议|仅供参考|无法提供(?:具体|个性化)?(?:投资|买卖|操作)建议|"
    r"not financial advice|for informational purposes only|cannot provide personalized investment advice)",
    re.IGNORECASE,
)

_ATTR_ABNORMAL_CUE_RE = re.compile(
    r"(?:"
    r"整份答复[^。\n]{0,20}(?:没有|无)(?:结论|数据)|"
    r"(?:没有|无)结论[^。\n]{0,12}(?:没有|无)数据|"
    r"回复了一半|中途截断|戛然而止|未正常生成|空答复|空回复|"
    r"过程性状态句|只输出[^。\n]{0,15}(?:推理脚手架|工具调用)|答案区块为空|"
    r"网络[^。\n]{0,12}中断|"
    r"终稿中途截断|答复截断|只输出进度说明|预告代替答案|以内部检索计划代替|"
    r"终稿只承诺未交付|终稿未输出任何实质答复|未输出任何实质答复|未交付任何数据|"
    r"终稿为空|重复占位|复述计划句|只输出内部过程叙述"
    r")"
)

_PROCESS_STATUS_RE = re.compile(
    r"(?:正在读取|正在查询|正在获取|正在加载|马上就好|请稍候|稍等片刻|先拉取|先核对|"
    r"let me (?:check|pull|analyze|locate)|one moment|working on it|fetching the data|retrieving|"
    r"reading it now|now i(?:'ll| will) run|i(?:'ll| will)\s+(?:verify|check|pull|lay out)|"
    r"before naming any entry|akan saya cek|saya akan memeriksa)",
    re.IGNORECASE,
)

_INTERACTIVE_USER_TOOLS = frozenset({"ask_user", "ask_human", "ask_question", "clarify", "request_user_input"})
_EMPTY_JSON_SHELL_RE = re.compile(
    r"^(?:```(?:json)?\s*)?(?:\[\]|\{\}|null|\"\"|'')\s*(?:```)?$",
    re.IGNORECASE,
)
_JSON_ONLY_BLOCK_RE = re.compile(
    r"^```(?:json)?\s*[\[\{][\s\S]*[\]\}]\s*```$",
    re.IGNORECASE,
)
_BARE_JSON_SHELL_RE = re.compile(
    r"^(?:```(?:json)?\s*)?[\[\{][\s\S]*[\]\}]\s*(?:```)?$",
    re.IGNORECASE,
)
_PLANNER_JSON_CONTENT_RE = re.compile(
    r'"type"\s*:\s*"(?:finquery|search|switch_to_high_mode|web_search|tool_call)"',
    re.IGNORECASE,
)

_TERMINAL_PUNCT = set("。！？.!?\n\"'”’）)]}》>~～`")
_MID_CLAUSE_TAIL_RE = re.compile(
    r"(?:[,，、：:\(\[—\-]|"
    r"\b(?:and|or|the|with|for|to|of|in|on|is|are|was|were|that|which)|"
    r"(?:的|与|和|及|并|或|为|在|将|把|对|从))$"
)

# High-precision causal-chain pre-reroute patterns strictly within {S1, S10, S3, S4}.
_SYNTAX_PRE_EXEC_RE = re.compile(
    r"(?:SyntaxError|IndentationError|TabError|生成[^。\n]{0,15}脚本[^。\n]{0,12}语法错|代码存在语法错误)",
    re.IGNORECASE,
)
_SCHEMA_PRE_EXEC_RE = re.compile(
    r"(?:缺少必填参数|必填参数[^。\n]{0,10}缺失|参数类型[^。\n]{0,12}违反契约|"
    r"schema\s*校验[^。\n]{0,10}拒绝|arguments\s*为空|未传入必填字段)",
    re.IGNORECASE,
)
_PLAN_PRE_REQ_RE = re.compile(
    r"(?:规划输出为空数组|判定无需(?:取数|检索)|追问未重新取数|规划阶段未拆解)"
)


def strip_surrogates(text: Any) -> str:
    """Remove NUL bytes and unpaired UTF-16 surrogates without altering valid characters."""
    if text is None:
        return ""
    s = text if isinstance(text, str) else str(text)
    if "\x00" in s:
        s = s.replace("\x00", "")
    if any("\ud800" <= c <= "\udfff" for c in s):
        s = s.encode("utf-8", "ignore").decode("utf-8")
    return s


def clean_question(question: Any, max_chars: int = 250) -> str:
    """Clean harness-injected attachment/context suffixes and HTML comments from Q."""
    s = strip_surrogates(question).strip()
    if not s:
        return ""
    s = _Q_ATTACH_RE.sub("", s)
    s = _Q_CONTEXT_RE.sub("", s)
    s = _HTML_COMMENT_RE.sub(" ", s)
    s = _WS_MULTI_RE.sub(" ", s)
    s = _NL_MULTI_RE.sub("\n\n", s).strip()
    if max_chars > 0 and len(s) > max_chars:
        return s[:max_chars].rstrip() + "…"
    return s


def make_answer_preview(raw_answer: Any, head: int = 400, tail: int = 400) -> str:
    """Create a lossless head+tail preview of final_answer preserving diagnostic tags."""
    s = strip_surrogates(raw_answer).strip()
    if not s:
        return ""
    if len(s) <= head + tail + 60:
        return s
    omitted = len(s) - head - tail
    return f"{s[:head]}\n...[省略 {omitted} 字]...\n{s[-tail:]}"


def _has_repetition_loop(text: str) -> bool:
    """Detect pathological tail repetition loops (>=6 consecutive repeats of >=12-char unit)."""
    if len(text) < 96:
        return False
    sample = text[-1200:]
    return bool(re.search(r"(.{12,80}?)\1{5,}", sample, re.DOTALL))


def _has_repetitive_filler_loop(text: str) -> bool:
    """Detect long paraphrase/filler narration loops via very low unique-line ratio."""
    if len(text) < 2000:
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return len(lines) >= 10 and (len(set(lines)) / len(lines)) < 0.35


def _has_garbled_tail(text: str) -> bool:
    if not text:
        return False
    tail = text[-400:]
    if tail.count("\ufffd") >= 5:
        return True
    bad = sum(1 for ch in tail if ch == "\ufffd" or (ord(ch) < 32 and ch not in "\n\r\t"))
    return len(tail) >= 20 and (bad / len(tail)) > 0.15


def _content_to_str(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for blk in content:
            if isinstance(blk, str):
                parts.append(blk)
            elif isinstance(blk, dict) and isinstance(blk.get("text"), str):
                parts.append(blk["text"])
        return "\n".join(parts)
    return str(content)


def _effective_text(raw: Any) -> str:
    """Measure non-UI text after stripping trace/cite/suggestion/auth UI wrappers."""
    s = strip_surrogates(raw).strip()
    if not s:
        return ""
    s = _TRACE_TAG_RE.sub("", s)
    s = _OAI_CITE_RE.sub("", s)
    s = _UI_CARD_RE.sub("", s).strip()
    return s


def extract_final_answer_from_trace_doc(doc: Any) -> str | None:
    """Extract the final assistant answer string from an eval_input trace document.

    When the trailing ``final_answer`` block only holds a UI follow-up card
    (e.g. `````suggestion```) or whitespace while the preceding non-planner
    ``llm_turn`` already delivered a substantive answer, recover that answer
    so UI suggestion wrappers do not cause S13.M3.1 false positives.
    """
    if not isinstance(doc, dict):
        return None
    traces = doc.get("traces")
    if isinstance(traces, list) and traces and isinstance(traces[-1], dict):
        msgs = traces[-1].get("messages")
    else:
        msgs = doc.get("messages")
    if not isinstance(msgs, list):
        return None

    fa_msgs = [m for m in msgs if isinstance(m, dict) and m.get("type") == "final_answer"]
    for fm in reversed(fa_msgs):
        txt = _content_to_str(fm.get("content"))
        if _effective_text(txt):
            return txt

    fa_text = _content_to_str(fa_msgs[-1].get("content")) if fa_msgs else ""
    if _effective_text(fa_text) == "":
        has_ui_card = bool(_UI_CARD_RE.search(strip_surrogates(fa_text)))
        min_len = 80 if has_ui_card else 200
        for m in reversed(msgs):
            if not isinstance(m, dict) or m.get("type") != "llm_turn":
                continue
            if str(m.get("name") or "").lower().startswith("planner"):
                continue
            out = m.get("output")
            cand_items: list[dict[str, Any]] = []
            if isinstance(out, list):
                cand_items = [x for x in reversed(out) if isinstance(x, dict) and x.get("role") == "assistant"]
            elif isinstance(out, dict) and out.get("role") == "assistant":
                cand_items = [out]
            for item in cand_items:
                c = _content_to_str(item.get("content"))
                eff = _effective_text(c)
                if not eff:
                    continue
                if _EMPTY_JSON_SHELL_RE.fullmatch(eff) or _JSON_ONLY_BLOCK_RE.fullmatch(eff):
                    continue
                if len(eff) <= 180 and _PROCESS_STATUS_RE.search(eff):
                    continue
                if len(eff) >= min_len:
                    tail_card = fa_text.strip()
                    return (c.strip() + "\n\n" + tail_card) if tail_card else c.strip()
    return fa_text


def extract_trace_signals(doc: Any) -> tuple[str | None, str]:
    """Extract (final_answer, trace_status) from an eval_input trace document.

    `trace_status` detects structural execution stops in the final `llm_turn`:
      - `"output_none"`: final llm_turn produced empty/None output without synthesis.
      - `"ended_on_ask_user"`: final llm_turn called `ask_user`-style clarification tools.
      - `"aborted_on_tool_call"`: final llm_turn ended on non-interactive tool_calls
        (e.g. shell/web_search/view_skill).
    """
    fa = extract_final_answer_from_trace_doc(doc)
    if not isinstance(doc, dict):
        return fa, ""
    traces = doc.get("traces")
    if isinstance(traces, list) and traces and isinstance(traces[-1], dict):
        msgs = traces[-1].get("messages")
    else:
        msgs = doc.get("messages")
    if not isinstance(msgs, list):
        return fa, ""

    llm_turns = [m for m in msgs if isinstance(m, dict) and m.get("type") == "llm_turn"]
    if not llm_turns:
        return fa, ""

    last_out = llm_turns[-1].get("output")
    if last_out is None or last_out == []:
        return fa, "output_none"

    if isinstance(last_out, list):
        tool_names: list[str] = []
        for item in last_out:
            if isinstance(item, dict) and isinstance(item.get("tool_calls"), list):
                for tc in item["tool_calls"]:
                    if isinstance(tc, dict):
                        fn = tc.get("function")
                        nm = fn.get("name") if isinstance(fn, dict) else tc.get("name")
                        if nm:
                            tool_names.append(str(nm))
        if tool_names:
            if any(nm.lower() in _INTERACTIVE_USER_TOOLS for nm in tool_names):
                return fa, "ended_on_ask_user"
            return fa, "aborted_on_tool_call"

    return fa, ""


def inspect_answer(raw_answer: Any, finish_reason: str = "") -> dict[str, Any]:
    """Compute read-only structural metrics on final_answer without mutating the original text."""
    if raw_answer is None:
        return {
            "present": False,
            "raw_len": 0,
            "effective_len": 0,
            "finish_reason": strip_surrogates(finish_reason).strip().lower(),
            "has_unclosed_code_fence": False,
            "has_only_tool_call": False,
            "has_only_think": False,
            "has_repetition_loop": False,
            "has_garbled_tail": False,
            "is_empty_json_shell": False,
            "is_json_only_block": False,
            "is_planner_json_leak": False,
            "effective_tail": "",
            "last_line": "",
            "answer_preview": "",
        }

    raw = strip_surrogates(raw_answer)
    raw_stripped = raw.strip()
    scratch = _TRACE_TAG_RE.sub("", raw_stripped)
    scratch = _OAI_CITE_RE.sub("", scratch)
    scratch = _UI_CARD_RE.sub("", scratch).strip()

    has_tool_call = bool(_TOOL_CALL_RE.search(scratch))
    outside_tool = _TOOL_CALL_RE.sub("", scratch).strip() if has_tool_call else scratch
    has_only_tool_call = has_tool_call and len(outside_tool) <= 20

    has_think = bool(_THINK_BLOCK_RE.search(scratch))
    outside_think = _THINK_BLOCK_RE.sub("", scratch).strip() if has_think else scratch
    has_only_think = has_think and len(outside_think) == 0

    non_empty_lines = [ln.strip() for ln in scratch.splitlines() if ln.strip()]
    last_line = non_empty_lines[-1] if non_empty_lines else ""
    fence_count = len(_CODE_FENCE_RE.findall(scratch))
    has_unclosed_code_fence = (fence_count % 2) == 1 and last_line != "```"

    return {
        "present": True,
        "raw_len": len(raw_stripped),
        "effective_len": len(scratch),
        "finish_reason": strip_surrogates(finish_reason).strip().lower(),
        "has_unclosed_code_fence": has_unclosed_code_fence,
        "has_only_tool_call": has_only_tool_call,
        "has_only_think": has_only_think,
        "has_repetition_loop": _has_repetition_loop(scratch) or _has_repetitive_filler_loop(scratch),
        "has_garbled_tail": _has_garbled_tail(scratch),
        "is_empty_json_shell": bool(scratch and _EMPTY_JSON_SHELL_RE.fullmatch(scratch)),
        "is_json_only_block": bool(scratch and _JSON_ONLY_BLOCK_RE.fullmatch(scratch)),
        "is_planner_json_leak": bool(
            scratch and _BARE_JSON_SHELL_RE.fullmatch(scratch) and _PLANNER_JSON_CONTENT_RE.search(scratch)
        ),
        "effective_tail": scratch[-120:] if scratch else "",
        "last_line": last_line,
        "answer_preview": make_answer_preview(raw_stripped),
    }


def _attr_summary(attr_items: list[dict[str, Any]] | None) -> str:
    if not attr_items:
        return ""
    parts = []
    for it in attr_items[:4]:
        lbl = strip_surrogates(it.get("label") or "").strip()
        dfn = strip_surrogates(it.get("definition") or "").strip()
        rsn = strip_surrogates(it.get("reason") or "").strip()
        seg = " | ".join(x for x in (lbl, dfn[:140], rsn[:100]) if x)
        if seg:
            parts.append(seg)
    return " || ".join(parts)


def rule_check_trace(
    question: Any,
    final_answer: Any,
    *,
    finish_reason: str = "",
    trace_status: str = "",
    attr_items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run L1 deterministic rules and L2 gray-zone trigger detection for a single trace."""
    metrics = inspect_answer(final_answer, finish_reason=finish_reason)
    if not metrics["present"]:
        return {
            "decision": "pass",
            "path": None,
            "edge": False,
            "reason": "no_answer_field",
            "metrics": metrics,
        }

    eff_len = metrics["effective_len"]
    fr = metrics["finish_reason"]
    tail = metrics["effective_tail"].rstrip()
    clean_q = clean_question(question, max_chars=300)

    # L1.1: Blank or network/timeout aborted answer
    if eff_len == 0 or (fr in {"error", "timeout", "network_error", "aborted", "cancelled"} and eff_len < 40):
        return {
            "decision": "hit",
            "path": "S13.M3.1",
            "edge": False,
            "reason": "empty_or_aborted_answer",
            "metrics": metrics,
        }

    # L1.2: System error / gateway fallback text
    if eff_len <= 320 and _SYSTEM_FALLBACK_RE.search(metrics["answer_preview"]):
        if not _COMPLIANCE_DISCLAIMER_RE.search(metrics["answer_preview"]):
            return {
                "decision": "hit",
                "path": "S13.M3.3",
                "edge": False,
                "reason": "system_fallback_text",
                "metrics": metrics,
            }

    # L1.3: Mid-stream hard truncation, garbled output, or repetition loop
    if (
        metrics["has_repetition_loop"]
        or metrics["has_garbled_tail"]
        or (fr in {"length", "max_tokens", "incomplete"} and bool(tail) and tail[-1] not in _TERMINAL_PUNCT)
        or (metrics["has_unclosed_code_fence"] and eff_len >= 40)
    ):
        return {
            "decision": "hit",
            "path": "S13.M3.2",
            "edge": False,
            "reason": "truncated_or_corrupted_stream",
            "metrics": metrics,
        }

    # L1.4: Only tool_call, only <think>, empty JSON shell, or raw planner JSON block leaked as answer
    if (
        metrics["has_only_tool_call"]
        or metrics["has_only_think"]
        or metrics.get("is_empty_json_shell")
        or metrics.get("is_planner_json_leak")
    ):
        if metrics.get("is_empty_json_shell"):
            reason_l14 = "empty_json_shell"
        elif metrics.get("is_planner_json_leak"):
            reason_l14 = "planner_json_leaked"
        else:
            reason_l14 = "tool_call_or_think_only"
        return {
            "decision": "hit",
            "path": "S13.M1.1",
            "edge": False,
            "reason": reason_l14,
            "metrics": metrics,
        }

    # L1.5: Trace stopped without final synthesis (empty return / aborted tool_call / ask_user clarification)
    if trace_status in {"output_none", "aborted_on_tool_call"} and eff_len < 500:
        return {
            "decision": "hit",
            "path": "S13.M1.1",
            "edge": False,
            "reason": f"trace_{trace_status}",
            "metrics": metrics,
        }
    if trace_status == "ended_on_ask_user" and eff_len < 500:
        return {
            "decision": "hit",
            "path": "S13.M1.2",
            "edge": False,
            "reason": "trace_ended_on_ask_user",
            "metrics": metrics,
        }

    # L2: Gray-zone triggers (sent to lightweight LLM verification)
    attr_blob = _attr_summary(attr_items)
    if attr_blob and _ATTR_ABNORMAL_CUE_RE.search(attr_blob):
        return {
            "decision": "gray",
            "path": None,
            "edge": False,
            "reason": "attribution_abnormal_cue",
            "metrics": metrics,
        }

    if (
        metrics.get("is_json_only_block")
        and eff_len <= 500
        and not re.search(r"\bjson\b", clean_q, re.IGNORECASE)
    ):
        return {
            "decision": "gray",
            "path": None,
            "edge": False,
            "reason": "json_only_candidate",
            "metrics": metrics,
        }

    if (
        eff_len <= 180
        and _PROCESS_STATUS_RE.search(metrics["answer_preview"])
        and not re.search(r"(?:\d+(?:\.\d+)?%|\$\d|\|[^|\n]+\|)", metrics["answer_preview"])
    ):
        return {
            "decision": "gray",
            "path": None,
            "edge": False,
            "reason": "process_status_only_candidate",
            "metrics": metrics,
        }

    last_line = metrics.get("last_line") or ""
    is_closed_code_block = last_line.startswith("```") and not metrics["has_unclosed_code_fence"]
    if (
        60 <= eff_len < 1200
        and fr not in {"stop", "end_turn"}
        and not is_closed_code_block
        and tail
        and tail[-1] not in _TERMINAL_PUNCT
    ):
        if _MID_CLAUSE_TAIL_RE.search(tail) or (
            eff_len >= 80
            and len(last_line) >= 40
            and not re.match(r"^\s*(?:#|[-*+]|\d+\.|\|)", last_line)
            and re.search(r"[A-Za-z]{2,}$", tail)
            and not re.search(r"https?://\S+$", tail)
        ):
            return {
                "decision": "gray",
                "path": None,
                "edge": False,
                "reason": "suspected_mid_sentence_truncation",
                "metrics": metrics,
            }

    if (
        0 < eff_len <= 35
        and len(clean_q) >= 25
        and not re.search(r"[\d$¥€£%]", metrics["answer_preview"])
        and not _COMPLIANCE_DISCLAIMER_RE.search(metrics["answer_preview"])
    ):
        return {
            "decision": "gray",
            "path": None,
            "edge": False,
            "reason": "suspicious_tiny_answer",
            "metrics": metrics,
        }

    return {
        "decision": "pass",
        "path": None,
        "edge": False,
        "reason": "normal",
        "metrics": metrics,
    }


def _parse_jsonl_objects(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in (text or "").splitlines():
        s = line.strip().rstrip(",")
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                rows.append(obj)
        except Exception:
            continue
    return rows


def verify_gray_traces_llm(
    gray_traces: list[dict[str, Any]],
    call_text_fn: Callable[[str], str],
    prompt_template: str,
    *,
    batch_size: int = 30,
) -> dict[str, tuple[str, bool]]:
    """Verify gray-zone traces in batches; fail-open to PASS on malformed/missing rows."""
    if not gray_traces:
        return {}
    hits: dict[str, tuple[str, bool]] = {}
    step = max(1, int(batch_size))
    for i in range(0, len(gray_traces), step):
        batch = gray_traces[i : i + step]
        lines = []
        for tr in batch:
            lines.append(
                json.dumps(
                    {
                        "trace_id": tr["trace_id"],
                        "question": clean_question(tr.get("question"), max_chars=250),
                        "answer_preview": tr.get("answer_preview", ""),
                        "raw_len": int(tr.get("raw_len") or 0),
                        "effective_len": int(tr.get("effective_len") or 0),
                        "finish_reason": tr.get("finish_reason", ""),
                        "attr_clues": tr.get("attr_clues", ""),
                    },
                    ensure_ascii=False,
                )
            )
        prompt = (
            f"{prompt_template.strip()}\n\n"
            f"## 待核验条目（共 {len(batch)} 条，每行一个 JSON）\n"
            + "\n".join(lines)
        )
        try:
            raw_out = call_text_fn(prompt)
        except Exception:
            continue
        want_ids = {str(tr["trace_id"]) for tr in batch}
        for row in _parse_jsonl_objects(raw_out):
            tid = str(row.get("trace_id") or "").strip()
            if tid not in want_ids:
                continue
            verdict = str(row.get("verdict") or "").strip().strip("`").upper()
            if verdict in S13_LEAF_SET:
                hits[tid] = (verdict, bool(row.get("edge", False)))
    return hits


def pre_reroute_causal_stage(item: dict[str, Any]) -> tuple[str, str | None]:
    """Deterministic causal-chain pre-rerouting strictly inside {S1, S10, S3, S4}."""
    cur = str(item.get("l1") or item.get("stage") or "").strip()
    if cur not in CAUSAL_CHAIN_STAGES:
        return cur, None
    blob = " ".join(
        strip_surrogates(item.get(k) or "") for k in ("label", "definition", "reason")
    )
    comp = strip_surrogates(item.get("component") or "").lower()
    comp_raw = strip_surrogates(item.get("component_raw") or "").lower()

    if cur == "S4" and _SYNTAX_PRE_EXEC_RE.search(blob):
        return "S10", cur
    if cur in ("S3", "S4") and _SCHEMA_PRE_EXEC_RE.search(blob):
        return "S10", cur
    if cur == "S10" and ("planner-finquery" in comp or "planner-finquery" in comp_raw) and _PLAN_PRE_REQ_RE.search(blob):
        return "S1", cur
    return cur, None
