#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L4 静态基线 + 运行态动态子类（l4_dynamic.json）统一注册与回滚层。

设计原则：
1. git 跟踪的 `taxonomy/l4_nodes.json` 为不可变基线，运行态演化产物写到
   `<data_root>/taxonomy_runtime/l4_dynamic.json`（不入 git、deploy 不覆盖）。
2. 所有写入先备份到 `snapshots/`，再经 `.tmp.<pid>` + `os.replace` 原子切换。
3. 收集 L4 热路径轻量级 `unfit` 信号到 `l4_unfit_candidates.jsonl`，零 PG 改表开销。
"""
from __future__ import annotations

import collections
import datetime
import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
_UNFIT_LOG_LOCK = threading.Lock()


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def runtime_dir(data_root: str | os.PathLike[str] | None = None) -> Path:
    """运行态 L4 目录：CLUSTER_L4_RUNTIME_DIR > <data_root>/taxonomy_runtime > runs/taxonomy_runtime。"""
    explicit = os.environ.get("CLUSTER_L4_RUNTIME_DIR", "").strip()
    if explicit:
        return Path(explicit)
    raw_dr = os.fspath(data_root) if data_root is not None else ""
    dr = str(raw_dr).strip() or os.environ.get("AIME_DATA_ROOT", "").strip()
    if dr:
        return Path(dr) / "taxonomy_runtime"
    return Path(ROOT) / "runs" / "taxonomy_runtime"


def dynamic_l4_path(data_root: str | os.PathLike[str] | None = None) -> Path:
    return runtime_dir(data_root) / "l4_dynamic.json"


def unfit_log_path(data_root: str | os.PathLike[str] | None = None) -> Path:
    explicit = os.environ.get("CLUSTER_L4_UNFIT_LOG", "").strip()
    if explicit:
        return Path(explicit)
    return runtime_dir(data_root) / "l4_unfit_candidates.jsonl"


def state_path(data_root: str | os.PathLike[str] | None = None) -> Path:
    return runtime_dir(data_root) / "l4_evolve_state.json"


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def _atomic_write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def load_static_l4(base_dir: str | os.PathLike[str] | None = None) -> dict[str, dict[str, Any]]:
    d = Path(base_dir) if base_dir is not None else Path(ROOT) / "taxonomy"
    raw = _read_json(d / "l4_nodes.json", {})
    return dict(raw) if isinstance(raw, dict) else {}


def load_dynamic_l4(data_root: str | os.PathLike[str] | None = None) -> dict[str, dict[str, Any]]:
    raw = _read_json(dynamic_l4_path(data_root), {})
    if not isinstance(raw, dict):
        return {}
    nodes = raw.get("nodes") if isinstance(raw.get("nodes"), dict) else raw
    out: dict[str, dict[str, Any]] = {}
    for k, v in nodes.items():
        if isinstance(k, str) and k.count(".") == 3 and isinstance(v, dict):
            out[k] = dict(v)
    return out


def load_effective_l4(
    base_dir: str | os.PathLike[str] | None = None,
    data_root: str | os.PathLike[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """合并静态基线与运行态动态 L4（基线不可被动态条目覆盖）。"""
    static = load_static_l4(base_dir=base_dir)
    dynamic = load_dynamic_l4(data_root=data_root)
    merged = dict(static)
    for k, v in dynamic.items():
        if k not in merged:
            merged[k] = dict(v)
    return merged


def effective_l4_leaves(
    base_leaves: list[str] | tuple[str, ...],
    *,
    base_dir: str | os.PathLike[str] | None = None,
    data_root: str | os.PathLike[str] | None = None,
) -> list[str]:
    """合并静态默认 L4 父叶清单与运行态动态开拆出的父叶（要求至少 2 个子类）。"""
    effective = load_effective_l4(base_dir=base_dir, data_root=data_root)
    child_cnt: collections.Counter[str] = collections.Counter()
    for code in effective:
        if code.count(".") == 3:
            child_cnt[code.rsplit(".", 1)[0]] += 1

    out: list[str] = []
    seen: set[str] = set()
    for leaf in base_leaves:
        lf = str(leaf).strip()
        if lf and lf not in seen and child_cnt.get(lf, 0) >= 2:
            out.append(lf)
            seen.add(lf)

    dynamic = load_dynamic_l4(data_root=data_root)
    dyn_parents = sorted({k.rsplit(".", 1)[0] for k in dynamic if k.count(".") == 3})
    for parent in dyn_parents:
        if parent not in seen and child_cnt.get(parent, 0) >= 2:
            out.append(parent)
            seen.add(parent)
    return out


def save_dynamic_l4(
    nodes_dict: dict[str, dict[str, Any]],
    *,
    data_root: str | os.PathLike[str] | None = None,
    reason: str = "",
) -> Path:
    """写快照备份后原子覆盖 l4_dynamic.json。"""
    p = dynamic_l4_path(data_root)
    snap_dir = p.parent / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    if p.is_file():
        snap_before = snap_dir / f"l4_dynamic_{ts}_{int(time.time() * 1000) % 1000:03d}_before.json"
        shutil.copy2(p, snap_before)
    clean_nodes = {
        k: dict(v)
        for k, v in sorted(nodes_dict.items())
        if isinstance(k, str) and k.count(".") == 3 and isinstance(v, dict)
    }
    payload = {
        "version": 1,
        "updated": _now_iso(),
        "reason": reason,
        "nodes": clean_nodes,
    }
    return _atomic_write_json(p, payload)


def rollback_dynamic_l4(target_id: str, *, data_root: str | os.PathLike[str] | None = None) -> list[str]:
    """按 4 段子类 ID 或 3 段父叶前缀移除动态 L4 条目并留痕快照。"""
    target = (target_id or "").strip()
    if not target:
        return []
    current = load_dynamic_l4(data_root=data_root)
    prefix = target + "."
    removed = sorted(k for k in current if k == target or k.startswith(prefix))
    if not removed:
        return []
    kept = {k: v for k, v in current.items() if k not in set(removed)}
    save_dynamic_l4(kept, data_root=data_root, reason=f"rollback:{target}")
    return removed


def load_evolve_state(data_root: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    raw = _read_json(state_path(data_root), {})
    if not isinstance(raw, dict):
        raw = {}
    raw.setdefault("cooldowns", {})
    raw.setdefault("consumed_unfit_pids", [])
    raw.setdefault("history", [])
    raw.setdefault("last_auto_evolve_day", "")
    return raw


def save_evolve_state(state: dict[str, Any], *, data_root: str | os.PathLike[str] | None = None) -> Path:
    return _atomic_write_json(state_path(data_root), state)


def append_unfit_candidates(
    records: list[dict[str, Any]],
    *,
    path: str | os.PathLike[str] | None = None,
    data_root: str | os.PathLike[str] | None = None,
) -> int:
    if not records:
        return 0
    dst = Path(path) if path is not None else unfit_log_path(data_root)
    dst.parent.mkdir(parents=True, exist_ok=True)
    ts = _now_iso()
    lines = []
    for rec in records:
        row = {"at": ts, **rec}
        lines.append(json.dumps(row, ensure_ascii=False) + "\n")
    with _UNFIT_LOG_LOCK:
        with dst.open("a", encoding="utf-8") as fh:
            fh.writelines(lines)
    return len(lines)


def load_unfit_candidates(
    *,
    path: str | os.PathLike[str] | None = None,
    data_root: str | os.PathLike[str] | None = None,
    consumed_ids: set[int] | None = None,
) -> list[dict[str, Any]]:
    src = Path(path) if path is not None else unfit_log_path(data_root)
    if not src.is_file():
        return []
    done = consumed_ids or set()
    by_pid: dict[int, dict[str, Any]] = {}
    with src.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            pid_raw = rec.get("problem_id") or rec.get("seq")
            if pid_raw is None:
                continue
            pid = int(pid_raw)
            if pid in done:
                continue
            by_pid[pid] = rec
    return list(by_pid.values())
