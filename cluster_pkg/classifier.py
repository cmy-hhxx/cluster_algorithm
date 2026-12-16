# -*- coding: utf-8 -*-
"""并发分片归类器：支持多轮投票、4 段路径收敛、带清单重问（PATH_REPAIR）以及缺叶条目收集。"""
import collections
import concurrent.futures
import json
import os
import re
import threading
import time

from . import qa_guard as QG
from .llm_client import ResponsesClient, parse_jsonl_rows
from .tax_store import TaxonomyStore


class InvalidClassificationError(RuntimeError):
    def __init__(self, msg, unresolved=None, items=None, last_rows=None, repair_info=None):
        super().__init__(msg)
        self.unresolved = unresolved or []
        self.items = items or []
        self.last_rows = last_rows or []
        self.repair_info = repair_info or {}


def _matrix_na_section(na_lines) -> str:
    if not na_lines:
        return ""
    return "\n\n## 本环节不设叶子的机制（严禁自造下列机制，按指引改判）\n" + "\n".join(na_lines)


def _format_item_for_prompt(it, l1: str = "", extra=None) -> str:
    obj = {k: it.get(k, "") for k in ("seq", "component", "label", "definition", "reason")}
    cq = QG.clean_question(it.get("question"), max_chars=250)
    if cq:
        obj["question"] = cq
    if l1 in ("S9", "S11") and it.get("final_answer") is not None:
        ap = QG.make_answer_preview(it.get("final_answer"))
        if ap:
            obj["answer_preview"] = ap
            obj["answer_len"] = len(QG.strip_surrogates(it.get("final_answer")).strip())
    if extra:
        obj.update(extra)
    return json.dumps(obj, ensure_ascii=False)


def _reroute_hint(l1: str) -> str:
    targets = sorted(QG.CAUSAL_CHAIN_STAGES - {l1})
    return (
        f"\n\n## 因果链边界跨段逃生（仅极高置信时使用）\n"
        f"- 仅当你确信该条目的**最早主因**明显落在邻近耦合环节（允许目标仅限：{', '.join(targets)}），而非本环节 `{l1}` 时，"
        f'才可额外附带 `"reroute_stage": "<{"|".join(targets)}>"`（否则不要输出该字段）。\n'
        f"- 即便填写了 `reroute_stage`，仍必须先给出 `{l1}` 内最接近的合法 `path` 作为兜底。"
    )


def build_assign_prompt(l1: str, items, rules: str, inv_md: str, na_lines=None, allow_reroute: bool = False) -> str:
    body = "\n".join(_format_item_for_prompt(it, l1=l1) for it in items)
    na_sec = _matrix_na_section(na_lines)
    reroute_sec = _reroute_hint(l1) if (allow_reroute and l1 in QG.CAUSAL_CHAIN_STAGES) else ""
    return f"""你是归类员。本批共 {len(items)} 条，都已按 component 分到同一个环节；环节不用你判断。

{rules}

## 类别清单（path 必须来自这里）
{inv_md}{na_sec}{reroute_sec}

## 待判定条目（每行一个 JSON）
{body}

## 输出要求
只输出恰好 {len(items)} 行 JSONL，每行一个对象：{{"seq": <原样带回>, "path": "{l1}.M<k>.<j>", "uncertain": <true|false>}}。
- `path` 不可为空字符串，必须逐字来自上面「类别清单」。
- 不要解释、不要代码块、不要额外字段。每条都必须有输出，seq 必须与输入一一对应。"""


def _why_rejected(path: str, mechs):
    mech = path.split(".")[1] if path.count(".") >= 1 else "?"
    if mech not in mechs:
        return f"本环节没有 {mech} 这个机制"
    return f"{mech} 在本环节只有清单里那几个序号"


