#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发现问财通道要聚类的树（仅文件模式，供 bin/run_trees.sh 与 channel_daemon.sh wencai 使用）。

注：AIME 渠道已全面切换至 PG 16 + Data Core HTTP 原生模式（python3 bin/pg_cluster.py），
不再走本脚本的文件目录发现与软链拼树。

用法：
  python3 bin/discover_trees.py --channel wencai --wencai-root <.../0_wencai/eval_output>

输出 TSV（一行一棵树，字段用 TAB 分隔，调用方别用空格切）：
  tree  channel  src  deliver  src_root

树名规则：
  问财  wencai_<model>（a_fast → wencai_a_fast；aa-fast-base-search → wencai_aa-fast-base-search）
"""
import argparse, glob, os, sys

# 这些目录不是「模型目录」，扫到就跳过：评测流水线自己的状态目录、历史归档、以及聚类产物本身
SKIP = {'.runs', '.delivery', '.archive', '.git', '.staging', 'cluster',
        'comparison', 'criteria', 'logs', '__pycache__'}


def attribution_files(d):
    return sorted(glob.glob(os.path.join(d, '*attribution*.jsonl')))


def models_in(group):
    """group 下直接含 attribution 的子目录就是模型目录。"""
    out = []
    try:
        names = sorted(os.listdir(group))
    except OSError:
        return out
    for name in names:
        if name.startswith('.') or name in SKIP:
            continue
        d = os.path.join(group, name)
        if os.path.isdir(d) and attribution_files(d):
            out.append((name, d))
    return out


def wencai_groups(root):
    """问财的「组」可能是一层（0_daily_eval）也可能是两层（1_task_eval/0_search_eval）。"""
    groups = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return groups
    for name in names:
        if name.startswith('.') or name in SKIP:
            continue
        d = os.path.join(root, name)
        if not os.path.isdir(d):
            continue
        # 先当一层组
        if models_in(d):
            groups.append(d)
            continue
        # 再往下探一层
        try:
            subs = sorted(os.listdir(d))
        except OSError:
            continue
        for s in subs:
            if s.startswith('.') or s in SKIP:
                continue
            sd = os.path.join(d, s)
            if os.path.isdir(sd) and models_in(sd):
                groups.append(sd)
    return groups


def discover(wencai_root):
    rows = []
    if wencai_root:
        for group in wencai_groups(wencai_root):
            for model, src in models_in(group):
                rows.append((f'wencai_{model}', 'wencai', src,
                             os.path.join(group, 'cluster', model), group))
    # 同名树会让 runs/<树> 互相覆盖，宁可报错也不要悄悄少跑一棵
    dup = {r[0] for r in rows if [x[0] for x in rows].count(r[0]) > 1}
    if dup:
        sys.exit(f'树名重复，请先改名：{", ".join(sorted(dup))}')
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--channel', default='wencai', choices=['auto', 'wencai', 'aime'])
    ap.add_argument('--wencai-root', default='', help='<...>/0_wencai/eval_output')
    a = ap.parse_args()
    if a.channel == 'aime':
        sys.exit('AIME 渠道已切换至 PG 16 + Data Core HTTP 原生模式，请使用：python3 bin/pg_cluster.py incremental')
    if not a.wencai_root:
        sys.exit('缺少 --wencai-root')
    rows = discover(a.wencai_root)
    for r in rows:
        print('\t'.join(r))
    if not rows:
        print('# 未发现任何问财树', file=sys.stderr)
    return 0 if rows else 3


if __name__ == '__main__':
    sys.exit(main())
