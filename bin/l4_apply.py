#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对已达 L4 准入（≥300 条）的叶子做下钻归类。

流程：读 run 的 items + 现有 assign（3 段 path）→ 挑出命中目标叶子的条目 →
按 prompts/03_l4_assign.md 的子类清单分批送网关 → 写 assign/zz_l4.out.jsonl
（4 段 path，aggregate 按文件名排序、后写覆盖先写，因此只覆盖这些条目，其余不动）。

子类来源：taxonomy/l4_nodes.json（唯一合法来源，脚本不许自造 id）。

用法：
  python3 bin/l4_apply.py --run runs/aime_fast/run_merged \
      --leaves S1.M2.1,S3.M3.2 --concurrency 16 [--size 60] [--dry]
"""
import argparse, concurrent.futures, glob, json, os, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'bin'))
import classify as CL  # noqa: E402  复用网关调用与并发逻辑
import l4_registry  # noqa: E402  加载静态+动态 L4 子类


def iter_jsonl(p):
    with open(p, encoding='utf-8') as fh:
        for l in fh:
            if l.strip():
                yield json.loads(l)


def load_assign(run):
    a = {}
    for f in sorted(glob.glob(os.path.join(run, 'assign', '*.out.jsonl'))):
        for r in iter_jsonl(f):
            a[r['seq']] = r['path']
    return a


def plan_text(leaf, l4):
    subs = sorted([k for k in l4 if k.startswith(leaf + '.')])
    lines = []
    for sid in subs:
        n = l4[sid]
        lines.append(f"| `{sid}` | {n['name']} | {n['definition']} | 收：{n['include']} | 不收：{n['exclude']} |")
    return subs, "\n".join(lines)


def build_prompt(leaf, subs_table, rows):
    body = open(os.path.join(ROOT, 'prompts', '03_l4_assign.md'), encoding='utf-8').read()
    body = body.replace('{{LEAF}}', leaf).replace('{{N}}', str(len(rows)))
    payload = {r['seq']: {k: r.get(k, '')[:400] for k in ('component', 'label', 'definition', 'reason')}
               for r in rows}
    return (body + f"\n\n## 本次子类清单（只能从这里选 {leaf}.N）\n\n"
            f"| 类别 | 名称 | 定义 | include | exclude |\n|---|---|---|---|---|\n{subs_table}\n\n"
            f"## 待归类条目（{len(rows)} 条）\n\n```jsonl\n"
            + "\n".join(json.dumps({'seq': s, **v}, ensure_ascii=False) for s, v in payload.items())
            + "\n```\n\n只输出 JSONL，每行 {\"seq\": <int>, \"path\": \"%s.N\", \"edge\": false}。" % leaf)


def judge_chunk(gateways, leaf, subs, rows):
    prompt = build_prompt(leaf, subs[1], rows)
    want = {r['seq'] for r in rows}
    last = None
    for _ in range(2):
        try:
            resp = CL.call(gateways, prompt)
            out = []
            for r in CL.parse_rows(resp):
                if 'seq' not in r or 'path' not in r:
                    continue
                r['path'] = str(r['path']).strip().strip('`')
                if r.get('unfit'):
                    r['edge'] = True
                out.append(r)
            got = {r['seq'] for r in out}
            bad = [r for r in out if r['path'] not in subs[0]]
            if got == want and not bad:
                return out
            last = f'rows {len(out)}/{len(want)}, badpath {len(bad)}'
        except Exception as e:  # noqa: BLE001
            last = str(e)[:120]
    if len(rows) >= 2:
        mid = len(rows) // 2
        print(f'  {leaf}: L4 分片对半拆片 {len(rows)} -> {mid}+{len(rows) - mid} ({last})')
        merged_out, sub_errs = [], []
        for part in (rows[:mid], rows[mid:]):
            try:
                merged_out.extend(judge_chunk(gateways, leaf, subs, part))
            except Exception as err:  # noqa: BLE001
                sub_errs.append(str(err))
                print(f'  FAIL {leaf} ({len(part)} 条): {err}')
        if merged_out:
            return merged_out
        raise RuntimeError(f'{leaf} chunk failed: {"; ".join(sub_errs) or last}')
    raise RuntimeError(f'{leaf} chunk failed: {last}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--run', required=True)
    ap.add_argument('--leaves', required=True)
    ap.add_argument('--concurrency', type=int, default=16)
    ap.add_argument('--size', type=int, default=60)
    ap.add_argument('--min', type=int, default=300, help='叶子最少条数（补跑残留时可调低）')
    ap.add_argument('--force', action='store_true', help='重判已下钻条目（默认保留 zz_l4 里已有的 4 段 path）')
    ap.add_argument('--unfit-log', default='', help='可选：单独记录 unfit=true 候选样本的 JSONL 路径')
    ap.add_argument('--dry', action='store_true')
    a = ap.parse_args()

    l4 = l4_registry.load_effective_l4()
    leaves = [x.strip() for x in a.leaves.split(',') if x.strip()]
    assign = load_assign(a.run)
    # 只把目标叶子的 items 读进内存：全量 42 万条常驻会吃掉数 GB，容器里没必要。
    # --force 时把已下钻的 4 段条目也算进来，重判。
    target_seq = {s for s, p in assign.items()
                  if p in leaves or (a.force and any(p.startswith(x + '.') for x in leaves))}
    items = {r['seq']: r for r in iter_jsonl(os.path.join(a.run, 'items.jsonl'))
             if r['seq'] in target_seq}
    gateways = CL.healthy_gateways()
    if not gateways:
        sys.exit('没有可用网关')

    out_path = os.path.join(a.run, 'assign', 'zz_l4.out.jsonl')
    existing = {}
    if os.path.exists(out_path) and not a.force:
        existing = {r['seq']: r for r in iter_jsonl(out_path)}
    results, jobs = [], []
    for leaf in leaves:
        subs = plan_text(leaf, l4)
        if len(subs[0]) < 2:
            print(f'跳过 {leaf}：l4_nodes.json 里子类不足 2 个')
            continue
        seqs = [s for s, p in assign.items()
                if p == leaf or (a.force and p.startswith(leaf + '.'))]
        if len(seqs) < a.min:
            print(f'跳过 {leaf}：只有 {len(seqs)} 条（未达 L4 准入 {a.min}）')
            continue
        for i in range(0, len(seqs), a.size):
            part = [items[s] for s in seqs[i:i + a.size]]
            jobs.append((leaf, subs, part))
        print(f'  {leaf}: {len(seqs)} 条 -> {len(subs[0])} 个子类，{(len(seqs)+a.size-1)//a.size} 批')

    if a.dry:
        print(f'[dry] 共 {len(jobs)} 批，未调用网关')
        return

    def work(job):
        leaf, subs, rows = job
        return judge_chunk(gateways, leaf, subs, rows)

    with concurrent.futures.ThreadPoolExecutor(max_workers=a.concurrency) as ex:
        futs = {ex.submit(work, j): j for j in jobs}
        done = 0
        for f in concurrent.futures.as_completed(futs):
            leaf, subs, rows = futs[f]
            try:
                results.extend(f.result())
            except Exception as e:  # noqa: BLE001
                print(f'  FAIL {leaf} ({len(rows)} 条): {e}')
            done += 1
            if done % 10 == 0:
                print(f'  进度 {done}/{len(jobs)} 批')

    merged = dict(existing)          # 增量/重跑时保留上一版已下钻的条目，避免 L4 覆盖逐轮衰减
    for r in results:
        merged[r['seq']] = r
    unfit_records = []
    with open(out_path, 'w', encoding='utf-8') as fh:
        for s in sorted(merged):
            r = merged[s]
            rec = {'seq': s, 'path': r['path'], 'edge': bool(r.get('edge') or r.get('unfit'))}
            if r.get('unfit'):
                rec['unfit'] = True
                it = items.get(s) or {}
                if it:
                    unfit_records.append({
                        'problem_id': s,
                        'leaf': '.'.join(r['path'].split('.')[:3]),
                        'assigned_path': r['path'],
                        'component': it.get('component', ''),
                        'label': it.get('label', ''),
                        'definition': it.get('definition', ''),
                        'reason': it.get('reason', ''),
                    })
            fh.write(json.dumps(rec, ensure_ascii=False) + '\n')
    if a.unfit_log and unfit_records:
        l4_registry.append_unfit_candidates(unfit_records, path=a.unfit_log)
    covered = len(merged)
    print(f'写入 {out_path}：{covered} 条覆盖（本轮新判 {len({r["seq"] for r in results})} 条）')


if __name__ == '__main__':
    main()
