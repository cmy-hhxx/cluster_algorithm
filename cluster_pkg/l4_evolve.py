# -*- coding: utf-8 -*-
"""动态 L4 演化与回滚引擎（零第三方依赖：四道硬门禁 + 快照留痕 + 原子交付）。

支持两种演化场景：
  - 场景 A (split) ：尚未下钻 L4 的大 L3 叶子（默认 >=3000 条）自动归纳 2–5 个互斥子类。
  - 场景 B (extend)：已有 L4 父叶累计足够多 `unfit`（装不下）样本时，尾部追加 1–2 个新子类。
"""
from __future__ import annotations

import collections
import concurrent.futures
import datetime
import json
import os
import re
import shutil
import tempfile
import time
from typing import Any

from .cfg import ApiConfig, ClusterConfig
from .engine import __version__, _atomic_publish_staging, _file_lock
from .l4_drill import _judge_slice, _subs_table
from .llm_client import ResponsesClient, extract_json_object
from .pruner import _normalize_index_row
from .reporter import aggregate_and_deliver
from .tax_store import TaxonomyStore, jdump, jload, load_prompt_file
from .yaml_lite import load_config_file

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

    pool = {**existing, **normalized}
    for cid in sorted(normalized):
        t1 = normalized[cid]["name"] + normalized[cid]["definition"]
        for oid, ometa in pool.items():
            if oid == cid:
                continue
            t2 = str(ometa.get("name") or "") + str(ometa.get("definition") or "")
            sim = bigram_jaccard(t1, t2)
            if sim >= 0.65:
                return False, f"{cid} 与 {oid} 语义过于重叠（bigram Jaccard={sim:.2f} >= 0.65）", {}

    return True, "ok", normalized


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
    tmpl = load_prompt_file("02_l4_induct.md")
    base = tmpl.replace("{{ROOT}}", "taxonomy").replace("{{RUN}}", "runtime").replace("{{LEAF}}", leaf)
    sample_lines = "\n".join(
        json.dumps(
            {
                "seq": r["seq"],
                "component": r.get("component", ""),
                "label": (r.get("label") or "")[:120],
                "definition": (r.get("definition") or "")[:300],
                "reason": (r.get("reason") or "")[:300],
            },
            ensure_ascii=False,
        )
        for r in samples[:80]
    )
    scale_line = (
        f"- **全量规模**：{int(total_count):,} 条（已满足准入门槛；下方仅展示其中 {min(len(samples), 80)} 条代表抽样，请勿把抽样条数当成全量规模）\n"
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
    tmpl = load_prompt_file("06_l4_extend.md")
    _, existing_table = _subs_table(leaf, existing)
    sessions = {str(r.get("session_id") or "") for r in unfit_rows if str(r.get("session_id") or "").strip()}
    sample_lines = "\n".join(
        json.dumps(
            {
                "seq": r.get("seq") if r.get("seq") is not None else r.get("problem_id"),
                "component": r.get("component", ""),
                "label": (r.get("label") or "")[:120],
                "definition": (r.get("definition") or "")[:300],
                "reason": (r.get("reason") or "")[:300],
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


def verify_trial_split(
    client: ResponsesClient,
    leaf: str,
    cand_nodes: dict[str, dict[str, Any]],
    samples: list[dict[str, Any]],
    logger,
    *,
    max_trial_edge: float = 0.20,
    judge_fn=None,
) -> tuple[bool, str, dict[str, Any]]:
    """门禁 3（split）：试判样本，检查有效率、edge 率与分布均衡度。"""
    trial_rows = samples[:60]
    if len(trial_rows) < 10:
        return False, f"试判样本不足（{len(trial_rows)} < 10）", {}
    subs, table = _subs_table(leaf, cand_nodes)
    fn = judge_fn or _judge_slice
    try:
        out = fn(client, leaf, subs, table, trial_rows, logger)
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
    client: ResponsesClient,
    leaf: str,
    existing_nodes: dict[str, dict[str, Any]],
    cand_nodes: dict[str, dict[str, Any]],
    unfit_rows: list[dict[str, Any]],
    control_rows: list[dict[str, Any]],
    logger,
    *,
    judge_fn=None,
) -> tuple[bool, str, dict[str, Any]]:
    """门禁 3（extend）：验证 unfit 吸收率与存量对照组非侵蚀。"""
    merged = {**existing_nodes, **cand_nodes}
    subs, table = _subs_table(leaf, merged)
    unfit_slice = []
    for r in unfit_rows[:40]:
        seq_raw = r.get("seq") if r.get("seq") is not None else r.get("problem_id")
        try:
            seq_val = int(seq_raw)
        except (TypeError, ValueError):
            continue
        unfit_slice.append(
            {
                "seq": seq_val,
                "component": r.get("component", ""),
                "label": r.get("label", ""),
                "definition": r.get("definition", ""),
                "reason": r.get("reason", ""),
            }
        )
    if not unfit_slice:
        return False, "缺少有效 unfit 试判样本", {}
    unfit_seqs = {r["seq"] for r in unfit_slice}
    ctrl_slice = [r for r in control_rows[:20] if int(r["seq"]) not in unfit_seqs]
    combined = unfit_slice + ctrl_slice
    fn = judge_fn or _judge_slice
    try:
        out = fn(client, leaf, subs, table, combined, logger)
    except Exception as exc:  # noqa: BLE001
        return False, f"扩类试判调用失败：{exc}", {}
    if len(out) / len(combined) < 0.95:
        return False, f"扩类试判有效率过低：{len(out)}/{len(combined)}", {}

    by_seq = {int(r["seq"]): r for r in out}
    new_ids = set(cand_nodes)
    absorbed = sum(
        1 for seq in unfit_seqs
        if (r := by_seq.get(seq)) is not None and str(r.get("path")) in new_ids and not r.get("unfit")
    )
    absorb_rate = absorbed / len(unfit_seqs)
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


def _resolve_api_config(api_config: Any, tree_dir: str) -> ApiConfig:
    if isinstance(api_config, ApiConfig):
        return api_config
    if isinstance(api_config, ClusterConfig):
        return api_config.api
    if isinstance(api_config, str):
        raw = load_config_file(os.path.abspath(os.path.expanduser(api_config)))
        return ClusterConfig.from_source({**raw, "tree_dir": tree_dir, "records": []}).api
    if isinstance(api_config, dict):
        if "api" in api_config and isinstance(api_config["api"], dict):
            return ClusterConfig.from_source({**api_config, "tree_dir": tree_dir, "records": []}).api
        return ClusterConfig.from_source({"api": api_config, "tree_dir": tree_dir, "records": []}).api
    return ClusterConfig.from_source({"api": {}, "tree_dir": tree_dir, "records": []}).api


def _load_tree_items(tree_dir: str) -> list[dict[str, Any]]:
    idx_path = os.path.join(tree_dir, "item_index.jsonl")
    if not os.path.isfile(idx_path):
        raise FileNotFoundError(f"聚类树目录缺少 item_index.jsonl: {idx_path}")
    items = []
    seen_seqs = set()
    raw_rows = []
    with open(idx_path, encoding="utf-8") as fh:
        for i, line in enumerate(fh, 1):
            if not line.strip():
                continue
            r = json.loads(line)
            it = _normalize_index_row(r, i)
            if not it["trace_id"] or not it["path"]:
                continue
            raw_rows.append(it)
    next_seq = max((it["seq"] for it in raw_rows), default=0) + 1
    for it in raw_rows:
        if it["seq"] in seen_seqs:
            it["seq"] = next_seq
            next_seq += 1
        seen_seqs.add(it["seq"])
        items.append(it)
    return items


def _load_unfit_candidates(tree_dir: str, consumed_ids: set[str]) -> list[dict[str, Any]]:
    src = os.path.join(tree_dir, "l4_unfit_candidates.jsonl")
    if not os.path.isfile(src):
        return []
    by_key: dict[str, dict[str, Any]] = {}
    with open(src, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            key_raw = rec.get("seq") if rec.get("seq") is not None else rec.get("problem_id")
            if key_raw is None:
                continue
            key = str(key_raw)
            if key in consumed_ids:
                continue
            by_key[key] = rec
    return list(by_key.values())


def _load_evolve_state(tree_dir: str) -> dict[str, Any]:
    raw = jload(os.path.join(tree_dir, "l4_evolve_state.json"), {}) or {}
    if not isinstance(raw, dict):
        raw = {}
    raw.setdefault("cooldowns", {})
    raw.setdefault("consumed_unfit_pids", [])
    raw.setdefault("history", [])
    raw.setdefault("last_auto_evolve_day", "")
    return raw


def _snapshot_l4_file(tree_dir: str) -> None:
    l4_path = os.path.join(tree_dir, "taxonomy", "l4_nodes.json")
    if not os.path.isfile(l4_path):
        return
    snap_dir = os.path.join(tree_dir, "taxonomy", "snapshots")
    os.makedirs(snap_dir, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    snap = os.path.join(snap_dir, f"l4_nodes_{ts}_{int(time.time() * 1000) % 1000:03d}_before.json")
    shutil.copy2(l4_path, snap)


def _save_state_atomic(tree_dir: str, state: dict[str, Any]) -> None:
    jdump(state, os.path.join(tree_dir, "l4_evolve_state.json"))


def _judge_batches_concurrent(
    client: ResponsesClient,
    leaf: str,
    subs: list[str],
    table: str,
    rows: list[dict[str, Any]],
    concurrency: int,
    logger,
) -> list[dict[str, Any]]:
    batches = [rows[i : i + 60] for i in range(0, len(rows), 60)]
    if not batches:
        return []
    out: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        futs = {pool.submit(_judge_slice, client, leaf, subs, table, part, logger): part for part in batches}
        for f in concurrent.futures.as_completed(futs):
            part = futs[f]
            try:
                out.extend(f.result())
            except Exception as exc:  # noqa: BLE001
                logger(f"  WARN [evolve-l4] {leaf} ({len(part)} 条) 归类失败，保留原路径: {exc}")
    return out


def evolve_l4_tree(
    tree_dir: str,
    api_config: Any = None,
    *,
    mode: str = "auto",
    only_leaves: list[str] | None = None,
    propose_only: bool = False,
    dry_run: bool = False,
    max_splits: int | None = None,
    min_leaf_size: int | None = None,
    concurrency: int = 4,
    thresholds: dict[str, Any] | None = None,
    sessions_all: int = 0,
    font_path: str = "",
    logger=None,
    client: ResponsesClient | None = None,
    judge_fn=None,
) -> dict[str, Any]:
    """对既有独立聚类树执行动态 L4 演化（先 extend 再 split，四道门禁后原子发布）。"""
    t0 = time.time()
    log = logger or (lambda msg: print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True))
    tdir = os.path.abspath(os.path.expanduser(tree_dir))

    cfg = default_thresholds()
    if thresholds:
        cfg.update(thresholds)
    if max_splits is not None:
        cfg["max_splits_per_run"] = max(0, int(max_splits))
    if min_leaf_size is not None:
        cfg["min_split_size"] = max(1, int(min_leaf_size))

    now_dt = _now_dt()
    items = _load_tree_items(tdir)

    tmp_ro = tempfile.mkdtemp(prefix=".cluster_evolve_ro_")
    try:
        tax = TaxonomyStore.initialize(target_tax_dir=tmp_ro, existing_tree_dir=tdir)
    finally:
        shutil.rmtree(tmp_ro, ignore_errors=True)

    inv_nodes = tax.node_map()
    l4_nodes = dict(tax.l4_nodes)
    state = _load_evolve_state(tdir)
    only_set = set(only_leaves or [])

    by_parent: dict[str, dict[str, dict[str, Any]]] = collections.defaultdict(dict)
    for code, meta in l4_nodes.items():
        if code.count(".") == 3:
            by_parent[code.rsplit(".", 1)[0]][code] = meta

    l3_counts: collections.Counter[str] = collections.Counter()
    items_by_l3: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    items_by_l4: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for it in items:
        p = it["path"]
        l3 = ".".join(p.split(".")[:3]) if p.count(".") >= 2 else p
        if l3 in inv_nodes:
            l3_counts[l3] += 1
            items_by_l3[l3].append(it)
        if p.count(".") == 3:
            items_by_l4[p].append(it)

    consumed_ids = {str(x) for x in (state.get("consumed_unfit_pids") or [])}
    unfit_all = _load_unfit_candidates(tdir, consumed_ids)
    unfit_by_leaf: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for rec in unfit_all:
        lf = str(rec.get("leaf") or "").strip()
        if lf:
            unfit_by_leaf[lf].append(rec)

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
        "status": "ok",
        "at": now_dt.isoformat(timespec="seconds"),
        "tree_dir": tdir,
        "dry_run": dry_run,
        "propose_only": propose_only,
        "active_parents": len(active_parents),
        "max_parents": cfg["max_parents"],
        "extend_eligible": [lf for lf, _ in extend_candidates],
        "split_eligible": [{"leaf": lf, "count": cnt} for lf, cnt in split_candidates[:10]],
        "accepted": [],
        "rejected": [],
        "l4_updated": 0,
        "elapsed_sec": 0.0,
    }

    if dry_run or (not extend_candidates and not split_candidates):
        log(
            f"[evolve-l4] active_parents={len(active_parents)}/{cfg['max_parents']} "
            f"extend_eligible={summary['extend_eligible']} split_eligible={len(split_candidates)}"
        )
        summary["status"] = "dry_run" if dry_run else "noop"
        summary["elapsed_sec"] = round(time.time() - t0, 2)
        return summary

    if client is None:
        api_cfg = _resolve_api_config(api_config, tdir)
        client = ResponsesClient(api_cfg, logger=log)
        client.check_ready()

    new_dynamic: dict[str, dict[str, Any]] = {}
    added_splits: list[str] = []
    extended_unfit: list[tuple[str, list[dict[str, Any]]]] = []
    evo_events: list[dict[str, Any]] = []

    # ---- 场景 B：已有 L4 父叶扩类
    for lf, urows in extend_candidates:
        existing = by_parent[lf]
        sib_l3 = [n for n in inv_nodes.values() if n["l1"] == lf.split(".")[0] and n["id"] != lf]
        max_idx = max((int(k.rsplit(".", 1)[-1]) for k in existing if k.rsplit(".", 1)[-1].isdigit()), default=len(existing))
        next_idx = max_idx + 1
        prompt = _build_extend_induct_prompt(lf, inv_nodes[lf], existing, next_idx, urows, sibling_l3_nodes=sib_l3)
        try:
            plan = extract_json_object(client.complete_text(prompt))
        except Exception:
            plan = {}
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

        ctrl_rows = []
        for cid in sorted(existing):
            ctrl_rows.extend(sorted(items_by_l4.get(cid) or [], key=lambda x: -x["seq"])[:10])
        ctrl_rows = ctrl_rows[:20]

        ok_trial, msg_trial, trial_info = verify_trial_extend(
            client, lf, existing, cand_nodes, urows, ctrl_rows, log, judge_fn=judge_fn
        )
        if not ok_trial:
            _set_cooldown(state, f"extend:{lf}", cfg["cooldown_days"], f"trial:{msg_trial}", now_dt)
            summary["rejected"].append({"mode": "extend", "leaf": lf, "reason": msg_trial})
            continue

        for cid, cmeta in cand_nodes.items():
            new_dynamic[cid] = {
                **cmeta,
                "dynamic": True,
                "origin": "extend",
                "created_at": now_dt.isoformat(timespec="seconds"),
            }
        extended_unfit.append((lf, urows))
        summary["accepted"].append({"mode": "extend", "leaf": lf, "added": sorted(cand_nodes), "trial": trial_info})
        evo_events.append({"at": now_dt.isoformat(timespec="seconds"), "type": "l4_extend", "leaf": lf, "added": sorted(cand_nodes)})
        log(f"  + [evolve-l4][extend] {lf} 新增子类 {sorted(cand_nodes)} trial={trial_info}")

    # ---- 场景 A：尚未下钻的大 L3 叶子新拆
    accepted_splits = 0
    tried_splits = 0
    max_attempts = max(cfg["max_splits_per_run"] * 2, cfg["max_splits_per_run"])
    for lf, cnt in split_candidates:
        if accepted_splits >= cfg["max_splits_per_run"] or tried_splits >= max_attempts:
            break
        if len(active_parents) + accepted_splits >= cfg["max_parents"]:
            break
        tried_splits += 1
        samples = sorted(items_by_l3[lf], key=lambda x: -x["seq"])[:120]
        if len(samples) < 20:
            summary["rejected"].append({"mode": "split", "leaf": lf, "reason": f"样本拉取不足({len(samples)})"})
            continue
        sib_l3 = [n for n in inv_nodes.values() if n["l1"] == lf.split(".")[0] and n["id"] != lf]
        prompt = _build_split_induct_prompt(lf, inv_nodes[lf], samples, total_count=cnt, sibling_l3_nodes=sib_l3)
        try:
            plan = extract_json_object(client.complete_text(prompt))
        except Exception:
            plan = {}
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
            client, lf, cand_nodes, samples, log, max_trial_edge=cfg["max_trial_edge"], judge_fn=judge_fn
        )
        if not ok_trial:
            _set_cooldown(state, f"split:{lf}", cfg["cooldown_days"], f"trial:{msg_trial}", now_dt)
            summary["rejected"].append({"mode": "split", "leaf": lf, "reason": msg_trial})
            continue

        for cid, cmeta in cand_nodes.items():
            new_dynamic[cid] = {
                **cmeta,
                "dynamic": True,
                "origin": "split",
                "created_at": now_dt.isoformat(timespec="seconds"),
            }
        accepted_splits += 1
        added_splits.append(lf)
        summary["accepted"].append({"mode": "split", "leaf": lf, "count": cnt, "added": sorted(cand_nodes), "trial": trial_info})
        evo_events.append({"at": now_dt.isoformat(timespec="seconds"), "type": "l4_split", "leaf": lf, "added": sorted(cand_nodes)})
        log(f"  + [evolve-l4][split] {lf} (cnt={cnt}) 新拆子类 {sorted(cand_nodes)} trial={trial_info}")

    if propose_only:
        summary["elapsed_sec"] = round(time.time() - t0, 2)
        return summary

    out_parent = os.path.dirname(tdir) or "."
    lock_file = os.path.join(out_parent, f".cluster_{os.path.basename(tdir)}.lock")
    with _file_lock(lock_file):
        state["last_auto_evolve_day"] = now_dt.strftime("%Y-%m-%d")
        if not new_dynamic:
            _save_state_atomic(tdir, state)
            summary["elapsed_sec"] = round(time.time() - t0, 2)
            return summary

        _snapshot_l4_file(tdir)
        staging_dir = tempfile.mkdtemp(prefix=f".cluster_evolve_{os.path.basename(tdir)}_", dir=out_parent)
        try:
            stage_tax_dir = os.path.join(staging_dir, "taxonomy")
            tax_stage = TaxonomyStore.initialize(target_tax_dir=stage_tax_dir, existing_tree_dir=tdir)
            for cid, cmeta in new_dynamic.items():
                if cid not in tax_stage.l4_nodes:
                    tax_stage.l4_nodes[cid] = cmeta
            tax_stage.save_all()

            items_latest = _load_tree_items(tdir)
            items_by_seq = {it["seq"]: it for it in items_latest}
            assignments = {it["seq"]: (it["path"], it["edge"]) for it in items_latest}
            l4_updated = 0

            # 场景 B：立即重钻累计 unfit 样本
            for lf, urows in extended_unfit:
                subs, table = _subs_table(lf, tax_stage.l4_nodes)
                rows_in = []
                for r in urows:
                    seq_raw = r.get("seq") if r.get("seq") is not None else r.get("problem_id")
                    try:
                        seq_val = int(seq_raw)
                    except (TypeError, ValueError):
                        continue
                    if seq_val in items_by_seq:
                        rows_in.append(items_by_seq[seq_val])
                    consumed_ids.add(str(seq_raw))
                if rows_in and len(subs) >= 2:
                    jout = _judge_batches_concurrent(client, lf, subs, table, rows_in, concurrency, log)
                    for r in jout:
                        seq_val = int(r["seq"])
                        if seq_val in assignments:
                            _old_p, old_e = assignments[seq_val]
                            assignments[seq_val] = (r["path"], bool(r.get("edge")) or bool(r.get("unfit")) or old_e)
                            l4_updated += 1

            # 场景 A：限量回补新拆大叶
            for lf in added_splits:
                subs, table = _subs_table(lf, tax_stage.l4_nodes)
                if len(subs) < 2:
                    continue
                target_rows = sorted(
                    [it for it in items_latest if it["path"] == lf],
                    key=lambda x: -x["seq"],
                )[: cfg["new_split_backfill"]]
                if target_rows:
                    jout = _judge_batches_concurrent(client, lf, subs, table, target_rows, concurrency, log)
                    for r in jout:
                        seq_val = int(r["seq"])
                        if seq_val in assignments:
                            _old_p, old_e = assignments[seq_val]
                            assignments[seq_val] = (r["path"], bool(r.get("edge")) or bool(r.get("unfit")) or old_e)
                            l4_updated += 1

            for aux in ("taxonomy_evolution.jsonl", "prune.jsonl", "l4_unfit_candidates.jsonl"):
                ap = os.path.join(tdir, aux)
                if os.path.isfile(ap):
                    shutil.copy2(ap, os.path.join(staging_dir, aux))

            evo_path = os.path.join(staging_dir, "taxonomy_evolution.jsonl")
            with open(evo_path, "a", encoding="utf-8") as fh:
                for ev in evo_events:
                    fh.write(json.dumps(ev, ensure_ascii=False) + "\n")

            state["consumed_unfit_pids"] = sorted(consumed_ids)[-50000:]
            state.setdefault("history", []).append(summary)
            state["history"] = state["history"][-100:]
            jdump(state, os.path.join(staging_dir, "l4_evolve_state.json"))

            ver = aggregate_and_deliver(
                items_list=items_latest,
                assignments=assignments,
                tax=tax_stage,
                out_dir=staging_dir,
                version=__version__,
                sessions_all=sessions_all,
                font_path=font_path,
            )
            _atomic_publish_staging(staging_dir, stage_tax_dir, tdir)
            summary["l4_updated"] = l4_updated
            summary["verify"] = ver
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

    summary["elapsed_sec"] = round(time.time() - t0, 2)
    return summary


def rollback_l4_tree(
    tree_dir: str,
    target_id: str,
    *,
    sessions_all: int = 0,
    font_path: str = "",
    logger=None,
) -> dict[str, Any]:
    """回滚独立聚类树中的动态 L4 子类（绝不删静态基线），并将受影响条目降回 3 段父叶后零 API 重聚合。"""
    t0 = time.time()
    log = logger or (lambda msg: print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True))
    tdir = os.path.abspath(os.path.expanduser(tree_dir))
    target = (target_id or "").strip()
    if not target:
        raise ValueError("target_id 不能为空")

    out_parent = os.path.dirname(tdir) or "."
    lock_file = os.path.join(out_parent, f".cluster_{os.path.basename(tdir)}.lock")
    with _file_lock(lock_file):
        items = _load_tree_items(tdir)
        l4_path = os.path.join(tdir, "taxonomy", "l4_nodes.json")
        current_l4 = jload(l4_path, {}) or {}
        prefix = target + "."
        removed = sorted(
            k for k, v in current_l4.items()
            if isinstance(v, dict) and v.get("dynamic") and (k == target or k.startswith(prefix))
        )
        if not removed:
            return {
                "status": "noop",
                "tree_dir": tdir,
                "target": target,
                "removed": [],
                "downgraded_items": 0,
                "elapsed_sec": round(time.time() - t0, 2),
            }

        _snapshot_l4_file(tdir)
        removed_set = set(removed)
        staging_dir = tempfile.mkdtemp(prefix=f".cluster_rollback_{os.path.basename(tdir)}_", dir=out_parent)
        try:
            stage_tax_dir = os.path.join(staging_dir, "taxonomy")
            tax_stage = TaxonomyStore.initialize(target_tax_dir=stage_tax_dir, existing_tree_dir=tdir)
            for k in removed:
                tax_stage.l4_nodes.pop(k, None)
            tax_stage.save_all()

            assignments = {}
            downgraded = 0
            for it in items:
                p = it["path"]
                if p in removed_set:
                    p = ".".join(p.split(".")[:3])
                    downgraded += 1
                assignments[it["seq"]] = (p, it["edge"])

            for aux in ("taxonomy_evolution.jsonl", "prune.jsonl", "l4_unfit_candidates.jsonl", "l4_evolve_state.json"):
                ap = os.path.join(tdir, aux)
                if os.path.isfile(ap):
                    shutil.copy2(ap, os.path.join(staging_dir, aux))

            evo_path = os.path.join(staging_dir, "taxonomy_evolution.jsonl")
            with open(evo_path, "a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {"at": _now_dt().isoformat(timespec="seconds"), "type": "l4_rollback", "target": target, "removed": removed},
                        ensure_ascii=False,
                    )
                    + "\n"
                )

            ver = aggregate_and_deliver(
                items_list=items,
                assignments=assignments,
                tax=tax_stage,
                out_dir=staging_dir,
                version=__version__,
                sessions_all=sessions_all,
                font_path=font_path,
            )
            _atomic_publish_staging(staging_dir, stage_tax_dir, tdir)
            log(f"L4 回滚完成：移除 {len(removed)} 个动态子类，降回 3 段父叶 {downgraded} 条 | verify err={ver['errors']}")
            return {
                "status": "ok",
                "tree_dir": tdir,
                "target": target,
                "removed": removed,
                "downgraded_items": downgraded,
                "verify": ver,
                "elapsed_sec": round(time.time() - t0, 2),
            }
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)