def build_repair_prompt(l1: str, items, rejected: dict, rules: str, tax: TaxonomyStore, allow_nofit: bool = False) -> str:
    menu, mechs = tax.l1_menu(l1)
    missing = [f"M{i}" for i in range(1, 8) if f"M{i}" not in mechs]
    counts = collections.Counter(rejected.values())
    why = "\n".join(
        f"- `{p}`（{n} 条）：不在清单里，{_why_rejected(p, mechs)}"
        for p, n in counts.most_common()
    )
    na_lines = tax.l1_matrix_na_lines(l1)
    na_block = ("\n" + "\n".join(na_lines)) if na_lines else ""
    body = "\n".join(_format_item_for_prompt(it, l1=l1) for it in items)
    if allow_nofit:
        path_schema = "<上面的 id 或 NONE>"
        none_rule = (
            '- 只有当你确信上表**所有**叶子都会把它归到错误的机制/类别时，才写 `"path": "NONE"` —— '
            "NONE 代表现有分类法缺少这一失效模式，系统将据此自适应建立新叶；若有匹配的既有叶请直接选既有叶。"
        )
    else:
        path_schema = "<上面的 id>"
        none_rule = (
            '- 只有当你确信上表**所有**叶子都会把它归到错误的机制/类别时，才写 `"path": "NONE"` —— '
            "NONE 不是新类别、不会写进树里，它只是「分类法缺这一叶」的信号，我们会据此补叶；能选最接近的就不要写 NONE。"
        )
    return f"""你是归类员，正在复核一批上一轮判定被退回的条目（共 {len(items)} 条）。

{rules}

## 为什么退回
上一轮给出的 path 不在本环节的合法清单里：

{why}

本环节（{l1}）只定义了这些机制：{", ".join(mechs)}。{("没有 " + "、".join(missing) + "。") if missing else ""}{na_block}

## 本环节的合法叶子（path 只能逐字取自这里）
| 类别 | 名称 | 机制 |
|---|---|---|
{chr(10).join(menu)}

## 待复核条目（每行一个 JSON）
{body}

## 输出要求
只输出恰好 {len(items)} 行 JSONL，每行一个对象：{{"seq": <原样带回>, "path": "{path_schema}", "uncertain": <true|false>}}。
- path 必须逐字来自上表，不要自造、不要简写、不要编序号。
- 这批本来就是边界条目，选中后标 `uncertain=true`。
{none_rule}
- 不要解释、不要代码块、不要额外字段。"""


def normalize_rows(rows, valid):
    """Strip stray wrappers/casing on exact valid IDs and collapse 4-segment paths to parent."""
    normalized = 0
    for r in rows:
        raw = str(r.get("path", "")).strip().strip("`")
        cand = raw.strip("%`'\" \t\r\n").upper()
        p = raw
        if cand in valid:
            if cand != raw:
                normalized += 1
            p = cand
        elif cand.count(".") == 3:
            parent = cand.rsplit(".", 1)[0]
            if parent in valid:
                p = parent
                normalized += 1
        r["path"] = p
    return normalized


def is_valid_batch(rows, items, l1: str, valid) -> bool:
    want = {it["seq"] for it in items}
    got = [r.get("seq") for r in rows]
    if len(got) != len(want) or set(got) != want or len(set(got)) != len(got):
        return False
    pat = re.compile(rf"^{re.escape(l1)}\.M[1-7]\.\d+$")
    for r in rows:
        p = str(r.get("path", ""))
        if not pat.fullmatch(p) or p not in valid:
            return False
    return True


