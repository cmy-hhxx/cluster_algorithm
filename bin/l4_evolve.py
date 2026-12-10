#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""动态 L4 演化引擎（低频异步运行：四道硬门禁 + 原子落盘 + 限量回补 + 发版对齐）。

支持两种演化场景：
  - 场景 A (split) ：尚未下钻 L4 的大 L3 叶子（默认 >=3000 条）自动归纳 2–5 个互斥子类。
  - 场景 B (extend)：已有 L4 父叶累计足够多 `unfit`（装不下）样本时，尾部追加 1–2 个新子类。
"""
from __future__ import annotations

import collections
import datetime
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import classify as CL  # noqa: E402
import cluster as C  # noqa: E402
import l4_apply  # noqa: E402
import l4_registry  # noqa: E402

VAGUE_WORDS = ("其他", "杂项", "未知", "miscellaneous", "其它")
IMPERATIVE_PREFIXES = (
    "修正", "修复", "补齐", "补上", "核对", "校验", "校正", "区分", "对齐",
    "加强", "优化", "完善", "避免", "杜绝", "禁止", "收住", "忠实", "改取",
    "确保", "提升", "改善", "规范", "排查",
)
_SIBLING_REF_RE = re.compile(r"\b(S\d+\.M[1-7]\.\d+\.\d+)\b")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)).strip() or default)
    except Exception:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)).strip() or default)
    except Exception:
        return default


def default_thresholds() -> dict[str, Any]:
    return {
        "min_split_size": _env_int("CLUSTER_L4_EVOLVE_MIN_SIZE", 3000),
        "max_parents": _env_int("CLUSTER_L4_MAX_PARENTS", 30),
        "max_splits_per_run": _env_int("CLUSTER_L4_MAX_SPLITS_PER_RUN", 2),
        "cooldown_days": _env_int("CLUSTER_L4_COOLDOWN_DAYS", 14),
        "max_children": _env_int("CLUSTER_L4_MAX_CHILDREN", 6),
        "min_unfit": _env_int("CLUSTER_L4_MIN_UNFIT", 50),
        "min_unfit_sessions": _env_int("CLUSTER_L4_MIN_UNFIT_SESSIONS", 10),
        "max_trial_edge": _env_float("CLUSTER_L4_MAX_TRIAL_EDGE", 0.20),
        "new_split_backfill": _env_int("CLUSTER_L4_NEW_SPLIT_BACKFILL", 2000),
    }


def _now_dt() -> datetime.datetime:
    return datetime.datetime.now().astimezone()


def _extract_json_obj(resp: dict[str, Any]) -> dict[str, Any] | None:
    text = ""
    for o in resp.get("output") or []:
        for c in o.get("content") or []:
            if c.get("type") == "output_text":
                text += c.get("text", "")
    text = text.strip()
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _bigrams(text: str) -> set[str]:
    clean = "".join(ch for ch in (text or "").lower() if "\u4e00" <= ch <= "\u9fff" or ch.isalnum())
    if len(clean) < 2:
        return {clean} if clean else set()
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def bigram_jaccard(a: str, b: str) -> float:
    ba, bb = _bigrams(a), _bigrams(b)
    if not ba or not bb:
        return 0.0
    return len(ba & bb) / max(1, len(ba | bb))


def _in_cooldown(state: dict[str, Any], key: str, now_dt: datetime.datetime) -> bool:
    entry = (state.get("cooldowns") or {}).get(key)
    if not entry:
        return False
    until_s = entry.get("until") if isinstance(entry, dict) else str(entry)
    if not until_s:
        return False
    try:
        until_dt = datetime.datetime.fromisoformat(until_s)
        if until_dt.tzinfo is None:
            until_dt = until_dt.replace(tzinfo=now_dt.tzinfo)
        return now_dt < until_dt
    except Exception:
        return False


def _set_cooldown(state: dict[str, Any], key: str, days: int, reason: str, now_dt: datetime.datetime) -> None:
    until = (now_dt + datetime.timedelta(days=max(1, int(days)))).isoformat(timespec="seconds")
    state.setdefault("cooldowns", {})[key] = {"until": until, "reason": reason[:200]}


def format_subs_table(leaf: str, children_by_id: dict[str, dict[str, Any]]) -> tuple[list[str], str]:
    subs = sorted([k for k in children_by_id if k.startswith(leaf + ".")], key=lambda x: (int(x.split(".")[-1]) if x.split(".")[-1].isdigit() else 999, x))
    lines = []
    for sid in subs:
        n = children_by_id[sid]
        lines.append(f"| `{sid}` | {n['name']} | {n['definition']} | 收：{n['include']} | 不收：{n['exclude']} |")
    return subs, "\n".join(lines)


# ---------------------------------------------------------------- Gate 2: Structural & Semantic Lint
def validate_candidate_children(
    leaf: str,
    candidates: list[dict[str, Any]],
    *,
    existing_children: dict[str, dict[str, Any]] | None = None,
    mode: str = "split",
    max_children: int = 6,
    parent_meta: dict[str, Any] | None = None,
    sibling_l3_nodes: list[dict[str, Any]] | None = None,
) -> tuple[bool, str, dict[str, dict[str, Any]]]:
    """门禁 2：校验候选子类 ID、现象命名（禁祈使动词）、兄弟互斥 exclude、跨叶防重叠与 bigram Jaccard 去重。"""
    existing = dict(existing_children or {})
    if not isinstance(candidates, list) or not candidates:
        return False, "候选子类为空", {}

    if mode == "split":
        if not (2 <= len(candidates) <= 5):
            return False, f"split 子类数量必须在 2–5 之间（实际 {len(candidates)}）", {}
        expected_ids = [f"{leaf}.{i}" for i in range(1, len(candidates) + 1)]
    else:
        if not (1 <= len(candidates) <= 2):
            return False, f"extend 新子类数量必须在 1–2 之间（实际 {len(candidates)}）", {}
        max_idx = 0
        for eid in existing:
            tail = eid.rsplit(".", 1)[-1]
            if tail.isdigit():
                max_idx = max(max_idx, int(tail))
        if max_idx + len(candidates) > max_children:
            return False, f"扩展后子类数 {max_idx + len(candidates)} 超过上限 {max_children}", {}
        expected_ids = [f"{leaf}.{i}" for i in range(max_idx + 1, max_idx + 1 + len(candidates))]

    normalized: dict[str, dict[str, Any]] = {}
    cand_ids = {str(c.get("id") or "").strip() for c in candidates}
    if len(cand_ids) != len(candidates) or cand_ids != set(expected_ids):
        # 允许模型按顺序给出但略过空字段时仍严格校验 ID 对齐
        return False, f"子类 ID 必须严格为 {expected_ids}，实际为 {sorted(cand_ids)}", {}

    p_name = str((parent_meta or {}).get("name") or "").strip()
    p_def = str((parent_meta or {}).get("definition") or "").strip()
    sib_l3 = [s for s in (sibling_l3_nodes or []) if str(s.get("id") or "") != leaf]

    all_sibling_ids = set(existing) | cand_ids
    for c in candidates:
        cid = str(c.get("id") or "").strip()
        name = str(c.get("name") or "").strip()
        plain = str(c.get("plain") or "").strip()
        defn = str(c.get("definition") or "").strip()
        inc = str(c.get("include") or "").strip()
        exc = str(c.get("exclude") or "").strip()
        for k, val in (("name", name), ("plain", plain), ("definition", defn), ("include", inc), ("exclude", exc)):
            if not val:
                return False, f"{cid}: 字段 {k} 为空", {}
        if len(name) > 18:
            return False, f"{cid}: name 超过 18 字（{len(name)}）: {name}", {}
        for vw in VAGUE_WORDS:
            if vw in name.lower():
                return False, f"{cid}: name 含禁用模糊词 {vw!r}", {}
        if name.startswith(IMPERATIVE_PREFIXES):
            return False, f"{cid}: name 不得以整改动词开头（应描述失效现象）: {name}", {}
        if p_name and name == p_name:
            return False, f"{cid}: name 与父叶 {leaf} 重复: {name}", {}
        if p_name or p_def:
            p_sim = bigram_jaccard(name + defn, p_name + p_def)
            if p_sim >= 0.55:
                return False, f"{cid}: 与父叶 {leaf} 语义套壳重叠（bigram Jaccard={p_sim:.2f} >= 0.55）", {}
        for sib in sib_l3:
            s_id = str(sib.get("id") or "").strip()
            s_name = str(sib.get("name") or "").strip()
            s_def = str(sib.get("definition") or "").strip()
            if s_name and name == s_name:
                return False, f"{cid}: name 与同环节兄弟 L3 叶子 {s_id} 重复: {name}", {}
            s_sim = bigram_jaccard(name + defn, s_name + s_def)
            if s_sim >= 0.55:
                return False, f"{cid}: 侵占同环节兄弟 L3 叶子 {s_id}（{s_name}，Jaccard={s_sim:.2f} >= 0.55）", {}
        if "其他" in exc or "其它" in exc:
            return False, f"{cid}: exclude 禁止使用「其他」兜底", {}

        refs = set(_SIBLING_REF_RE.findall(exc))
        if cid in refs:
            return False, f"{cid}: exclude 引用了自身", {}
        sib_refs = {r for r in refs if r in all_sibling_ids and r != cid}
        if not sib_refs:
            return False, f"{cid}: exclude 未指向具体兄弟 id（如 {sorted(all_sibling_ids - {cid})[:2]}）", {}

        normalized[cid] = {
            "name": name,
            "definition": defn,
            "include": inc,
            "exclude": exc,
            "plain": plain,
        }

    # Bigram Jaccard 语义去重（候选之间 + 候选与已有兄弟之间）
    pool = {**existing, **normalized}
    cand_list = sorted(normalized)
    for cid in cand_list:
        t1 = normalized[cid]["name"] + normalized[cid]["definition"]
        for oid, ometa in pool.items():
            if oid == cid:
                continue
            t2 = str(ometa.get("name") or "") + str(ometa.get("definition") or "")
            sim = bigram_jaccard(t1, t2)
            if sim >= 0.65:
                return False, f"{cid} 与 {oid} 语义过于重叠（bigram Jaccard={sim:.2f} >= 0.65）", {}

    return True, "ok", normalized


# ---------------------------------------------------------------- Sample Fetching (RO PG / HTTP fallback)
def _fetch_leaf_samples_ro(backend: Any, models: list[str], leaf: str, limit: int = 120) -> list[dict[str, Any]]:
    try:
        with backend.connect_ro("aime_cluster_l4_evolve_ro") as conn:
            rows = conn.execute(
                """
                SELECT
                    p.problem_id, p.component, p.label, p.scope, p.turn_index, p.problem_index,
                    o.attr_offset, o.attr_len, pf.rel_path AS attr_rel,
                    i.session_id
                FROM public.eval_problems p
                JOIN public.eval_outputs o ON o.output_id = p.output_id AND o.is_latest = TRUE
                JOIN public.eval_inputs i ON i.input_id = p.input_id AND NOT i.is_deleted
                LEFT JOIN public.pack_files pf ON pf.file_id = o.attr_file_id
                WHERE p.model = ANY(%s)
                  AND p.cluster_code = %s
                ORDER BY p.problem_id DESC
                LIMIT %s
                """,
                (models, leaf, int(limit)),
            ).fetchall()
    except Exception:
        return []

    if not rows:
        return []
    import pg_cluster as PGC

    hydrated = PGC.hydrate_problems_from_zst([dict(r) for r in rows], backend.pread_attr)
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        pid = int(d["problem_id"])
        prob = hydrated.get(pid) or {}
        tool, _, _ = C.canon_component(C.clean(d.get("component") or prob.get("component")))
        out.append(
            {
                "seq": pid,
                "problem_id": pid,
                "session_id": C.clean(d.get("session_id")),
                "component": tool or C.clean(d.get("component")),
                "label": C.clean(d.get("label") or prob.get("label")),
                "definition": C.clean(prob.get("definition")),
                "reason": C.clean(prob.get("reason")),
            }
        )
    return out


def _fetch_leaf_samples_http(backend: Any, models: list[str], leaf: str, limit: int = 80) -> list[dict[str, Any]]:
    qres = backend.query_traces(models=models, cluster_code=leaf, limit=min(200, max(20, limit)), offset=0)
    traces = qres.get("items") or []
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for tr in traces:
        if len(out) >= limit:
            break
        iid = tr.get("input_id")
        if iid is None:
            continue
        try:
            detail = backend.get_detail(int(iid), text_mode="raw")
        except Exception:
            continue
        attr = detail.get("attribution") if isinstance(detail.get("attribution"), dict) else {}
        probs: list[dict[str, Any]] = []
        for t in attr.get("turns") or []:
            if isinstance(t, dict):
                probs.extend(p for p in C.as_list(t.get("problem")) if isinstance(p, dict))
        for p in attr.get("session_problem") or []:
            if isinstance(p, dict):
                probs.append(p)
        for p in probs:
            pid_raw = p.get("problem_id")
            if pid_raw is None:
                continue
            pid = int(pid_raw)
            if pid in seen:
                continue
            if C.clean(p.get("cluster_code")) != leaf:
                continue
            seen.add(pid)
            tool, _, _ = C.canon_component(C.clean(p.get("component")))
            out.append(
                {
                    "seq": pid,
                    "problem_id": pid,
                    "session_id": C.clean(tr.get("session_id")),
                    "component": tool or C.clean(p.get("component")),
                    "label": C.clean(p.get("label")),
                    "definition": C.clean(p.get("definition")),
                    "reason": C.clean(p.get("reason")),
                }
            )
            if len(out) >= limit:
                break
    return out


def fetch_leaf_samples(backend: Any, models: list[str], leaf: str, limit: int = 120) -> list[dict[str, Any]]:
    rows = _fetch_leaf_samples_ro(backend, models, leaf, limit=limit)
    if rows:
        return rows
    return _fetch_leaf_samples_http(backend, models, leaf, limit=limit)


def fetch_parent_control_samples(backend: Any, models: list[str], existing_ids: list[str], limit: int = 20) -> list[dict[str, Any]]:
    if not existing_ids:
        return []
    try:
        with backend.connect_ro("aime_cluster_l4_ctrl_ro") as conn:
            rows = conn.execute(
                """
                SELECT
                    p.problem_id, p.component, p.label, p.scope, p.turn_index, p.problem_index,
                    o.attr_offset, o.attr_len, pf.rel_path AS attr_rel,
                    i.session_id
                FROM public.eval_problems p
                JOIN public.eval_outputs o ON o.output_id = p.output_id AND o.is_latest = TRUE
                JOIN public.eval_inputs i ON i.input_id = p.input_id AND NOT i.is_deleted
                LEFT JOIN public.pack_files pf ON pf.file_id = o.attr_file_id
                WHERE p.model = ANY(%s)
                  AND p.cluster_code = ANY(%s)
                ORDER BY p.problem_id DESC
                LIMIT %s
                """,
                (models, existing_ids, int(limit)),
            ).fetchall()
    except Exception:
        rows = []
    if rows:
        import pg_cluster as PGC

        hydrated = PGC.hydrate_problems_from_zst([dict(r) for r in rows], backend.pread_attr)
        out = []
        for r in rows:
            d = dict(r)
            pid = int(d["problem_id"])
            prob = hydrated.get(pid) or {}
            tool, _, _ = C.canon_component(C.clean(d.get("component") or prob.get("component")))
            out.append(
                {
                    "seq": pid,
                    "problem_id": pid,
                    "session_id": C.clean(d.get("session_id")),
                    "component": tool or C.clean(d.get("component")),
                    "label": C.clean(d.get("label") or prob.get("label")),
                    "definition": C.clean(prob.get("definition")),
                    "reason": C.clean(prob.get("reason")),
                }
            )
        return out
    return _fetch_leaf_samples_http(backend, models, existing_ids[0], limit=limit)


# ---------------------------------------------------------------- Induction Prompts
def _format_sibling_l3_block(sibling_l3_nodes: list[dict[str, Any]] | None) -> str:
    if not sibling_l3_nodes:
        return ""
    lines = ["## 同环节其他兄弟 L3 叶子（严禁把下列已独立建叶的失效拆进本父叶）"]
    for s in sorted(sibling_l3_nodes, key=lambda x: str(x.get("id") or "")):
        lines.append(f"- `{s.get('id', '')}` {s.get('name', '')}：{str(s.get('definition') or '')[:70]}")
    return "\n".join(lines) + "\n\n"


def _build_split_induct_prompt(
    leaf: str,
    leaf_meta: dict[str, Any],
    samples: list[dict[str, Any]],
    *,
    total_count: int | None = None,
    sibling_l3_nodes: list[dict[str, Any]] | None = None,
) -> str:
    tmpl = open(os.path.join(ROOT, "prompts", "02_l4_induct.md"), encoding="utf-8").read()
    base = tmpl.replace("{{ROOT}}", ROOT).replace("{{RUN}}", "runtime").replace("{{LEAF}}", leaf)
    sample_lines = "\n".join(
        json.dumps(
            {
                "seq": r["seq"],
                "component": r.get("component", ""),
                "label": r.get("label", "")[:120],
                "definition": r.get("definition", "")[:300],
                "reason": r.get("reason", "")[:300],
            },
            ensure_ascii=False,
        )
        for r in samples[:80]
    )
    scale_line = (
        f"- **线上全量规模**：{int(total_count):,} 条（已满足准入 A ≥300 条门槛；下方仅展示其中 {min(len(samples), 80)} 条代表抽样，请勿把抽样条数当成全量规模）\n"
        if total_count is not None
        else ""
    )
    sib_block = _format_sibling_l3_block(sibling_l3_nodes)
    return (
        f"{base}\n\n"
        f"## 当前父叶 `{leaf}` 现状\n"
        f"{scale_line}"
        f"- 名称：{leaf_meta.get('name', '')}\n"
        f"- 定义：{leaf_meta.get('definition', '')}\n"
        f"- include：{leaf_meta.get('include', '')}\n"
        f"- exclude：{leaf_meta.get('exclude', '')}\n\n"
        f"{sib_block}"
        f"## 抽样条目（{min(len(samples), 80)} 条代表样本）\n```jsonl\n{sample_lines}\n```\n\n"
        f"只输出合法 JSON 对象（见 §5），不要额外文字或解释。"
    )


def _build_extend_induct_prompt(
    leaf: str,
    leaf_meta: dict[str, Any],
    existing: dict[str, dict[str, Any]],
    next_idx: int,
    unfit_rows: list[dict[str, Any]],
    *,
    sibling_l3_nodes: list[dict[str, Any]] | None = None,
) -> str:
    tmpl = open(os.path.join(ROOT, "prompts", "06_l4_extend.md"), encoding="utf-8").read()
    _, existing_table = format_subs_table(leaf, existing)
    sessions = {str(r.get("session_id") or "") for r in unfit_rows if str(r.get("session_id") or "").strip()}
    sample_lines = "\n".join(
        json.dumps(
            {
                "seq": r.get("problem_id") or r.get("seq"),
                "component": r.get("component", ""),
                "label": r.get("label", "")[:120],
                "definition": r.get("definition", "")[:300],
                "reason": r.get("reason", "")[:300],
            },
            ensure_ascii=False,
        )
        for r in unfit_rows[:60]
    )
    sib_block = _format_sibling_l3_block(sibling_l3_nodes).rstrip("\n")
    return (
        tmpl.replace("{{LEAF}}", leaf)
        .replace("{{NEXT_IDX}}", str(next_idx))
        .replace("{{UNFIT_N}}", str(len(unfit_rows)))
        .replace("{{UNFIT_SESSIONS}}", str(len(sessions) or 1))
        .replace("{{PARENT_DEF}}", str(leaf_meta.get("definition") or ""))
        .replace("{{EXISTING_TABLE}}", "| 子类 | 名称 | 定义 | include | exclude |\n|---|---|---|---|---|\n" + existing_table)
        .replace("{{SIBLINGS_BLOCK}}", sib_block)
        .replace("{{SAMPLES}}", f"```jsonl\n{sample_lines}\n```")
    )


# ---------------------------------------------------------------- Gate 3: Trial Verification
def verify_trial_split(
    gateways: list[str],
    leaf: str,
    cand_nodes: dict[str, dict[str, Any]],
    samples: list[dict[str, Any]],
    *,
    max_trial_edge: float = 0.20,
    judge_fn=l4_apply.judge_chunk,
) -> tuple[bool, str, dict[str, Any]]:
    trial_rows = samples[:60]
    if len(trial_rows) < 10:
        return False, f"试判样本不足（{len(trial_rows)} < 10）", {}
    subs = format_subs_table(leaf, cand_nodes)
    try:
        out = judge_fn(gateways, leaf, subs, trial_rows)
    except Exception as exc:  # noqa: BLE001
        return False, f"试判调用失败：{exc}", {}
    rate = len(out) / max(1, len(trial_rows))
    if rate < 0.95:
        return False, f"试判有效率过低：{rate:.1%} < 95%", {}
    edge_cnt = sum(1 for r in out if r.get("edge") or r.get("unfit"))
    edge_rate = edge_cnt / len(out)
    if edge_rate > max_trial_edge:
        return False, f"试判 edge 率过高：{edge_rate:.1%} > {max_trial_edge:.0%}", {"edge_rate": edge_rate}
    counts = collections.Counter(str(r["path"]) for r in out)
    max_share = max(counts.values()) / len(out)
    if max_share > 0.75:
        return False, f"存在垄断子类（max_share={max_share:.1%} > 75%）", {"counts": dict(counts)}
    if len(trial_rows) >= 20:
        for cid in cand_nodes:
            share = counts.get(cid, 0) / len(out)
            if share < 0.08:
                return False, f"存在长尾空洞子类 {cid}（share={share:.1%} < 8%）", {"counts": dict(counts)}
    return True, "ok", {"trial_n": len(out), "edge_rate": edge_rate, "counts": dict(counts)}


def verify_trial_extend(
    gateways: list[str],
    leaf: str,
    existing_nodes: dict[str, dict[str, Any]],
    cand_nodes: dict[str, dict[str, Any]],
    unfit_rows: list[dict[str, Any]],
    control_rows: list[dict[str, Any]],
    *,
    judge_fn=l4_apply.judge_chunk,
) -> tuple[bool, str, dict[str, Any]]:
    merged = {**existing_nodes, **cand_nodes}
    subs = format_subs_table(leaf, merged)
    unfit_slice = [
        {
            "seq": int(r.get("problem_id") or r.get("seq")),
            "component": r.get("component", ""),
            "label": r.get("label", ""),
            "definition": r.get("definition", ""),
            "reason": r.get("reason", ""),
        }
        for r in unfit_rows[:40]
    ]
    unfit_pids = {r["seq"] for r in unfit_slice}
    ctrl_slice = [r for r in control_rows[:20] if int(r["seq"]) not in unfit_pids]
    combined = unfit_slice + ctrl_slice
    if not unfit_slice:
        return False, "缺少 unfit 试判样本", {}
    try:
        out = judge_fn(gateways, leaf, subs, combined)
    except Exception as exc:  # noqa: BLE001
        return False, f"扩类试判调用失败：{exc}", {}
    if len(out) / len(combined) < 0.95:
        return False, f"扩类试判有效率过低：{len(out)}/{len(combined)}", {}

    by_seq = {int(r["seq"]): r for r in out}
    new_ids = set(cand_nodes)
    absorbed = sum(
        1 for pid in unfit_pids
        if (r := by_seq.get(pid)) is not None and str(r.get("path")) in new_ids and not r.get("unfit")
    )
    absorb_rate = absorbed / len(unfit_pids)
    if absorb_rate < 0.40:
        return False, f"新子类对 unfit 吸收率不足：{absorb_rate:.1%} < 40%", {"absorb_rate": absorb_rate}

    ctrl_edge_rate = 0.0
    if ctrl_slice:
        ctrl_out = [by_seq[r["seq"]] for r in ctrl_slice if r["seq"] in by_seq]
        ctrl_stolen = sum(1 for r in ctrl_out if str(r.get("path")) in new_ids) / max(1, len(ctrl_out))
        ctrl_edge_rate = sum(1 for r in ctrl_out if r.get("edge")) / max(1, len(ctrl_out))
        if ctrl_stolen > 0.25 or ctrl_edge_rate > 0.30:
            return False, f"新子类侵蚀已有样本（stolen={ctrl_stolen:.1%}, ctrl_edge={ctrl_edge_rate:.1%}）", {}

    return True, "ok", {"absorb_rate": absorb_rate, "ctrl_edge_rate": ctrl_edge_rate}


# ---------------------------------------------------------------- Main Evolution Orchestrator
def run_evolve(
    backend: Any,
    models: list[str],
    *,
    mode: str = "auto",
    only_leaves: list[str] | None = None,
    propose_only: bool = False,
    dry_run: bool = False,
    max_splits: int | None = None,
    min_leaf_size: int | None = None,
    concurrency: int = 4,
    thresholds: dict[str, Any] | None = None,
    gateway_checker=CL.healthy_gateways,
    llm_call=CL.call,
    judge_fn=l4_apply.judge_chunk,
    sample_fetcher=None,
    control_fetcher=None,
    backfill_fn=None,
    publish_fn=None,
) -> dict[str, Any]:
    """执行一轮动态 L4 演化（先 Scene B 扩类，再 Scene A 新拆）。"""
    cfg = default_thresholds()
    if thresholds:
        cfg.update(thresholds)
    if max_splits is not None:
        cfg["max_splits_per_run"] = max(0, int(max_splits))
    if min_leaf_size is not None:
        cfg["min_split_size"] = max(1, int(min_leaf_size))

    now_dt = _now_dt()
    data_root = str(backend.data_root)
    inv, _, _ = C.taxonomy()
    inv_nodes = {n["id"]: n for n in inv["nodes"]}
    static_l4 = l4_registry.load_static_l4()
    dynamic_l4 = l4_registry.load_dynamic_l4(data_root=data_root)
    effective_l4 = {**dynamic_l4, **static_l4}
    state = l4_registry.load_evolve_state(data_root=data_root)

    only_set = set(only_leaves or [])
    by_parent: dict[str, dict[str, dict[str, Any]]] = collections.defaultdict(dict)
    for code, meta in effective_l4.items():
        if code.count(".") == 3:
            by_parent[code.rsplit(".", 1)[0]][code] = meta

    # Collect per-L3 counts across models dynamically via pure HTTP
    l3_counts: collections.Counter[str] = collections.Counter()
    cluster_rows = backend.query_clusters(models=models, group_by="l3", limit=500)
    for r in cluster_rows:
        leaf = str(r.get("l3_leaf") or "").strip()
        if leaf and leaf in inv_nodes:
            l3_counts[leaf] += int(r.get("problem_cnt") or 0)

    consumed_pids = {int(x) for x in state.get("consumed_unfit_pids") or []}
    unfit_all = l4_registry.load_unfit_candidates(data_root=data_root, consumed_ids=consumed_pids)
    unfit_by_leaf: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for rec in unfit_all:
        lf = str(rec.get("leaf") or "").strip()
        if lf:
            unfit_by_leaf[lf].append(rec)

    # Gate 1 candidate selection
    extend_candidates: list[tuple[str, list[dict[str, Any]]]] = []
    if mode in ("auto", "extend"):
        for lf, rows in sorted(unfit_by_leaf.items(), key=lambda kv: -len(kv[1])):
            if only_set and lf not in only_set:
                continue
            existing = by_parent.get(lf, {})
            if len(existing) < 2 or len(existing) >= cfg["max_children"]:
                continue
            if len(rows) < cfg["min_unfit"]:
                continue
            sess_cnt = len({str(r.get("session_id") or "").strip() for r in rows if str(r.get("session_id") or "").strip()})
            if sess_cnt < cfg["min_unfit_sessions"]:
                continue
            if _in_cooldown(state, f"extend:{lf}", now_dt):
                continue
            extend_candidates.append((lf, rows))

    split_candidates: list[tuple[str, int]] = []
    active_parents = {p for p, children in by_parent.items() if len(children) >= 2}
    if mode in ("auto", "split") and len(active_parents) < cfg["max_parents"] and cfg["max_splits_per_run"] > 0:
        for lf, cnt in l3_counts.most_common():
            if only_set and lf not in only_set:
                continue
            if lf in active_parents:
                continue
            if cnt < cfg["min_split_size"]:
                continue
            if _in_cooldown(state, f"split:{lf}", now_dt):
                continue
            split_candidates.append((lf, cnt))

    summary: dict[str, Any] = {
        "at": now_dt.isoformat(timespec="seconds"),
        "dry_run": dry_run,
        "propose_only": propose_only,
        "active_parents": len(active_parents),
        "max_parents": cfg["max_parents"],
        "extend_eligible": [lf for lf, _ in extend_candidates],
        "split_eligible": [{"leaf": lf, "count": cnt} for lf, cnt in split_candidates[:10]],
        "accepted": [],
        "rejected": [],
    }

    if dry_run or (not extend_candidates and not split_candidates):
        print(
            f"[evolve-l4] active_parents={len(active_parents)}/{cfg['max_parents']} "
            f"extend_eligible={summary['extend_eligible']} split_eligible={len(split_candidates)}"
        )
        return summary

    gateways = gateway_checker()
    if not gateways:
        raise RuntimeError("归类网关不可达（rc=3）")

    fetch_leaf = sample_fetcher or (lambda lf, lim: fetch_leaf_samples(backend, models, lf, limit=lim))
    fetch_ctrl = control_fetcher or (lambda lf, eids, lim: fetch_parent_control_samples(backend, models, eids, limit=lim))
    changed = False
    added_splits: list[str] = []
    extended_unfit_rows: list[tuple[str, list[dict[str, Any]]]] = []

    # ---- Scenario B: Extend existing L4 parents
    for lf, urows in extend_candidates:
        existing = by_parent[lf]
        sib_l3 = [n for n in inv_nodes.values() if n["l1"] == lf.split(".")[0] and n["id"] != lf]
        max_idx = max((int(k.rsplit(".", 1)[-1]) for k in existing if k.rsplit(".", 1)[-1].isdigit()), default=len(existing))
        next_idx = max_idx + 1
        prompt = _build_extend_induct_prompt(lf, inv_nodes[lf], existing, next_idx, urows, sibling_l3_nodes=sib_l3)
        plan = _extract_json_obj(llm_call(gateways, prompt))
        if not plan or not plan.get("extendable"):
            reason = (plan or {}).get("reason") or "模型判定暂不值得扩类"
            _set_cooldown(state, f"extend:{lf}", cfg["cooldown_days"], reason, now_dt)
            summary["rejected"].append({"mode": "extend", "leaf": lf, "reason": reason})
            continue
        ok_lint, msg_lint, cand_nodes = validate_candidate_children(
            lf,
            plan.get("children") or [],
            existing_children=existing,
            mode="extend",
            max_children=cfg["max_children"],
            parent_meta=inv_nodes[lf],
            sibling_l3_nodes=sib_l3,
        )
        if not ok_lint:
            _set_cooldown(state, f"extend:{lf}", cfg["cooldown_days"], f"lint:{msg_lint}", now_dt)
            summary["rejected"].append({"mode": "extend", "leaf": lf, "reason": msg_lint})
            continue
        ctrl_rows = fetch_ctrl(lf, sorted(existing), 20)
        ok_trial, msg_trial, trial_info = verify_trial_extend(
            gateways, lf, existing, cand_nodes, urows, ctrl_rows, judge_fn=judge_fn
        )
        if not ok_trial:
            _set_cooldown(state, f"extend:{lf}", cfg["cooldown_days"], f"trial:{msg_trial}", now_dt)
            summary["rejected"].append({"mode": "extend", "leaf": lf, "reason": msg_trial})
            continue

        for cid, cmeta in cand_nodes.items():
            dynamic_l4[cid] = {
                **cmeta,
                "dynamic": True,
                "origin": "extend",
                "created_at": now_dt.isoformat(timespec="seconds"),
            }
        changed = True
        extended_unfit_rows.append((lf, urows))
        summary["accepted"].append({"mode": "extend", "leaf": lf, "added": sorted(cand_nodes), "trial": trial_info})
        print(f"  + [evolve-l4][extend] {lf} 新增子类 {sorted(cand_nodes)} trial={trial_info}")

    # ---- Scenario A: Split un-drilled large L3 leaves
    accepted_splits = 0
    tried_splits = 0
    max_attempts = max(cfg["max_splits_per_run"] * 2, cfg["max_splits_per_run"])
    for lf, cnt in split_candidates:
        if accepted_splits >= cfg["max_splits_per_run"] or tried_splits >= max_attempts:
            break
        if len(active_parents) + accepted_splits >= cfg["max_parents"]:
            break
        tried_splits += 1
        samples = fetch_leaf(lf, 120)
        if len(samples) < 20:
            summary["rejected"].append({"mode": "split", "leaf": lf, "reason": f"样本拉取不足({len(samples)})"})
            continue
        sib_l3 = [n for n in inv_nodes.values() if n["l1"] == lf.split(".")[0] and n["id"] != lf]
        prompt = _build_split_induct_prompt(lf, inv_nodes[lf], samples, total_count=cnt, sibling_l3_nodes=sib_l3)
        plan = _extract_json_obj(llm_call(gateways, prompt))
        if not plan or not plan.get("splittable"):
            reason = (plan or {}).get("reason") or "模型判定不值得拆"
            _set_cooldown(state, f"split:{lf}", cfg["cooldown_days"], reason, now_dt)
            summary["rejected"].append({"mode": "split", "leaf": lf, "reason": reason})
            continue
        ok_lint, msg_lint, cand_nodes = validate_candidate_children(
            lf, plan.get("children") or [], mode="split", parent_meta=inv_nodes[lf], sibling_l3_nodes=sib_l3
        )
        if not ok_lint:
            _set_cooldown(state, f"split:{lf}", cfg["cooldown_days"], f"lint:{msg_lint}", now_dt)
            summary["rejected"].append({"mode": "split", "leaf": lf, "reason": msg_lint})
            continue
        ok_trial, msg_trial, trial_info = verify_trial_split(
            gateways, lf, cand_nodes, samples, max_trial_edge=cfg["max_trial_edge"], judge_fn=judge_fn
        )
        if not ok_trial:
            _set_cooldown(state, f"split:{lf}", cfg["cooldown_days"], f"trial:{msg_trial}", now_dt)
            summary["rejected"].append({"mode": "split", "leaf": lf, "reason": msg_trial})
            continue

        for cid, cmeta in cand_nodes.items():
            dynamic_l4[cid] = {
                **cmeta,
                "dynamic": True,
                "origin": "split",
                "created_at": now_dt.isoformat(timespec="seconds"),
            }
        changed = True
        accepted_splits += 1
        added_splits.append(lf)
        summary["accepted"].append({"mode": "split", "leaf": lf, "count": cnt, "added": sorted(cand_nodes), "trial": trial_info})
        print(f"  + [evolve-l4][split] {lf} (cnt={cnt}) 新拆子类 {sorted(cand_nodes)} trial={trial_info}")

    # Gate 4: Atomic persist + bounded backfill + publish
    if changed and not propose_only:
        l4_registry.save_dynamic_l4(dynamic_l4, data_root=data_root, reason="l4-evolve")
        # 场景 B：立即重钻累计 unfit 样本并回绑
        if extended_unfit_rows:
            leaf_tags = C.jload(os.path.join(ROOT, "taxonomy", "leaf_tags.json"), {}) or {}
            eff_l4 = l4_registry.load_effective_l4(data_root=data_root)
            for lf, urows in extended_unfit_rows:
                subs = format_subs_table(lf, eff_l4)
                rows_in = [
                    {
                        "seq": int(r.get("problem_id") or r.get("seq")),
                        "component": r.get("component", ""),
                        "label": r.get("label", ""),
                        "definition": r.get("definition", ""),
                        "reason": r.get("reason", ""),
                    }
                    for r in urows
                ]
                bindings = []
                for i in range(0, len(rows_in), 60):
                    part = rows_in[i : i + 60]
                    try:
                        jout = judge_fn(gateways, lf, subs, part)
                        for r in jout:
                            bindings.append(
                                {
                                    "problem_id": int(r["seq"]),
                                    "cluster_code": str(r["path"]),
                                    "is_edge": bool(r.get("edge", False)),
                                    "tags": leaf_tags.get(lf, []),
                                }
                            )
                    except Exception as exc:  # noqa: BLE001
                        print(f"  WARN [evolve-l4] 重钻 {lf} unfit 批失败：{exc}", file=sys.stderr)
                if bindings:
                    backend.bind_clusters(bindings, batch_size=500)
                consumed_pids.update(r["seq"] for r in rows_in)

        # 场景 A：限量回补新拆大叶（最新 N 条）
        if added_splits and backfill_fn is not None:
            for lf in added_splits:
                for m in models:
                    try:
                        backfill_fn(backend, m, [lf], limit=cfg["new_split_backfill"], concurrency=concurrency)
                    except Exception as exc:  # noqa: BLE001
                        print(f"  WARN [evolve-l4] 回补 {m}/{lf} 失败：{exc}", file=sys.stderr)

        # 发版对齐 PG cluster_nodes 与静态交付物
        if publish_fn is not None:
            for m in models:
                try:
                    publish_fn(backend, m, reason="l4-evolve")
                except Exception as exc:  # noqa: BLE001
                    print(f"  WARN [evolve-l4] 发版 {m} 失败：{exc}", file=sys.stderr)

        state["consumed_unfit_pids"] = sorted(consumed_pids)[-50000:]
        state.setdefault("history", []).append(summary)
        state["history"] = state["history"][-100:]

    if not propose_only:
        state["last_auto_evolve_day"] = now_dt.strftime("%Y-%m-%d")
        l4_registry.save_evolve_state(state, data_root=data_root)
    return summary
