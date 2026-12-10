#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Taxonomy consistency check. Exit 1 if any error; warnings never fail.

Usage:
  python3 bin/taxonomy_lint.py [--bundle <delivered dir>] [--json <path>]
"""
import argparse, collections, json, os, re, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OLD_REF = re.compile(r"\b([PQA])\.(M[1-7])\.(\d+)\b")
PATH_REF = re.compile(r"\b(S\d+)\.(M[1-7])\.(\d+)\b")
ANY_REF = re.compile(r"\b(S\d+\.M[1-7]\.\d+(?:\.\d+)?)\b")
VAGUE = ("其他", "杂项", "未知", " miscellaneous", "其它")
IMPERATIVE_PREFIXES = (
    "修正", "修复", "补齐", "补上", "核对", "校验", "校正", "区分", "对齐",
    "加强", "优化", "完善", "避免", "杜绝", "禁止", "收住", "忠实", "改取",
    "确保", "提升", "改善", "规范", "排查",
)


def _bigrams(text: str) -> set[str]:
    clean = "".join(ch for ch in (text or "").lower() if "\u4e00" <= ch <= "\u9fff" or ch.isalnum())
    return {clean[i : i + 2] for i in range(len(clean) - 1)} if len(clean) >= 2 else ({clean} if clean else set())


def _bigram_jaccard(a: str, b: str) -> float:
    ba, bb = _bigrams(a), _bigrams(b)
    return len(ba & bb) / max(1, len(ba | bb)) if (ba and bb) else 0.0


def load(name):
    return json.load(open(os.path.join(ROOT, "taxonomy", name), encoding="utf-8"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle")
    ap.add_argument("--json")
    a = ap.parse_args()

    inv, tags = load("inventory.json"), load("tags.json")
    comp2l1, leaf_tags = load("comp2l1.json"), load("leaf_tags.json")
    disc = load("discriminators.json")
    nodes = inv["nodes"]
    ids = [n["id"] for n in nodes]
    idset = set(ids)
    counts = collections.Counter()
    if a.bundle:
        for line in open(os.path.join(a.bundle, "item_index.jsonl"), encoding="utf-8"):
            if line.strip():
                counts[json.loads(line)["path"]] += 1

    errors, warnings = [], []

    def err(code, msg):
        errors.append({"code": code, "msg": msg})

    def warn(code, msg):
        warnings.append({"code": code, "msg": msg})

    # 1. ids / axes / components
    for x in [i for i, c in collections.Counter(ids).items() if c > 1]:
        err("dup_id", f"重复叶子 id: {x}")
    for n in nodes:
        nid = n["id"]
        if not re.fullmatch(r"S\d+\.M[1-7]\.\d+", nid):
            err("bad_id", f"{nid}: id 不符合 S<段>.M<机制>.<序号>")
            continue
        l1, l2 = nid.split(".")[:2]
        if n.get("l1") != l1 or n.get("l2") != l2:
            err("axis_mismatch", f"{nid}: l1/l2 字段与 id 不一致")
        if l1 not in inv["l1"]:
            err("bad_l1", f"{nid}: 段 {l1} 未定义")
        if l2 not in inv["l2"]:
            err("bad_l2", f"{nid}: 机制 {l2} 未定义")
        if not n.get("components"):
            err("no_component", f"{nid}: components 为空")
        for c in n.get("components", []):
            if c not in comp2l1:
                err("unregistered_component", f"{nid}: component {c!r} 未登记")
            else:
                # v4：一个工具可以跨多个阶段（如 planner-finquery 既出计划也出请求），
                # comp2l1 用 "S1+S2" 表示，叶子只要落在其中之一即合法。
                sts = set(str(comp2l1[c]).split("+"))
                if l1 not in sts:
                    err("component_stage", f"{nid}: component {c!r} 属于 {'+'.join(sorted(sts))}，叶子在 {l1}")
        for k in ("name", "definition", "include", "exclude"):
            if not str(n.get(k, "")).strip():
                err("empty_field", f"{nid}: {k} 为空")
        if any(v in n.get("name", "") for v in VAGUE):
            err("fallback_bucket", f"{nid}: 名称含兜底词「{n['name']}」")
        if re.search(r"[与或]", n.get("name", "")):
            warn("joined_name", f"{nid}: 名称含「与/或」：{n['name']}")
        if len(n.get("name", "")) > 18:
            warn("long_name", f"{nid}: 名称 {len(n['name'])} 字，可能不够具体/过长：{n['name']}")

    # 2. references
    for n in nodes:
        nid = n["id"]
        own = nid.rsplit(".", 1)[0]
        for k in ("definition", "include", "exclude", "plain"):
            text = str(n.get(k, "") or "")
            for pre, m, num in OLD_REF.findall(text):
                err("stale_ref", f"{nid}.{k}: 旧口径引用 {pre}.{m}.{num}")
            for s, m, num in PATH_REF.findall(text):
                ref = f"{s}.{m}.{num}"
                if ref not in idset:
                    err("dangling_ref", f"{nid}.{k}: 引用了不存在的叶子 {ref}")
            if re.search(rf"\b{re.escape(nid)}\b", text):
                err("self_ref", f"{nid}.{k}: 排他项引用了自己")
            if k == "exclude" and "其他" in text:
                err("fallback_exclude", f"{nid}.exclude: 用「其他」当排他项")
    for nid, d in disc.items():
        if nid not in idset:
            err("orphan_disc", f"discriminators 有孤儿条目 {nid}")
        near = d.get("near", "")
        if near and near not in idset:
            err("dangling_near", f"{nid}: 最近邻 {near} 不存在")

    # 3. duplicate names / definitions
    byname = collections.defaultdict(list)
    for n in nodes:
        byname[n["name"].strip()].append(n["id"])
    for name, xs in byname.items():
        if len(xs) > 1:
            err("dup_name", f"叶子同名「{name}」：{xs}")
    for a_ in nodes:
        for b_ in nodes:
            if a_["id"] >= b_["id"]:
                continue
            da = re.sub(r"（本叶仅收.*?）", "", a_.get("definition", ""))
            db = re.sub(r"（本叶仅收.*?）", "", b_.get("definition", ""))
            if da and da == db and a_["l2"] == b_["l2"]:
                warn("dup_definition", f"{a_['id']} 与 {b_['id']} 定义相同（仅组件不同）")

    # 4. tags coverage
    for nid in idset:
        if nid not in leaf_tags:
            err("missing_tags", f"{nid}: leaf_tags 缺条目")
    for nid in leaf_tags:
        if nid not in idset:
            err("orphan_tags", f"leaf_tags 有孤儿条目 {nid}")

    # 4b. 环节 × 机制矩阵：每格要么有叶，要么在 matrix_na.json 登记不适用理由
    try:
        na = load("matrix_na.json")["cells"]
    except FileNotFoundError:
        na = {}
    have = {(n["l1"], n["l2"]) for n in nodes}
    for s_ in [x for x in inv["l1"] if x != "S0"]:
        for m_ in [f"M{i}" for i in range(1, 8)]:
            has, decl = (s_, m_) in have, f"{s_}.{m_}" in na
            if not has and not decl:
                err("matrix_hole", f"{s_}.{m_}: 无叶子且未在 matrix_na.json 登记不适用理由")
            elif has and decl:
                err("matrix_stale_na", f"{s_}.{m_}: 已有叶子但 matrix_na.json 仍登记为不适用")

    # 4c. L4 子类一致性、命名规范与跨 L3 防重叠校验
    try:
        l4_nodes = load("l4_nodes.json")
    except FileNotFoundError:
        l4_nodes = {}
    if isinstance(l4_nodes, dict) and l4_nodes:
        l4_idset = set(l4_nodes)
        all_valid = idset | l4_idset
        nodes_by_id = {n["id"]: n for n in nodes}
        nodes_by_l1 = collections.defaultdict(list)
        for n in nodes:
            nodes_by_l1[n["l1"]].append(n)
        l4_names_by_parent = collections.defaultdict(lambda: collections.defaultdict(list))

        for lid, ln in sorted(l4_nodes.items()):
            if not re.fullmatch(r"S\d+\.M[1-7]\.\d+\.\d+", lid):
                err("l4_bad_id", f"{lid}: L4 id 不符合 S<段>.M<机制>.<序号>.<序号>")
                continue
            parent = lid.rsplit(".", 1)[0]
            if parent not in idset:
                err("l4_orphan_parent", f"{lid}: 父叶 {parent} 不在 inventory.json")
            for k in ("name", "definition", "include", "exclude", "plain"):
                if not str(ln.get(k, "")).strip():
                    err("l4_empty_field", f"{lid}: {k} 为空")
            lname = str(ln.get("name") or "").strip()
            if any(v in lname.lower() or v in lname for v in VAGUE):
                err("l4_fallback_bucket", f"{lid}: 名称含兜底词「{lname}」")
            if lname.startswith(IMPERATIVE_PREFIXES):
                err("l4_imperative_name", f"{lid}: 名称不得以整改祈使动词开头「{lname}」")
            l4_names_by_parent[parent][lname].append(lid)

            for k in ("definition", "include", "exclude", "plain"):
                txt = str(ln.get(k, "") or "")
                for pre, m, num in OLD_REF.findall(txt):
                    err("l4_stale_ref", f"{lid}.{k}: 旧口径引用 {pre}.{m}.{num}")
                for ref in ANY_REF.findall(txt):
                    if ref not in all_valid:
                        err("l4_dangling_ref", f"{lid}.{k}: 引用了不存在的节点 {ref}")
                if re.search(rf"\b{re.escape(lid)}\b", txt):
                    err("l4_self_ref", f"{lid}.{k}: 排他项引用了自己")
                if k == "exclude" and ("其他" in txt or "其它" in txt):
                    err("l4_fallback_exclude", f"{lid}.exclude: 用「其他」当排他项")

            l4_txt = lname + str(ln.get("definition") or "")
            pm = nodes_by_id.get(parent)
            if pm and _bigram_jaccard(l4_txt, pm.get("name", "") + pm.get("definition", "")) >= 0.55:
                err("l4_parent_overlap", f"{lid}: 与父叶 {parent} 语义套壳重叠")
            l1_seg = parent.split(".")[0]
            for sib in nodes_by_l1.get(l1_seg, ()):
                if sib["id"] == parent:
                    continue
                if lname == sib.get("name") or _bigram_jaccard(l4_txt, sib.get("name", "") + sib.get("definition", "")) >= 0.55:
                    err("l4_sibling_l3_overlap", f"{lid}: 侵占同环节兄弟 L3 {sib['id']}（{sib.get('name', '')}）")

        for parent, by_nm in l4_names_by_parent.items():
            for nm, cids in by_nm.items():
                if len(cids) > 1:
                    err("l4_dup_name", f"{parent} 下 L4 同名「{nm}」：{cids}")

    # 5. sample size
    if counts:
        thin = [(n["id"], counts.get(n["id"], 0)) for n in nodes if counts.get(n["id"], 0) < 10]
        for nid, c in thin:
            warn("low_sample", f"{nid}: 仅 {c} 条（<10），不参与排名")
        used = sum(1 for n in nodes if counts.get(n["id"], 0))
        warn("coverage", f"有样本叶子 {used}/{len(nodes)}；样本 {sum(counts.values())} 条")

    out = {"errors": len(errors), "warnings": len(warnings),
           "error_codes": dict(collections.Counter(e["code"] for e in errors)),
           "warning_codes": dict(collections.Counter(w["code"] for w in warnings)),
           "items": errors + warnings}
    if a.json:
        json.dump(out, open(a.json, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"taxonomy: leaves={len(nodes)} l4={len(l4_nodes)} errors={len(errors)} warnings={len(warnings)}")
    if out["error_codes"]:
        print("errors:", json.dumps(out["error_codes"], ensure_ascii=False))
    if out["warning_codes"]:
        print("warnings:", json.dumps(out["warning_codes"], ensure_ascii=False))
    for e in errors[:40]:
        print(f"  E {e['code']}: {e['msg']}")
    for w in warnings[:12]:
        print(f"  W {w['code']}: {w['msg']}")
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