class BatchClassifier:
    def __init__(
        self,
        client: ResponsesClient,
        tax: TaxonomyStore,
        params,
        allow_nofit: bool,
        logger,
        unresolved_dir: str = "",
    ):
        self.client = client
        self.tax = tax
        self.params = params
        self.allow_nofit = allow_nofit
        self.log = logger
        self.unresolved_dir = unresolved_dir
        self._lock = threading.Lock()
        self.stats = collections.Counter()

    def _write_unresolved(self, chunk_id: str, err: InvalidClassificationError) -> str:
        if not self.unresolved_dir:
            return ""
        os.makedirs(self.unresolved_dir, exist_ok=True)
        got = {str(r.get("seq")): str(r.get("path", "")) for r in err.last_rows}
        recs = [
            {
                "chunk": chunk_id,
                "seq": it["seq"],
                "component": it.get("component", ""),
                "label": it.get("label", ""),
                "model_path": err.repair_info.get(str(it["seq"]), {}).get(
                    "rejected", got.get(str(it["seq"]), "")
                ),
                "repair": err.repair_info.get(str(it["seq"]), {}).get("outcome", "not-tried"),
                "error": str(err),
            }
            for it in err.items
        ]
        dst = os.path.join(self.unresolved_dir, f"unresolved_{chunk_id}.json")
        with open(dst, "w", encoding="utf-8") as fh:
            json.dump(recs, fh, ensure_ascii=False, indent=1)
        self.log(f"  {chunk_id}: 非法叶子 -> {dst}（{len(recs)} 行，需补叶/补判据）")
        return dst

    def _repair_once(self, l1: str, chunk_id: str, items, last_rows, rules: str, valid):
        """返回 (resolved_rows, nofit_records, ok_all_accounted, repair_info)。"""
        row_by_seq = {r.get("seq"): r for r in last_rows if "seq" in r}
        by_seq = {seq: str(r.get("path", "")) for seq, r in row_by_seq.items()}
        bad_items = [it for it in items if by_seq.get(it["seq"], "") not in valid]
        if not bad_items:
            return None, [], False, {}
        rejected = {it["seq"]: by_seq.get(it["seq"], "") for it in bad_items}
        prompt = build_repair_prompt(l1, bad_items, rejected, rules, self.tax, allow_nofit=self.allow_nofit)
        try:
            rows = parse_jsonl_rows(self.client.complete_text(prompt))
            with self._lock:
                self.stats["normalized"] += normalize_rows(rows, valid)
        except Exception as e:
            self.log(f"  {chunk_id}: 重问调用失败 ({e})")
            return None, [], False, {}

        want = {it["seq"] for it in bad_items}
        got = [r.get("seq") for r in rows]
        if len(rows) != len(bad_items) or set(got) != want or len(set(got)) != len(got):
            return None, [], False, {}

        item_by_seq = {it["seq"]: it for it in bad_items}
        fixed, nofit, repair_info = [], [], {}
        for r in rows:
            seq = r["seq"]
            p = str(r.get("path", "")).strip().strip("`").strip()
            if p.upper() == "NONE":
                nofit.append({
                    "item": item_by_seq[seq],
                    "rejected_path": rejected.get(seq, ""),
                    "reason": "repair_none",
                })
                repair_info[str(seq)] = {"rejected": rejected.get(seq, ""), "outcome": "none"}
            elif p in valid:
                r["path"] = p
                r["uncertain"] = True
                r["_repaired"] = True
                fixed.append(r)
                repair_info[str(seq)] = {"rejected": rejected.get(seq, ""), "outcome": "repaired", "chosen": p}
            elif self.allow_nofit:
                nofit.append({
                    "item": item_by_seq[seq],
                    "rejected_path": p or rejected.get(seq, ""),
                    "reason": "repair_unmapped_path",
                })
                repair_info[str(seq)] = {"rejected": p or rejected.get(seq, ""), "outcome": "invalid"}
            else:
                return None, [], False, {}

        with self._lock:
            self.stats["repaired"] += len(fixed)
            self.stats["nofit"] += len(nofit)

        keep = [
            {
                "seq": it["seq"],
                "path": by_seq[it["seq"]],
                "uncertain": bool(row_by_seq[it["seq"]].get("uncertain", row_by_seq[it["seq"]].get("edge", False))),
            }
            for it in items
            if it["seq"] not in want and by_seq.get(it["seq"]) in valid
        ]
        return keep + fixed, nofit, True, repair_info

    def _classify_slice(self, l1: str, chunk_id: str, items, rules: str, inv_md: str, valid, depth: int = 0, allow_reroute: bool = False):
        """返回 (assigned_rows, nofit_records)。"""
        prompt = build_assign_prompt(
            l1, items, rules, inv_md,
            na_lines=self.tax.l1_matrix_na_lines(l1),
            allow_reroute=allow_reroute,
        )
        last_err, last_rows, had_invalid = None, [], False
        for attempt in range(self.params.retries):
            try:
                rows = parse_jsonl_rows(self.client.complete_text(prompt))
                with self._lock:
                    self.stats["normalized"] += normalize_rows(rows, valid)
                if is_valid_batch(rows, items, l1, valid):
                    return rows, []
                had_invalid, last_rows = True, rows
                bad = [str(r.get("path")) for r in rows if str(r.get("path")) not in valid][:3]
                last_err = f"非法或缺失输出 ({len(rows)}/{len(items)} 行, 越界路径 {bad})"
                self.log(f"  {chunk_id}: 第 {attempt + 1} 次尝试 {last_err}")
            except Exception as e:
                last_err = str(e)
            if attempt + 1 < self.params.retries:
                time.sleep(1 + attempt * 2)

        if had_invalid and self.params.path_repair:
            resolved, nofit, ok, repair_info = self._repair_once(l1, chunk_id, items, last_rows, rules, valid)
            if ok:
                if nofit and not self.allow_nofit:
                    raise InvalidClassificationError(
                        f"{chunk_id}: 存在 {len(nofit)} 条无匹配叶子条目（adaptive.auto_leaf 未开启）",
                        unresolved=nofit,
                        items=items,
                        last_rows=last_rows,
                        repair_info=repair_info,
                    )
                return resolved, nofit

        if depth < 2 and len(items) >= 20:
            mid = len(items) // 2
            self.log(f"  {chunk_id}: 对半拆片 {len(items)} -> {mid}+{len(items) - mid}")
            r1, n1 = self._classify_slice(l1, chunk_id, items[:mid], rules, inv_md, valid, depth + 1, allow_reroute=allow_reroute)
            r2, n2 = self._classify_slice(l1, chunk_id, items[mid:], rules, inv_md, valid, depth + 1, allow_reroute=allow_reroute)
            return r1 + r2, n1 + n2

        # 若开启自适应建叶且只有部分行是越界路径（模型坚持索要新叶），保留合法行并把越界行转入建叶池
        if had_invalid and self.allow_nofit and last_rows:
            row_by_seq = {r.get("seq"): r for r in last_rows if "seq" in r}
            keep, nofit = [], []
            for it in items:
                r_prev = row_by_seq.get(it["seq"]) or {}
                p = str(r_prev.get("path", ""))
                if p in valid:
                    keep.append({
                        "seq": it["seq"],
                        "path": p,
                        "uncertain": bool(r_prev.get("uncertain", r_prev.get("edge", False))),
                    })
                else:
                    nofit.append({"item": it, "rejected_path": p, "reason": "persistent_invalid_path"})
            with self._lock:
                self.stats["nofit"] += len(nofit)
            return keep, nofit

        if had_invalid:
            raise InvalidClassificationError(
                f"{chunk_id}: 归类失败 ({last_err})",
                items=items,
                last_rows=last_rows,
            )
        raise RuntimeError(f"{chunk_id}: 归类失败 ({last_err})")

    def _arbitrate_uncertain(self, l1: str, chunk_id: str, unc_items, first_paths, rules: str, inv_md: str, valid):
        out = {}
        na_sec = _matrix_na_section(self.tax.l1_matrix_na_lines(l1))
        for i in range(0, len(unc_items), 20):
            batch = unc_items[i : i + 20]
            body = "\n".join(
                _format_item_for_prompt(it, l1=l1, extra={"prev_path": first_paths.get(it["seq"], "")})
                for it in batch
            )
            prompt = f"""你是资深复核归类员。以下 {len(batch)} 条在首轮判为边界不清（uncertain=true），请结合 `question`、`definition`、`reason` 与 `prev_path` 做精准仲裁。

{rules}

## 类别清单（path 必须来自这里）
{inv_md}{na_sec}

## 待仲裁条目（每行一个 JSON）
{body}

## 输出要求
只输出恰好 {len(batch)} 行 JSONL，每行一个对象：{{"seq": <原样带回>, "path": "{l1}.M<k>.<j>", "uncertain": <true|false>}}。
- `path` 不可为空字符串，必须逐字来自上面「类别清单」。
- 若仲裁后已有明确依据，将 `uncertain` 改为 `false`；若仍属真模糊边界则保持 `true`。
- 不要解释、不要代码块、不要额外字段。"""
            try:
                rows = parse_jsonl_rows(self.client.complete_text(prompt))
                with self._lock:
                    self.stats["normalized"] += normalize_rows(rows, valid)
                if is_valid_batch(rows, batch, l1, valid):
                    for r in rows:
                        out[r["seq"]] = r
            except Exception as e:
                self.log(f"  {chunk_id}: uncertain 二次仲裁跳过本批 ({e})，保留首轮判定")
        return out

    def classify_all(self, todo_items, chunk_size: int):
        """按 L1 分片并发归类，返回 (assignments_dict[seq -> (path, edge)], nofit_by_l1[l1 -> list])。"""
        if not todo_items:
            return {}, {}

        causal_on = bool(getattr(self.params, "causal_reroute", True))
        reroute_max_rate = float(getattr(self.params, "reroute_max_rate", 0.15))
        arb_on = bool(getattr(self.params, "uncertain_arbitrate", False))

        by_l1 = collections.defaultdict(list)
        pre_rerouted = 0
        for it in todo_items:
            l1 = it["stage"]
            if causal_on:
                new_l1, old_l1 = QG.pre_reroute_causal_stage({"l1": l1, **it})
                if old_l1 and new_l1 != l1:
                    it["stage"] = new_l1
                    it["rerouted_from"] = old_l1
                    l1 = new_l1
                    pre_rerouted += 1
            by_l1[l1].append(it)
        if pre_rerouted:
            self.log(f"因果链前置纠偏：{pre_rerouted} 条")

        chunks = []
        for l1 in sorted(by_l1, key=lambda s: int(s[1:]) if s[1:].isdigit() else 99):
            rows = sorted(by_l1[l1], key=lambda x: x["seq"])
            for i in range(0, len(rows), chunk_size):
                cid = f"{l1}_c{i // chunk_size + 1:03d}"
                chunks.append((cid, l1, rows[i: i + chunk_size]))

        self.log(f"待归类 {len(todo_items)} 条 -> {len(chunks)} 个分片（并发 {self.params.concurrency}）")

        assigned = {}
        nofit_by_l1 = collections.defaultdict(list)
        errors = []

        def worker(job):
            cid, l1, part = job
            rules, inv_md, valid = self.tax.load_stage_rules(l1)
            t0 = time.time()
            passes, all_nofit = [], []
            allow_rr = (self.params.consensus == 1 and causal_on and l1 in QG.CAUSAL_CHAIN_STAGES)
            for p_idx in range(self.params.consensus):
                try:
                    rows, nf = self._classify_slice(l1, cid, part, rules, inv_md, valid, allow_reroute=allow_rr)
                except InvalidClassificationError as exc:
                    self._write_unresolved(cid, exc)
                    raise
                passes.append(rows)
                if p_idx == 0:
                    all_nofit = nf
            nofit_seqs = {x["item"]["seq"] for x in all_nofit}
            if len(passes) == 1:
                rows_p1 = [r for r in passes[0] if r["seq"] not in nofit_seqs]
                item_by_seq = {it["seq"]: it for it in part}
                repaired_seqs = {r["seq"] for r in rows_p1 if r.get("_repaired")}
                final_map = {
                    r["seq"]: [r["seq"], r["path"], bool(r.get("uncertain", r.get("edge", False)))]
                    for r in rows_p1
                }
                rerouted_seqs = set()
                if allow_rr:
                    allowed_tgts = QG.CAUSAL_CHAIN_STAGES - {l1}
                    rr_by_tgt = collections.defaultdict(list)
                    for r in rows_p1:
                        tgt = str(r.get("reroute_stage") or "").strip().upper()
                        if tgt in allowed_tgts and r["seq"] in item_by_seq:
                            rr_by_tgt[tgt].append(item_by_seq[r["seq"]])
                    total_rr = sum(len(v) for v in rr_by_tgt.values())
                    if total_rr:
                        if len(part) >= 10 and (total_rr / len(part)) > reroute_max_rate:
                            self.log(f"  {cid}: 跨段逃生触发熔断 ({total_rr}/{len(part)} > {reroute_max_rate:.0%})，保留 {l1}")
                        else:
                            for tgt, sub_items in sorted(rr_by_tgt.items()):
                                try:
                                    t_rules, t_inv, t_valid = self.tax.load_stage_rules(tgt)
                                    rr_rows, rr_nf = self._classify_slice(
                                        tgt, f"{cid}->reroute_{tgt}", sub_items, t_rules, t_inv, t_valid, allow_reroute=False
                                    )
                                    rr_nf_seqs = {x["item"]["seq"] for x in rr_nf}
                                    for rr in rr_rows:
                                        if rr["seq"] not in rr_nf_seqs:
                                            final_map[rr["seq"]] = [
                                                rr["seq"], rr["path"], bool(rr.get("uncertain", rr.get("edge", False)))
                                            ]
                                            rerouted_seqs.add(rr["seq"])
                                    with self._lock:
                                        self.stats["rerouted"] += len(rerouted_seqs)
                                except Exception as e:
                                    self.log(f"  {cid}: 跨段纠偏 {l1}->{tgt} 失败 ({e})，保留首轮判定")

                if arb_on:
                    unc_seqs = [
                        it["seq"] for it in part
                        if it["seq"] in final_map
                        and final_map[it["seq"]][2]
                        and it["seq"] not in repaired_seqs
                        and it["seq"] not in rerouted_seqs
                        and not it.get("rerouted_from")
                    ]
                    if unc_seqs:
                        arb_res = self._arbitrate_uncertain(
                            l1, cid, [item_by_seq[s] for s in unc_seqs],
                            {s: final_map[s][1] for s in unc_seqs}, rules, inv_md, valid
                        )
                        with self._lock:
                            self.stats["arbitrated"] += len(arb_res)
                        for s, ar in arb_res.items():
                            final_map[s][1] = ar["path"]
                            final_map[s][2] = bool(ar.get("uncertain", True))

                out = [tuple(final_map[r["seq"]]) for r in rows_p1]
            else:
                votes = collections.defaultdict(list)
                for rows in passes:
                    for r in rows:
                        if r["seq"] not in nofit_seqs:
                            votes[r["seq"]].append(r["path"])
                out = []
                for seq, paths in votes.items():
                    cnt = collections.Counter(paths)
                    best = max(cnt, key=lambda p: (cnt[p], p == paths[0]))
                    out.append((seq, best, len(cnt) > 1))
            self.log(f"  ✓ {cid}: 归类 {len(out)} 条"
                     + (f"，待建新叶 {len(all_nofit)} 条" if all_nofit else "")
                     + f" ({time.time() - t0:.1f}s)")
            return l1, out, all_nofit

        with concurrent.futures.ThreadPoolExecutor(max_workers=self.params.concurrency) as pool:
            futs = {pool.submit(worker, c): c for c in chunks}
            for f in concurrent.futures.as_completed(futs):
                cid, _l1, _part = futs[f]
                try:
                    l1, out, nf = f.result()
                    for seq, path, edge in out:
                        assigned[seq] = (path, edge)
                    if nf:
                        nofit_by_l1[l1].extend(nf)
                    self.stats["chunks_ok"] += 1
                except Exception as e:
                    errors.append((cid, str(e)))
                    self.stats["chunks_failed"] += 1
                    self.log(f"  ✗ {cid}: 失败 {e}")

        if errors:
            detail = "; ".join(f"{c}: {e}" for c, e in errors[:5])
            raise RuntimeError(f"共 {len(errors)} 个分片归类失败: {detail}")

        return assigned, dict(nofit_by_l1)
