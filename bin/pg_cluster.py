#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AIME PG 16 + Data Core HTTP 原生聚类流水线（v4.8.0）。

所有业务状态机、拉取、绑定、毒丸隔离、重入队、查询与发版元数据均通过
`{DATA_CORE_URL}/api/v1/data-core/*` 完成（支持共享 Token 鉴权与跨机访问）；
仅全量渲染 50 万+ 条静态交付物（10 件套）时保留本地只读流式游标 `iter_bound_problems`。

子命令：
  - status       通过 GET /monitor/summary + /clusters/trees + /query/clusters 展示全模型状态
  - incremental  POST /clusters/claim(mode=l3) → 隔离未登记组件(/clusters/fail) → L3 + L4
                 → POST /clusters/bind → 命中休眠叶或到每日窗口自动发版
  - publish      本地只读流式游标聚合全量有效条目 → 落盘 10 件交付物并原子切 current 软链
                 → POST /clusters/publish 写入 PG cluster_trees/cluster_nodes
  - backfill-l4  POST /clusters/claim(mode=l4) → l4_apply.py → POST /clusters/bind
  - requeue      POST /clusters/requeue 将 unregistered/failed 问题一键重入队
  - recall       GET /query/traces + GET /detail/<input_id> 纯 HTTP 召回节点样本
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import datetime
import fcntl
import glob
import hashlib
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import classify as CL  # noqa: E402
import cluster as C  # noqa: E402
import l4_registry  # noqa: E402
import qa_guard as QG  # noqa: E402

DATA_CORE_PREFIX = "/api/v1/data-core"
DEFAULT_PG_CORE_PATH = os.environ.get("PG_DATA_CORE_PATH", "/opt/pg_data_core")
DEFAULT_DATA_ROOT = os.environ.get("AIME_DATA_ROOT", "/mnt/aime_eval_ssd/1_aime")
DEFAULT_L4_LEAVES = os.environ.get(
    "CLUSTER_L4_LEAVES",
    "S9.M6.4,S3.M3.2,S9.M7.4,S9.M6.1,S9.M5.1,S9.M5.4,S9.M5.2,S9.M5.3,S9.M6.2,S9.M6.3,S9.M2.1,S9.M2.2,S1.M2.1,S9.M6.5",
)
DELIVERABLE_FILES = (
    "cluster_tree.json",
    "cluster_tree.txt",
    "cluster_brief.md",
    "cluster_summary.md",
    "cluster_matrix.png",
    "leaves.tsv",
    "syndrome.md",
    "syndrome.json",
    "verify.json",
    "MANIFEST.json",
)
DELIVERABLE_MANIFEST_FILES = [
    "cluster_tree.json",
    "cluster_tree.txt",
    "cluster_summary.md",
    "cluster_brief.md",
    "cluster_matrix.png",
    "syndrome.md",
    "syndrome.json",
    "leaves.tsv",
]
_TOKEN_PREFIX_WARNED = False


# ---------------------------------------------------------------- URL & helpers
def _strip_data_core_base(raw_url: str) -> str:
    u = (raw_url or "").strip().rstrip("/")
    if not u:
        return ""
    idx = u.find(DATA_CORE_PREFIX)
    if idx >= 0:
        u = u[:idx].rstrip("/")
    return u


def _local_host_ips() -> set[str]:
    ips: set[str] = {"127.0.0.1", "::1", "localhost"}
    try:
        hn = socket.gethostname()
        _, _, addrs = socket.gethostbyname_ex(hn)
        ips.update(addrs)
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            addr = info[4][0]
            if addr:
                ips.add(str(addr))
    except OSError:
        pass
    return ips


def _is_same_host_endpoint(host: str, ep_hostname: str = "") -> bool:
    if not host:
        return False
    if ep_hostname and ep_hostname == socket.gethostname():
        return True
    return host in _local_host_ips()


def resolve_data_core_url(explicit_url: str | None = None, data_root: str | None = None) -> str:
    """统一基地址解析：显式参数/DATA_CORE_URL > 旧 env > .runtime/pg_endpoint.json(同机折回 127.0.0.1，跨机用 host:5003) > 127.0.0.1:5003。"""
    for cand in (
        explicit_url,
        os.environ.get("DATA_CORE_URL"),
        os.environ.get("DATA_CORE_BIND_URL"),
        os.environ.get("DATA_CORE_HEALTH_URL"),
    ):
        base = _strip_data_core_base(cand or "")
        if base:
            return base

    root = Path(data_root or os.environ.get("AIME_DATA_ROOT") or DEFAULT_DATA_ROOT)
    ep_path = root / ".runtime" / "pg_endpoint.json"
    if ep_path.is_file():
        try:
            ep = json.loads(ep_path.read_text(encoding="utf-8"))
            if isinstance(ep, dict):
                host = str(ep.get("host") or "").strip()
                ep_hn = str(ep.get("hostname") or "").strip()
                if host:
                    # 5003 本机免鉴权仅认 127.0.0.1 / ::1；同机容器经 Pod IP 连 5003 开鉴权后会 401，自动折回 loopback
                    if _is_same_host_endpoint(host, ep_hn):
                        return "http://127.0.0.1:5003"
                    return f"http://{host}:5003"
        except Exception:  # noqa: BLE001
            pass
    return "http://127.0.0.1:5003"


def default_worker_id() -> str:
    env_w = os.environ.get("CLUSTER_WORKER_ID", "").strip()
    if env_w:
        return env_w
    return f"cluster-{socket.gethostname()}-{os.getpid()}"


def load_version_doc() -> dict[str, Any]:
    return C.jload(os.path.join(ROOT, "VERSION.json"), {}) or {}


def pipeline_version() -> str:
    return str(load_version_doc().get("version") or "unknown")


def now_local() -> datetime.datetime:
    return datetime.datetime.now().astimezone()


def fmt_iso_utc(val: Any) -> str:
    """规范化为 UTC ISO-8601（秒精度），保证 PG 侧 data_cutoff 字符串 GREATEST 单调可比。"""
    if val is None:
        return ""
    if isinstance(val, datetime.datetime):
        dt = val.astimezone(datetime.timezone.utc) if val.tzinfo else val.replace(tzinfo=datetime.timezone.utc)
        return dt.replace(microsecond=0).isoformat()
    if isinstance(val, datetime.date):
        return f"{val.isoformat()}T00:00:00+00:00"
    s = str(val).strip()
    if not s:
        return ""
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        else:
            dt = dt.astimezone(datetime.timezone.utc)
        return dt.replace(microsecond=0).isoformat()
    except ValueError:
        return s


def fmt_date_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, (datetime.datetime, datetime.date)):
        return val.isoformat()[:10]
    return str(val)[:10]


def sha16(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def parse_csv_arg(val: str) -> list[str]:
    return [x.strip() for x in (val or "").split(",") if x.strip()]


def extract_problem_from_attr(doc: Any, scope: str, turn_index: int, problem_index: int) -> dict[str, Any]:
    """按 (scope, turn_index, problem_index) 从解压后的归因记录精准取回原 problem 字典。"""
    if not isinstance(doc, dict):
        return {}
    if scope == "session":
        probs = doc.get("session_problem")
        if isinstance(probs, list) and 0 <= problem_index < len(probs) and isinstance(probs[problem_index], dict):
            return probs[problem_index]
        return {}
    turns = doc.get("turns")
    if isinstance(turns, list) and 0 <= turn_index < len(turns) and isinstance(turns[turn_index], dict):
        probs = C.as_list(turns[turn_index].get("problem"))
        if 0 <= problem_index < len(probs) and isinstance(probs[problem_index], dict):
            return probs[problem_index]
    return {}


def hydrate_problems_from_zst(rows: list[dict[str, Any]], pread_fn) -> dict[int, dict[str, Any]]:
    """按 (attr_rel, attr_offset, attr_len) 分组做 O(1) Zstd pread，每条 trace 最多解压一次。"""
    groups: dict[tuple[str, int, int], list[dict[str, Any]]] = collections.defaultdict(list)
    for r in rows:
        rel = r.get("attr_rel")
        off = r.get("attr_offset")
        length = r.get("attr_len")
        if rel and off is not None and length:
            groups[(str(rel), int(off), int(length))].append(r)

    out: dict[int, dict[str, Any]] = {}
    for (rel, off, length), grp in groups.items():
        try:
            doc = pread_fn(rel, off, length)
        except Exception as exc:  # noqa: BLE001
            print(f"  WARN Zstd pread 失败 {rel}@{off}+{length}: {exc}", file=sys.stderr)
            continue
        for r in grp:
            prob = extract_problem_from_attr(
                doc,
                str(r.get("scope") or "turn"),
                int(r.get("turn_index") or 0),
                int(r.get("problem_index") or 0),
            )
            if prob:
                out[int(r["problem_id"])] = prob
    return out


def resolve_data_core_token(api_token: str | None = None) -> str:
    """统一读取 Data Core 裸密钥：显式参数 > DATA_CORE_API_TOKEN > DATA_CORE_TOKEN。"""
    if api_token is not None:
        return api_token.strip()
    return (os.environ.get("DATA_CORE_API_TOKEN") or os.environ.get("DATA_CORE_TOKEN") or "").strip()


def http_json(
    url: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: int = 120,
    attempts: int = 3,
    api_token: str | None = None,
) -> dict[str, Any]:
    """统一 HTTP 客户端：绕过代理、自动注入 Bearer Token、对 5xx/429/网络抖动重试。"""
    global _TOKEN_PREFIX_WARNED
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    headers = {"Accept": "application/json"}
    token = resolve_data_core_token(api_token)
    if token:
        if not _TOKEN_PREFIX_WARNED and ":" in token and token.split(":", 1)[0].lower() in ("admin", "rw", "ro"):
            _TOKEN_PREFIX_WARNED = True
            print("  WARN DATA_CORE_API_TOKEN / DATA_CORE_TOKEN 疑似带了角色前缀（如 admin:），请改为纯密钥", file=sys.stderr)
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    last_err: Exception | None = None
    for i in range(max(1, attempts)):
        req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
        try:
            with opener.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:400]
            last_err = RuntimeError(f"HTTP {exc.code} {url}: {body}")
            if exc.code < 500 and exc.code != 429:
                raise last_err from exc
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        if i + 1 < attempts:
            time.sleep(min(2 ** i, 8))
    raise RuntimeError(f"request failed after {attempts} attempts: {last_err}") from last_err


def append_ledger(row: dict[str, Any]) -> None:
    ledger_path = os.path.join(ROOT, "runs", "_runs.jsonl")
    os.makedirs(os.path.dirname(ledger_path), exist_ok=True)
    with open(ledger_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def repair_log_count(path: str) -> int:
    if not path or not os.path.exists(path):
        return 0
    with open(path, encoding="utf-8") as fh:
        return sum(1 for _ in fh)


def repair_log_delta(path: str, base_lines: int) -> tuple[int, int]:
    if not path or not os.path.exists(path):
        return 0, 0
    ok = nofit = 0
    with open(path, encoding="utf-8") as fh:
        for idx, line in enumerate(fh):
            if idx < base_lines or not line.strip():
                continue
            try:
                outcome = json.loads(line).get("outcome")
            except Exception:
                continue
            if outcome == "repaired":
                ok += 1
            elif outcome == "none":
                nofit += 1
    return ok, nofit


def acquire_lock():
    """与守护进程共用 runs/.lock，避免并发踩踏临时工作目录。"""
    lock_path = os.path.join(ROOT, "runs", ".lock")
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    fh = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    return fh


# ---------------------------------------------------------------- Data Core HTTP + RO stream backend
class PGBackend:
    """Data Core HTTP 统一客户端；仅全量渲染 50 万+ 条静态交付物时按需懒加载本地只读 PG 游标。"""

    def __init__(
        self,
        *,
        data_core_url: str | None = None,
        api_token: str | None = None,
        pg_core_path: str = DEFAULT_PG_CORE_PATH,
        data_root: str | None = None,
        http_fn=http_json,
    ):
        self.pg_core_path = pg_core_path
        self.data_root_path = Path(data_root or os.environ.get("AIME_DATA_ROOT") or DEFAULT_DATA_ROOT)
        self.base_url = resolve_data_core_url(data_core_url, str(self.data_root_path))
        self.api_token = api_token
        self._http = http_fn
        self._cfg = None
        self._connect_direct = None
        self._pread_json = None

    def endpoint(self, tail: str, query: dict[str, Any] | None = None) -> str:
        url = f"{self.base_url}{DATA_CORE_PREFIX}/{tail.lstrip('/')}"
        if query:
            pairs = []
            for k, v in query.items():
                if v is None or v == "":
                    continue
                if isinstance(v, bool):
                    pairs.append((k, "true" if v else "false"))
                elif isinstance(v, (list, tuple)):
                    vals = [str(x) for x in v if str(x).strip()]
                    if vals:
                        pairs.append((k, ",".join(vals)))
                else:
                    pairs.append((k, str(v)))
            if pairs:
                url += "?" + urllib.parse.urlencode(pairs)
        return url

    def _get(self, tail: str, query: dict[str, Any] | None = None, *, timeout: int = 60, attempts: int = 3) -> dict[str, Any]:
        return self._http(
            self.endpoint(tail, query),
            None,
            timeout=timeout,
            attempts=attempts,
            api_token=self.api_token,
        )

    def _post(self, tail: str, body: dict[str, Any], *, timeout: int = 120, attempts: int = 3) -> dict[str, Any]:
        return self._http(
            self.endpoint(tail),
            body,
            timeout=timeout,
            attempts=attempts,
            api_token=self.api_token,
        )

    # ---------- Pure HTTP API methods ----------
    def health_check(self) -> dict[str, Any]:
        return self._get("health", timeout=6, attempts=2)

    def get_monitor_summary(self, models: list[str] | None = None) -> dict[str, Any]:
        resp = self._get("monitor/summary", {"models": models} if models else None, timeout=30)
        data = resp.get("data")
        return data if isinstance(data, dict) else {}

    def list_cluster_trees(
        self,
        *,
        model: str | None = None,
        current_only: bool = True,
        include_nodes: bool = False,
    ) -> list[dict[str, Any]]:
        resp = self._get(
            "clusters/trees",
            {"model": model, "current_only": current_only, "include_nodes": include_nodes},
            timeout=30,
        )
        data = resp.get("data") if isinstance(resp, dict) else {}
        trees = data.get("trees") if isinstance(data, dict) else []
        return list(trees) if isinstance(trees, list) else []

    def current_tree_info(self, model: str, *, include_nodes: bool = True) -> dict[str, Any] | None:
        trees = self.list_cluster_trees(model=model, current_only=True, include_nodes=include_nodes)
        if not trees:
            return None
        info = dict(trees[0])
        nodes = info.get("nodes") or []
        info["node_codes"] = {
            str(n["code"]) for n in nodes if isinstance(n, dict) and int(n.get("level") or 0) >= 3 and n.get("code")
        }
        return info

    def discover_models(self) -> list[str]:
        """完全动态发现模型：优先 GET /monitor/summary，兜底 GET /clusters/trees（零硬编码）。"""
        models: list[str] = []
        try:
            summary = self.get_monitor_summary()
            cl = summary.get("cluster") if isinstance(summary.get("cluster"), dict) else {}
            for m in cl.get("models") or []:
                name = str(m.get("name") or "").strip() if isinstance(m, dict) else ""
                if name and name not in models:
                    models.append(name)
            if not models:
                for m in summary.get("models") or []:
                    name = str(m.get("name") or m.get("model") or "").strip() if isinstance(m, dict) else ""
                    if name and name not in models:
                        models.append(name)
        except Exception:  # noqa: BLE001
            pass
        if not models:
            for t in self.list_cluster_trees(current_only=True, include_nodes=False):
                name = str(t.get("model") or "").strip()
                if name and name not in models:
                    models.append(name)
        return sorted(models)

    def model_cluster_stats(self, models: list[str] | None = None) -> dict[str, dict[str, int]]:
        summary = self.get_monitor_summary(models=models)
        cl = summary.get("cluster") if isinstance(summary.get("cluster"), dict) else {}
        out: dict[str, dict[str, int]] = {}
        for m in cl.get("models") or []:
            if not isinstance(m, dict) or not m.get("name"):
                continue
            out[str(m["name"])] = {
                "total": int(m.get("total_problems") or 0),
                "bound": int(m.get("clustered_problems") or 0),
                "pending": int(m.get("pending_problems") or 0),
                "output_traces": int(m.get("output_traces") or 0),
                "clustered_traces": int(m.get("clustered_traces") or 0),
                "pending_traces": int(m.get("pending_traces") or 0),
            }
        return out

    def query_clusters(
        self,
        *,
        models: list[str] | None = None,
        group_by: str = "l4",
        limit: int = 2000,
    ) -> list[dict[str, Any]]:
        resp = self._get(
            "query/clusters",
            {"models": models, "group_by": group_by, "limit": limit},
            timeout=30,
        )
        data = resp.get("data") if isinstance(resp, dict) else {}
        rows = data.get("rows") if isinstance(data, dict) else []
        return list(rows) if isinstance(rows, list) else []

    def query_traces(
        self,
        *,
        models: list[str] | None = None,
        cluster_code: str | None = None,
        is_clustered: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        resp = self._get(
            "query/traces",
            {
                "models": models,
                "cluster_code": cluster_code,
                "is_clustered": is_clustered,
                "limit": limit,
                "offset": offset,
            },
            timeout=30,
        )
        data = resp.get("data") if isinstance(resp, dict) else {}
        return data if isinstance(data, dict) else {"total": 0, "items": []}

    def get_detail(self, input_id: int, *, text_mode: str = "raw") -> dict[str, Any]:
        resp = self._get(f"detail/{int(input_id)}", {"text_mode": text_mode}, timeout=30)
        data = resp.get("data") if isinstance(resp, dict) else {}
        return data if isinstance(data, dict) else {}

    def claim_clusters(
        self,
        model: str,
        *,
        worker_id: str,
        mode: str = "l3",
        l3_leaves: list[str] | None = None,
        force_l4: bool = False,
        limit: int = 500,
        lease_seconds: int = 1800,
        include_payload: bool = True,
    ) -> list[dict[str, Any]]:
        body: dict[str, Any] = {
            "model": model,
            "worker_id": worker_id,
            "mode": mode,
            "limit": max(1, min(int(limit), 2000)),
            "lease_seconds": max(30, min(int(lease_seconds), 86400)),
            "include_payload": bool(include_payload),
        }
        if mode == "l4":
            body["l3_leaves"] = list(l3_leaves or [])
            body["force_l4"] = bool(force_l4)
        resp = self._post("clusters/claim", body, timeout=120)
        data = resp.get("data") if isinstance(resp, dict) else {}
        claimed = data.get("claimed") if isinstance(data, dict) else []
        return list(claimed) if isinstance(claimed, list) else []

    def bind_clusters(
        self,
        bindings: list[dict[str, Any]],
        *,
        tree_id: int | None = None,
        cluster_version: str | None = None,
        data_cutoff: str | None = None,
        batch_size: int = 500,
    ) -> dict[str, int]:
        total_updated = 0
        total_changes = 0
        bs = max(1, int(batch_size))
        for i in range(0, len(bindings), bs):
            chunk = bindings[i : i + bs]
            payload: dict[str, Any] = {"bindings": chunk}
            if tree_id is not None:
                payload["tree_id"] = int(tree_id)
            if cluster_version:
                payload["cluster_version"] = cluster_version
            if data_cutoff:
                payload["data_cutoff"] = data_cutoff
            resp = self._post("clusters/bind", payload, timeout=120)
            data = resp.get("data") if isinstance(resp, dict) else {}
            if not isinstance(data, dict):
                data = {}
            total_updated += int(data.get("updated") or 0)
            total_changes += int(data.get("changes_emitted") or 0)
        return {"updated": total_updated, "changes_emitted": total_changes}

    def fail_clusters(
        self,
        worker_id: str,
        items: list[dict[str, Any]],
        *,
        max_attempts: int = 3,
        batch_size: int = 500,
    ) -> list[dict[str, Any]]:
        """上报 unregistered / failed / pending 退租（自动按 ≤1000 条分批）。"""
        if not items:
            return []
        out: list[dict[str, Any]] = []
        bs = max(1, min(int(batch_size), 1000))
        for i in range(0, len(items), bs):
            chunk = items[i : i + bs]
            resp = self._post(
                "clusters/fail",
                {"worker_id": worker_id, "items": chunk, "max_attempts": int(max_attempts)},
                timeout=60,
            )
            data = resp.get("data") if isinstance(resp, dict) else {}
            results = data.get("results") if isinstance(data, dict) else []
            if isinstance(results, list):
                out.extend(results)
        return out

    def requeue_clusters(
        self,
        *,
        model: str | None = None,
        models: list[str] | None = None,
        statuses: list[str] | None = None,
        problem_ids: list[int] | None = None,
        limit: int = 5000,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "limit": max(1, min(int(limit), 20000)),
            "dry_run": bool(dry_run),
        }
        if model:
            body["model"] = model
        if models:
            body["models"] = list(models)
        if statuses:
            body["statuses"] = list(statuses)
        if problem_ids is not None:
            body["problem_ids"] = [int(x) for x in problem_ids]
        resp = self._post("clusters/requeue", body, timeout=60)
        data = resp.get("data") if isinstance(resp, dict) else {}
        return data if isinstance(data, dict) else {}

    def publish_cluster_tree(
        self,
        *,
        model: str,
        tree_doc: dict[str, Any],
        release_tag: str,
        verify_doc: dict[str, Any],
        manifest_doc: dict[str, Any],
        artifact_rel_dir: str,
        set_current: bool = True,
    ) -> dict[str, Any]:
        resp = self._post(
            "clusters/publish",
            {
                "model": model,
                "tree_doc": tree_doc,
                "release_tag": release_tag,
                "verify_doc": verify_doc,
                "manifest_doc": manifest_doc,
                "artifact_rel_dir": artifact_rel_dir,
                "set_current": bool(set_current),
            },
            timeout=120,
        )
        data = resp.get("data") if isinstance(resp, dict) else {}
        return data if isinstance(data, dict) else {}

    # ---------- Local RO streaming cursor (ONLY for 500k static deliverable build) ----------
    def _ensure_ro_loaded(self) -> None:
        if self._cfg is not None:
            return
        if self.pg_core_path and self.pg_core_path not in sys.path:
            sys.path.insert(0, self.pg_core_path)
        from pg_data_core.config import load_config  # type: ignore[import-not-found]
        from pg_data_core.db import connect_direct  # type: ignore[import-not-found]
        from pg_data_core.zst_pack import pread_json  # type: ignore[import-not-found]

        self._cfg = load_config(role="ro", data_root=str(self.data_root_path))
        self._connect_direct = connect_direct
        self._pread_json = pread_json

    @property
    def data_root(self) -> Path:
        return self._cfg.data_root if self._cfg is not None else self.data_root_path

    def connect_ro(self, app_name: str = "aime_cluster_publish_ro"):
        self._ensure_ro_loaded()
        return self._connect_direct(self._cfg, app_name=app_name)

    def pread_attr(self, rel_path: str, offset: int, length: int) -> Any:
        self._ensure_ro_loaded()
        return self._pread_json(self._cfg.data_root / rel_path, offset, length)

    def sessions_all_count(self, model: str) -> int:
        with self.connect_ro("aime_cluster_sessions_all") as conn:
            row = conn.execute(
                """
                SELECT COUNT(DISTINCT COALESCE(NULLIF(btrim(i.session_id), ''), i.trace_id)) AS cnt
                FROM public.eval_outputs o
                JOIN public.eval_inputs i ON i.input_id = o.input_id AND NOT i.is_deleted
                WHERE o.model = %s AND o.is_latest = TRUE
                """,
                (model,),
            ).fetchone()
        return int(row["cnt"] or 0) if row else 0

    def iter_bound_problems(self, model: str, itersize: int = 10000):
        """流式遍历某模型全部最新有效已绑定问题（仅用于全量静态产物渲染，避免 200 条 HTTP 分页拉全库）。"""
        sql = """
            SELECT
                p.problem_id, p.biz_day, p.trace_id, p.scope, p.turn_index, p.problem_index,
                p.severity, p.component, p.label,
                p.cluster_code, p.is_edge, p.tags,
                o.attr_offset, o.attr_len, pf.rel_path AS attr_rel,
                i.session_id, i.user_id, i.batch_id, i.case_id,
                i.request_time, i.question_text
            FROM public.eval_problems p
            JOIN public.eval_outputs o ON o.output_id = p.output_id AND o.is_latest = TRUE
            JOIN public.eval_inputs i ON i.input_id = p.input_id AND NOT i.is_deleted
            LEFT JOIN public.pack_files pf ON pf.file_id = o.attr_file_id
            WHERE p.model = %s
              AND p.cluster_code IS NOT NULL
            ORDER BY p.problem_id ASC
        """
        with self.connect_ro("aime_cluster_stream_agg") as conn:
            with conn.cursor(name=f"agg_{model}_{os.getpid()}") as cur:
                cur.itersize = itersize
                cur.execute(sql, (model,))
                for row in cur:
                    yield dict(row)

    def max_biz_day_ro(self, model: str) -> str:
        """查询某模型最新 biz_day（YYYY-MM-DD），供 --days N 窗口计算。"""
        with self.connect_ro("aime_cluster_max_day") as conn:
            row = conn.execute(
                "SELECT MAX(biz_day) AS max_day FROM public.eval_problems WHERE model = %s",
                (model,),
            ).fetchone()
        md = row["max_day"] if row else None
        return fmt_date_str(md)

    def lookup_input_blobs_ro(self, input_ids: list[int]) -> dict[int, tuple[str, int, int]]:
        """按 input_id 批量查询 eval_inputs 原始输入 Zstd 块位置 (rel_path, offset, len)。"""
        if not input_ids or not hasattr(self, "connect_ro"):
            return {}
        uniq = sorted({int(x) for x in input_ids if x is not None})
        out: dict[int, tuple[str, int, int]] = {}
        with self.connect_ro("aime_cluster_input_blobs") as conn:
            for i in range(0, len(uniq), 2000):
                batch = uniq[i : i + 2000]
                rows = conn.execute(
                    """
                    SELECT i.input_id, pf.rel_path, i.input_offset, i.input_len
                    FROM public.eval_inputs i
                    JOIN public.pack_files pf ON pf.file_id = i.input_file_id
                    WHERE i.input_id = ANY(%s)
                      AND i.has_input_blob = TRUE
                      AND i.input_offset IS NOT NULL
                      AND i.input_len IS NOT NULL
                    """,
                    (batch,),
                ).fetchall()
                for r in rows:
                    out[int(r["input_id"])] = (str(r["rel_path"]), int(r["input_offset"]), int(r["input_len"]))
        return out

    def iter_traces_for_s13(self, model: str, *, since_day: str = "", itersize: int = 5000):
        """流式遍历某模型最新有效 trace（直读 eval_inputs Zstd 原始包抽提 final_answer，免表迁移）。"""
        where_extra = " AND p.biz_day >= %s" if since_day else ""
        params: list[Any] = [model]
        if since_day:
            params.append(since_day)
        sql = f"""
            SELECT
                o.output_id, i.input_id, i.trace_id, i.question_text, i.session_id,
                i.has_input_blob, i.input_offset, i.input_len, pf.rel_path AS input_rel,
                p.problem_id, p.cluster_code, p.component, p.label
            FROM public.eval_problems p
            JOIN public.eval_outputs o ON o.output_id = p.output_id AND o.is_latest = TRUE
            JOIN public.eval_inputs i ON i.input_id = p.input_id AND NOT i.is_deleted
            LEFT JOIN public.pack_files pf ON pf.file_id = i.input_file_id
            WHERE p.model = %s{where_extra}
            ORDER BY o.output_id ASC, p.problem_id ASC
        """

        def _finalize_bucket(b: dict[str, Any]) -> dict[str, Any]:
            probs = b["problems"]
            if all(str(p.get("cluster_code") or "").startswith("S13.") for p in probs):
                b["final_answer"] = None
                b["trace_status"] = ""
                return b
            rel, off, ln = b.pop("_blob")
            if rel and off is not None and ln:
                try:
                    doc = self.pread_attr(str(rel), int(off), int(ln))
                    fa, ts = QG.extract_trace_signals(doc)
                    b["final_answer"] = fa
                    b["trace_status"] = ts
                except Exception:
                    b["final_answer"] = None
                    b["trace_status"] = ""
            else:
                b["final_answer"] = None
                b["trace_status"] = ""
            return b

        with self.connect_ro("aime_cluster_s13_backfill") as conn:
            with conn.cursor(name=f"s13_{model}_{os.getpid()}") as cur:
                cur.itersize = itersize
                cur.execute(sql, tuple(params))
                cur_oid = None
                bucket: dict[str, Any] | None = None
                for row in cur:
                    d = dict(row)
                    oid = int(d["output_id"])
                    if oid != cur_oid:
                        if bucket is not None:
                            yield _finalize_bucket(bucket)
                        cur_oid = oid
                        tid = C.clean(d.get("trace_id"))
                        bucket = {
                            "trace_id": tid,
                            "question": C.clean(d.get("question_text")),
                            "session_id": C.usable_sid(d.get("session_id")) or tid,
                            "finish_reason": "",
                            "_blob": (
                                d.get("input_rel") if d.get("has_input_blob") else None,
                                d.get("input_offset"),
                                d.get("input_len"),
                            ),
                            "problems": [],
                        }
                    assert bucket is not None
                    bucket["problems"].append(
                        {
                            "problem_id": int(d["problem_id"]),
                            "cluster_code": C.clean(d.get("cluster_code")),
                            "component": C.clean(d.get("component")),
                            "label": C.clean(d.get("label")),
                        }
                    )
                if bucket is not None:
                    yield _finalize_bucket(bucket)

    def lookup_trace_problems_ro(self, model: str, trace_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """按 trace_id 批量查询最新有效 eval_problems（用于 --answers-jsonl 离线回刷映射 problem_id）。"""
        if not trace_ids or not hasattr(self, "connect_ro"):
            return {}
        out: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        with self.connect_ro("aime_cluster_s13_lookup") as conn:
            for i in range(0, len(trace_ids), 2000):
                batch = trace_ids[i : i + 2000]
                rows = conn.execute(
                    """
                    SELECT i.trace_id, p.problem_id, p.cluster_code, p.component, p.label
                    FROM public.eval_problems p
                    JOIN public.eval_outputs o ON o.output_id = p.output_id AND o.is_latest = TRUE
                    JOIN public.eval_inputs i ON i.input_id = p.input_id AND NOT i.is_deleted
                    WHERE p.model = %s AND i.trace_id = ANY(%s)
                    ORDER BY p.problem_id ASC
                    """,
                    (model, batch),
                ).fetchall()
                for r in rows:
                    d = dict(r)
                    out[C.clean(d.get("trace_id"))].append(
                        {
                            "problem_id": int(d["problem_id"]),
                            "cluster_code": C.clean(d.get("cluster_code")),
                            "component": C.clean(d.get("component")),
                            "label": C.clean(d.get("label")),
                        }
                    )
        return dict(out)


# ---------------------------------------------------------------- prepare delta workdir
def hydrate_claimed_rows(rows: list[dict[str, Any]], backend: PGBackend) -> dict[int, dict[str, Any]]:
    """优先使用 /clusters/claim 返回的 problem_detail；缺失时回退本地 Zstd pread。"""
    hydrated: dict[int, dict[str, Any]] = {}
    need_pread: list[dict[str, Any]] = []
    for r in rows:
        pid = int(r["problem_id"])
        detail = r.get("problem_detail")
        if isinstance(detail, dict) and detail:
            hydrated[pid] = detail
        elif "problem_detail" not in r:
            need_pread.append(r)
    if need_pread:
        hydrated.update(hydrate_problems_from_zst(need_pread, backend.pread_attr))
    return hydrated


def hydrate_trace_signals_ro(rows: list[dict[str, Any]], backend: PGBackend) -> dict[int, tuple[str, str]]:
    """当 claim payload 未自带 final_answer 时，同机经本地 RO PG + Zstd pread 补齐 (final_answer, trace_status)。"""
    if not hasattr(backend, "lookup_input_blobs_ro") or not hasattr(backend, "pread_attr"):
        return {}
    need_iids = sorted({
        int(r["input_id"])
        for r in rows
        if r.get("input_id") is not None and "final_answer" not in r
    })
    if not need_iids:
        return {}
    try:
        blobs = backend.lookup_input_blobs_ro(need_iids)
    except Exception:
        return {}
    out: dict[int, tuple[str, str]] = {}
    for iid, (rel, off, ln) in blobs.items():
        try:
            doc = backend.pread_attr(rel, off, ln)
            fa, ts = QG.extract_trace_signals(doc)
            if fa is not None:
                out[iid] = (fa, ts)
        except Exception:
            continue
    return out


def hydrate_final_answers_ro(rows: list[dict[str, Any]], backend: PGBackend) -> dict[int, str]:
    """当 claim payload 未自带 final_answer 时，同机经本地 RO PG + Zstd pread 补齐原始终稿（兼容旧签名）。"""
    return {iid: fa for iid, (fa, _ts) in hydrate_trace_signals_ro(rows, backend).items()}


def build_delta_items(
    rows: list[dict[str, Any]],
    hydrated: dict[int, dict[str, Any]],
    *,
    channel: str = "aime",
    final_answers: dict[int, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """把 claim 返回行 + 文本明细转换成标准 items 列表，并隔离未登记组件。"""
    cmap = C.component_map()
    c2l = C.load_comp2l1()
    known = {v["tool"] for v in cmap.values()}
    valid_items: list[dict[str, Any]] = []
    unregistered: list[dict[str, Any]] = []

    for r in rows:
        pid = int(r["problem_id"])
        prob = hydrated.get(pid) or {}
        raw_comp = C.clean(r.get("component") or prob.get("component"))
        tool, comp_label, stage = C.canon_component(raw_comp)
        cent = cmap.get(raw_comp) or {}
        l1 = stage or c2l.get(tool)
        if l1 and "+" in str(l1):
            l1 = None
        if (tool not in known and not stage) or not l1:
            unregistered.append(
                {
                    "problem_id": pid,
                    "trace_id": C.clean(r.get("trace_id")),
                    "component_raw": raw_comp,
                    "component_tool": tool,
                    "label": C.clean(r.get("label") or prob.get("label")),
                    "severity": C.clean(r.get("severity") or prob.get("severity")),
                }
            )
            continue

        tid = C.clean(r.get("trace_id"))
        sid = C.usable_sid(r.get("session_id")) or tid
        rtime_iso = fmt_iso_utc(r.get("request_time"))
        biz_day = fmt_date_str(r.get("biz_day")) or rtime_iso[:10]
        question = C.clean(r.get("question_text"))
        batch_id = C.clean(r.get("batch_id")) or biz_day
        cid = C.clean(r.get("case_id")) or tid
        raw_fa = r["final_answer"] if "final_answer" in r else prob.get("final_answer")
        trace_status = C.clean(r.get("trace_status") or prob.get("trace_status"))
        if raw_fa is None and final_answers and r.get("input_id") is not None:
            sig = final_answers.get(int(r["input_id"]))
            if isinstance(sig, tuple):
                raw_fa, sig_ts = sig[0], C.clean(sig[1])
                if sig_ts and not trace_status:
                    trace_status = sig_ts
            else:
                raw_fa = sig
        finish_reason = C.clean(r.get("finish_reason") or prob.get("finish_reason"))
        item_rec = {
                "seq": pid,
                "problem_id": pid,
                "date": biz_day,
                "batch_id": batch_id,
                "model": C.clean(r.get("model")),
                "case_id": cid,
                "trace_id": tid,
                "session_id": sid,
                "user_id": C.clean(r.get("user_id")),
                "question": question,
                "request_time": rtime_iso,
                "request_time_iso": rtime_iso,
                "bad_case_id": C.bad_case_id(channel, question, rtime_iso),
                "channel": channel,
                "scope": C.clean(r.get("scope") or "turn"),
                "turn_index": int(r.get("turn_index") or 0),
                "problem_index": int(r.get("problem_index") or 0),
                "severity": C.clean(r.get("severity") or prob.get("severity")),
                "component": tool,
                "component_label": comp_label,
                "component_raw": raw_comp,
                "component_role": cent.get("role", ""),
                "component_family": C.clean(r.get("component_family") or prob.get("component_family")),
                "stage": l1,
                "label": C.clean(r.get("label") or prob.get("label")),
                "definition": C.clean(prob.get("definition")),
                "phenomena": C.clean(prob.get("problem_phenomena")),
                "reason": C.clean(prob.get("reason")),
                "evidence": C.clean(prob.get("evidence")),
            }
        if raw_fa is not None:
            item_rec["final_answer"] = raw_fa
            if finish_reason:
                item_rec["finish_reason"] = finish_reason
            if trace_status:
                item_rec["trace_status"] = trace_status
        valid_items.append(item_rec)
    return valid_items, unregistered


def _extract_response_text(resp: dict[str, Any]) -> str:
    text = ""
    for o in resp.get("output") or []:
        for c in o.get("content") or []:
            if c.get("type") == "output_text":
                text += c.get("text", "")
    return text


def intercept_s13_items(
    valid_items: list[dict[str, Any]],
    *,
    gateway_checker=CL.healthy_gateways,
    gw_verified: bool = False,
    gateways: list[str] | None = None,
    enable_gray_llm: bool = True,
    s13_llm_caller=None,
) -> tuple[dict[int, tuple[str, bool]], list[dict[str, Any]], dict[str, int], bool, list[str], bool]:
    """Trace-level S13 abnormal-answer interception (L1 zero-LLM rules + L2 gray-zone LLM verify)."""
    stats = {"l1_traces": 0, "l2_traces": 0, "gray_traces": 0, "intercepted_items": 0}
    guard_on = os.environ.get("CLUSTER_S13_GUARD", "1").strip().lower() not in ("0", "false", "no")
    if not guard_on or not valid_items:
        return {}, list(valid_items), stats, False, gw_verified, list(gateways or [])

    if not any("final_answer" in it and it.get("final_answer") is not None for it in valid_items):
        return {}, list(valid_items), stats, False, gw_verified, list(gateways or [])

    by_trace: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for it in valid_items:
        by_trace[it["trace_id"]].append(it)

    s13_assign: dict[int, tuple[str, bool]] = {}
    intercepted_tids: set[str] = set()
    gray_traces: list[dict[str, Any]] = []

    for tid, grp in by_trace.items():
        fa = next((x.get("final_answer") for x in grp if x.get("final_answer") is not None), None)
        if fa is None:
            continue
        fr = next((x.get("finish_reason", "") for x in grp if x.get("finish_reason")), "")
        ts = next((x.get("trace_status", "") for x in grp if x.get("trace_status")), "")
        q = next((x.get("question", "") for x in grp if x.get("question")), "")
        res = QG.rule_check_trace(q, fa, finish_reason=fr, trace_status=ts, attr_items=grp)
        if res["decision"] == "hit":
            intercepted_tids.add(tid)
            stats["l1_traces"] += 1
            for x in grp:
                s13_assign[int(x["problem_id"])] = (res["path"], bool(res["edge"]))
        elif res["decision"] == "gray":
            m = res["metrics"]
            gray_traces.append(
                {
                    "trace_id": tid,
                    "question": q,
                    "answer_preview": m["answer_preview"],
                    "raw_len": m["raw_len"],
                    "effective_len": m["effective_len"],
                    "finish_reason": m["finish_reason"],
                    "attr_clues": " || ".join(
                        f"{x.get('label', '')}: {str(x.get('definition') or '')[:120]}" for x in grp[:3]
                    ),
                }
            )

    stats["gray_traces"] = len(gray_traces)
    active_gws = list(gateways or [])
    if gray_traces and enable_gray_llm:
        if s13_llm_caller is None:
            if not gw_verified:
                active_gws = gateway_checker()
                if not active_gws:
                    return {}, list(valid_items), stats, True, False, []
                gw_verified = True
            call_text_fn = lambda p: _extract_response_text(CL.call(active_gws, p))
        else:
            call_text_fn = s13_llm_caller

        prompt_path = os.path.join(ROOT, "prompts", "07_s13_verify.md")
        prompt_tpl = open(prompt_path, encoding="utf-8").read() if os.path.isfile(prompt_path) else ""
        if prompt_tpl:
            gray_hits = QG.verify_gray_traces_llm(gray_traces, call_text_fn, prompt_tpl)
            for tid, (path, is_edge) in gray_hits.items():
                intercepted_tids.add(tid)
                stats["l2_traces"] += 1
                for x in by_trace[tid]:
                    s13_assign[int(x["problem_id"])] = (path, bool(is_edge))

    normal_items = [it for it in valid_items if it["trace_id"] not in intercepted_tids]
    stats["intercepted_items"] = len(s13_assign)
    return s13_assign, normal_items, stats, False, gw_verified, active_gws


def write_delta_workdir(work_dir: str, items: list[dict[str, Any]], chunk_size: int = 60) -> int:
    """写出 items.jsonl 并分片成 assign/<L1>_cNNN.jsonl + manifest.json，复用 classify.py / l4_apply.py。"""
    shutil.rmtree(work_dir, ignore_errors=True)
    os.makedirs(work_dir, exist_ok=True)
    items_path = os.path.join(work_dir, "items.jsonl")
    with open(items_path, "w", encoding="utf-8") as fh:
        for it in items:
            fh.write(json.dumps(it, ensure_ascii=False) + "\n")
    C.cmd_chunk(argparse.Namespace(work=work_dir, size=int(chunk_size)))
    manifest = C.jload(os.path.join(work_dir, "assign", "manifest.json"), []) or []
    return len(manifest)


def write_unregistered_log(model: str, unregistered: list[dict[str, Any]]) -> str:
    log_dir = os.path.join(ROOT, "logs")
    os.makedirs(log_dir, exist_ok=True)
    counts = collections.Counter(u["component_raw"] for u in unregistered)
    samples_by_comp: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for u in unregistered:
        if len(samples_by_comp[u["component_raw"]]) < 3:
            samples_by_comp[u["component_raw"]].append(
                {"problem_id": u["problem_id"], "trace_id": u["trace_id"], "label": u["label"]}
            )
    path = os.path.join(log_dir, f"unregistered_{model}.json")
    C.jdump(
        {
            "at": now_local().isoformat(timespec="seconds"),
            "model": model,
            "total_rows": len(unregistered),
            "unregistered": [
                {"component": comp, "count": cnt, "samples": samples_by_comp[comp]}
                for comp, cnt in counts.most_common()
            ],
        },
        path,
    )
    return path


def collect_unresolved_details(work_dir: str) -> dict[int, dict[str, Any]]:
    """读取 classify.py 写出的 unresolved_*.json，区分明确缺叶(repair=='none')与普通失败。"""
    out: dict[int, dict[str, Any]] = {}
    for src in sorted(glob.glob(os.path.join(work_dir, "unresolved_*.json"))):
        try:
            recs = json.loads(open(src, encoding="utf-8").read())
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(recs, list):
            continue
        for rec in recs:
            if isinstance(rec, dict) and rec.get("seq") is not None:
                out[int(rec["seq"])] = rec
    return out


def archive_unresolved_files(work_dir: str, model: str) -> list[str]:
    saved: list[str] = []
    ts = now_local().strftime("%Y%m%d_%H%M%S")
    log_dir = os.path.join(ROOT, "logs")
    os.makedirs(log_dir, exist_ok=True)
    for src in sorted(glob.glob(os.path.join(work_dir, "unresolved_*.json"))):
        dst = os.path.join(log_dir, f"{model}_{ts}_{os.path.basename(src)}")
        shutil.copy2(src, dst)
        saved.append(dst)
    return saved


def collect_l3_assignments(work_dir: str, valid_pids: set[int], valid_l3: set[str]) -> dict[int, tuple[str, bool]]:
    out: dict[int, tuple[str, bool]] = {}
    for f in sorted(glob.glob(os.path.join(work_dir, "assign", "*.out.jsonl"))):
        if os.path.basename(f) == "zz_l4.out.jsonl":
            continue
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                r = json.loads(line)
                pid = int(r["seq"])
                path = str(r.get("path") or "")
                if pid in valid_pids and path in valid_l3:
                    out[pid] = (path, bool(r.get("edge", False)))
    return out


def collect_l4_overlay(work_dir: str, valid_pids: set[int], valid_l4: set[str]) -> dict[int, tuple[str, bool]]:
    p = os.path.join(work_dir, "assign", "zz_l4.out.jsonl")
    if not os.path.exists(p):
        return {}
    out: dict[int, tuple[str, bool]] = {}
    with open(p, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            r = json.loads(line)
            pid = int(r["seq"])
            path = str(r.get("path") or "")
            if pid in valid_pids and path in valid_l4:
                out[pid] = (path, bool(r.get("edge", False) or r.get("unfit", False)))
    return out


def collect_l4_unfit(work_dir: str, valid_pids: set[int], valid_l4: set[str]) -> dict[int, str]:
    p = os.path.join(work_dir, "assign", "zz_l4.out.jsonl")
    if not os.path.exists(p):
        return {}
    out: dict[int, str] = {}
    with open(p, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            r = json.loads(line)
            pid = int(r["seq"])
            path = str(r.get("path") or "")
            if r.get("unfit") and pid in valid_pids and path in valid_l4:
                out[pid] = path
    return out


def run_classify_subprocess(work_dir: str, concurrency: int, repair_log: str) -> int:
    env = dict(os.environ)
    env["CLUSTER_REPAIR_LOG"] = repair_log
    cmd = [sys.executable, os.path.join(HERE, "classify.py"), "--work", work_dir, "--concurrency", str(concurrency)]
    return subprocess.run(cmd, env=env).returncode


def run_l4_subprocess(work_dir: str, leaves_csv: str, concurrency: int, *, force: bool = False) -> int:
    cmd = [
        sys.executable,
        os.path.join(HERE, "l4_apply.py"),
        "--run",
        work_dir,
        "--leaves",
        leaves_csv,
        "--concurrency",
        str(concurrency),
        "--size",
        "60",
        "--min",
        "1",
    ]
    if force:
        cmd.append("--force")
    return subprocess.run(cmd).returncode


def _release_in_flight(backend: PGBackend, worker_id: str, pids: set[int], reason: str) -> None:
    """进程异常/中断/网关阻塞时把尚未落库的租约无损退回 pending（不消耗 cluster_attempts）。"""
    if not pids:
        return
    items = [{"problem_id": pid, "status": "pending", "error": reason[:500]} for pid in sorted(pids)]
    try:
        backend.fail_clusters(worker_id, items)
        print(f"  [lease] 已释放 {len(items)} 条在飞租约回 pending（原因：{reason}）", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"  WARN 释放 {len(items)} 条租约失败（等待服务端 lease 超时自动回收）：{exc}", file=sys.stderr)


def _restore_l4_in_flight(
    backend: PGBackend,
    worker_id: str,
    pids: set[int],
    orig_by_pid: dict[int, dict[str, Any]],
    reason: str,
    *,
    batch_size: int = 500,
) -> None:
    """L4 补钻中断/阻塞时，将已有合法 cluster_code 的在飞租约经 bind_clusters 恢复为 clustered（而非退回 pending）。"""
    if not pids:
        return
    restore_bindings: list[dict[str, Any]] = []
    no_code_pids: set[int] = set()
    for pid in sorted(pids):
        orig = orig_by_pid.get(pid) or {}
        orig_code = C.clean(orig.get("cluster_code"))
        if orig_code:
            b: dict[str, Any] = {
                "problem_id": pid,
                "cluster_code": orig_code,
                "is_edge": bool(orig.get("is_edge")),
            }
            if isinstance(orig.get("tags"), list):
                b["tags"] = orig["tags"]
            restore_bindings.append(b)
        else:
            no_code_pids.add(pid)

    if restore_bindings:
        try:
            backend.bind_clusters(restore_bindings, tree_id=None, cluster_version=None, batch_size=batch_size)
            print(f"  [lease] 已恢复 {len(restore_bindings)} 条 L4 在飞租约回 clustered（原因：{reason}）", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"  WARN 恢复 {len(restore_bindings)} 条 L4 租约回 clustered 失败，退回 pending：{exc}", file=sys.stderr)
            _release_in_flight(backend, worker_id, {int(b["problem_id"]) for b in restore_bindings}, reason)

    if no_code_pids:
        _release_in_flight(backend, worker_id, no_code_pids, reason)


# ---------------------------------------------------------------- whole-tree static build & publish
class _SampleBucket:
    """流式维护单个叶子的代表性抽样（与 cluster.py:sample 同口径：优先不同组件，按 problem_id 升序）。"""

    __slots__ = ("limit", "diverse", "seen_comps", "fallback")

    def __init__(self, limit: int):
        self.limit = limit
        self.diverse: list[dict[str, Any]] = []
        self.seen_comps: set[str] = set()
        self.fallback: list[dict[str, Any]] = []

    def add(self, rec: dict[str, Any]) -> None:
        if len(self.fallback) < self.limit:
            self.fallback.append(rec)
        comp = rec["component"]
        if len(self.diverse) < self.limit and comp not in self.seen_comps:
            self.seen_comps.add(comp)
            self.diverse.append(rec)

    def picked(self) -> list[dict[str, Any]]:
        out = list(self.diverse)
        have = {r["problem_id"] for r in out}
        for r in self.fallback:
            if len(out) >= self.limit:
                break
            if r["problem_id"] not in have:
                out.append(r)
                have.add(r["problem_id"])
        return out


def _sample_record_to_ref(rec: dict[str, Any], definition: str) -> dict[str, Any]:
    return {
        "seq": rec["problem_id"],
        "case_id": rec["case_id"],
        "bad_case_id": rec["bad_case_id"],
        "user_id": rec["user_id"],
        "session_id": rec["session_id"],
        "trace_id": rec["trace_id"],
        "batch_id": rec["batch_id"],
        "model": rec["model"],
        "src_rel": rec["attr_rel"],
        "scope": rec["scope"],
        "turn_index": rec["turn_index"],
        "problem_index": rec["problem_index"],
        "question": (rec["question"] or "")[:120],
        "problem_id": str(rec["problem_id"]),
        "severity": rec["severity"],
        "component": rec["component"],
        "label": rec["label"],
        "definition": (definition or "")[:160],
    }


def _write_syndrome(
    out_dir: str,
    inv: dict[str, Any],
    tree_doc: dict[str, Any],
    sess_mechs: dict[str, set[str]],
    sess_leaves: dict[str, set[str]],
    total_items: int,
) -> None:
    l2name = {k: v["name"] for k, v in inv["l2"].items()}
    combos: collections.Counter[tuple[str, ...]] = collections.Counter()
    pairs: collections.Counter[tuple[str, str]] = collections.Counter()
    for sid, ms in sess_mechs.items():
        combos[tuple(sorted(ms))] += 1
        leaves = sorted(sess_leaves.get(sid) or ())
        for i in range(len(leaves)):
            for j in range(i + 1, len(leaves)):
                pairs[(leaves[i], leaves[j])] += 1

    n_sess = len(sess_mechs)
    lines = [
        "# 会话级失效组合（syndrome）\n",
        f"- 会话总数：{n_sess:,}；平均每会话 {total_items / max(1, n_sess):.1f} 条问题",
        "- 组合 = 同一会话内出现的失效机制集合（L2）\n",
        "## 最常见机制组合\n",
        "| 组合 | 会话数 | 占比 |",
        "|---|---|---|",
    ]
    for ms, n in combos.most_common(15):
        lines.append(f"| {' + '.join(l2name.get(m, m) for m in ms)} | {n} | {n / max(1, n_sess):.0%} |")
    lines += ["\n## 最常同时出现的模式对\n", "| 模式 A | 模式 B | 共同会话 |", "|---|---|---|"]
    name_map: dict[str, str] = {}
    for l1 in tree_doc["tree"]["children"]:
        for l2 in l1["children"]:
            for l3 in l2["children"]:
                name_map[l3["id"]] = l3["name"]
    for (p1, p2), n in pairs.most_common(15):
        lines.append(f"| {p1} {name_map.get(p1, '')} | {p2} {name_map.get(p2, '')} | {n} |")
    with open(os.path.join(out_dir, "syndrome.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    C.jdump(
        {
            "combos": [{"mechanisms": list(ms), "sessions": n} for ms, n in combos.most_common(50)],
            "pairs": [{"a": p1, "b": p2, "sessions": n} for (p1, p2), n in pairs.most_common(50)],
        },
        os.path.join(out_dir, "syndrome.json"),
    )


def _write_manifest(out_dir: str, tree_doc: dict[str, Any], *, include_item_index: bool = False) -> dict[str, Any]:
    ver = load_version_doc()
    files = list(DELIVERABLE_MANIFEST_FILES)
    if include_item_index:
        files.append("item_index.jsonl")
    meta = tree_doc["meta"]
    root_node = tree_doc["tree"]
    man = {
        "bundle": meta["title"],
        "pipeline_version": ver,
        "generated_at": now_local().isoformat(timespec="seconds"),
        "dataset": {k: meta[k] for k in ("total_items", "total_traces", "total_sessions", "total_cases")},
        "tree": {
            "depth": meta["depth"],
            "level1": len(root_node["children"]),
            "level2": sum(len(c["children"]) for c in root_node["children"]),
            "level3": sum(len(l2["children"]) for l1 in root_node["children"] for l2 in l1["children"]),
            "level4": sum(
                len(l3.get("children", []))
                for l1 in root_node["children"]
                for l2 in l1["children"]
                for l3 in l2["children"]
            ),
        },
        "quality": {"edge_flagged": meta["edge_flagged"], "edge_rate": meta["edge_rate"]},
        "files": [
            {"name": fn, "bytes": os.path.getsize(os.path.join(out_dir, fn)), "sha256_16": sha16(os.path.join(out_dir, fn))}
            for fn in files
            if os.path.exists(os.path.join(out_dir, fn))
        ],
        "notes": [
            "主口径为会话数，条目数作附列。",
            "明细归属真源为 PostgreSQL 16 public.eval_problems（可由 bin/pg_cluster.py recall 直接召回）。",
            "每个叶子内嵌 samples，含 trace_id / session_id / problem_id，可回 PG + Zstd 还原现场。",
        ],
    }
    C.jdump(man, os.path.join(out_dir, "MANIFEST.json"))
    return man


def install_deliverables_to_disk(data_root: Path | str, model: str, release_tag: str, src_dir: str) -> str:
    """将 10 件静态交付物落盘至 <data_root>/cluster_tree/<model>/<release_tag>/ 并原子切换 current 软链。"""
    root_path = Path(data_root)
    artifact_rel_dir = f"cluster_tree/{model}/{release_tag}"
    dst_dir = root_path / artifact_rel_dir
    dst_dir.mkdir(parents=True, exist_ok=True)
    src = Path(src_dir)
    for fn in DELIVERABLE_FILES:
        fp = src / fn
        if fp.is_file():
            tmp_dst = dst_dir / f".{fn}.{os.getpid()}.tmp"
            shutil.copy2(fp, tmp_dst)
            os.replace(tmp_dst, dst_dir / fn)

    cur_link = root_path / "cluster_tree" / model / "current"
    tmp_link = root_path / "cluster_tree" / model / f".current.{os.getpid()}"
    if tmp_link.is_symlink() or tmp_link.exists():
        tmp_link.unlink()
    os.symlink(release_tag, tmp_link)
    os.replace(tmp_link, cur_link)
    return artifact_rel_dir


def build_tree_from_pg(
    backend: PGBackend,
    model: str,
    out_dir: str,
    *,
    write_item_index: bool = False,
    chart_font: str | None = None,
) -> dict[str, Any]:
    """流式遍历本地只读游标生成完整 10 件静态产物并执行严格自检（不走 200 条 HTTP 分页拉全库）。"""
    inv, tagdef, l4nodes = C.taxonomy()
    nodes_meta = {n["id"]: n for n in inv["nodes"]}
    leaf_tags = C.jload(os.path.join(ROOT, "taxonomy", "leaf_tags.json"), {}) or {}
    valid_codes = set(nodes_meta) | set(l4nodes)

    shutil.rmtree(out_dir, ignore_errors=True)
    os.makedirs(out_dir, exist_ok=True)

    path_count: collections.Counter[str] = collections.Counter()
    path_sessions: dict[str, set[str]] = collections.defaultdict(set)
    path_traces: dict[str, set[str]] = collections.defaultdict(set)
    path_sev: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    l3_samples: dict[str, _SampleBucket] = collections.defaultdict(lambda: _SampleBucket(5))
    l4_samples: dict[str, _SampleBucket] = collections.defaultdict(lambda: _SampleBucket(3))

    l1_sessions: dict[str, set[str]] = collections.defaultdict(set)
    l1_comps: dict[str, set[str]] = collections.defaultdict(set)
    l2_sessions: dict[tuple[str, str], set[str]] = collections.defaultdict(set)
    mech_count: collections.Counter[str] = collections.Counter()
    mech_sessions: dict[str, set[str]] = collections.defaultdict(set)
    mech_by_l1: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    tag_count: collections.Counter[str] = collections.Counter()
    tag_sessions: dict[str, set[str]] = collections.defaultdict(set)
    tag_by_l1: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)

    sess_mechs: dict[str, set[str]] = collections.defaultdict(set)
    sess_leaves: dict[str, set[str]] = collections.defaultdict(set)

    all_traces: set[str] = set()
    all_sessions: set[str] = set()
    all_cases: set[str] = set()
    total = 0
    edge_flagged = 0
    max_cutoff_req = ""
    max_cutoff_day = ""
    invalid_codes: collections.Counter[str] = collections.Counter()
    missing_identity_pids: list[int] = []

    idx_fh = open(os.path.join(out_dir, "item_index.jsonl"), "w", encoding="utf-8") if write_item_index else None
    try:
        for r in backend.iter_bound_problems(model):
            pid = int(r["problem_id"])
            code = C.clean(r.get("cluster_code")).strip()
            parts = code.split(".")
            if len(parts) not in (3, 4) or code not in valid_codes:
                invalid_codes[code or "<empty>"] += 1
                continue

            tid = C.clean(r.get("trace_id")).strip()
            sid = C.usable_sid(r.get("session_id")) or tid
            if not tid or not sid:
                if len(missing_identity_pids) < 20:
                    missing_identity_pids.append(pid)

            l1, l2 = parts[0], parts[1]
            l3 = ".".join(parts[:3])
            tool, _, _ = C.canon_component(C.clean(r.get("component")))
            sev = C.clean(r.get("severity")) or "?"
            rtime_iso = fmt_iso_utc(r.get("request_time"))
            biz_day = fmt_date_str(r.get("biz_day")) or rtime_iso[:10]
            if rtime_iso and rtime_iso > max_cutoff_req:
                max_cutoff_req = rtime_iso
            if biz_day and biz_day > max_cutoff_day:
                max_cutoff_day = biz_day

            cid = C.clean(r.get("case_id")) or tid
            batch_id = C.clean(r.get("batch_id")) or biz_day
            question = C.clean(r.get("question_text"))
            is_edge = bool(r.get("is_edge"))

            total += 1
            if is_edge:
                edge_flagged += 1
            all_traces.add(tid)
            all_sessions.add(sid)
            all_cases.add(cid)

            path_count[code] += 1
            path_sessions[code].add(sid)
            path_traces[code].add(tid)
            path_sev[code][sev] += 1

            l1_sessions[l1].add(sid)
            l1_comps[l1].add(tool)
            l2_sessions[(l1, l2)].add(sid)
            mech_count[l2] += 1
            mech_sessions[l2].add(sid)
            mech_by_l1[l2][l1] += 1

            tags = leaf_tags.get(l3, [])
            for t in tags:
                tag_count[t] += 1
                tag_sessions[t].add(sid)
                tag_by_l1[t][l1] += 1

            sess_mechs[sid].add(l2)
            sess_leaves[sid].add(l3)

            srec = {
                "problem_id": pid,
                "case_id": cid,
                "bad_case_id": C.bad_case_id("aime", question, rtime_iso),
                "user_id": C.clean(r.get("user_id")),
                "session_id": sid,
                "trace_id": tid,
                "batch_id": batch_id,
                "model": model,
                "scope": C.clean(r.get("scope") or "turn"),
                "turn_index": int(r.get("turn_index") or 0),
                "problem_index": int(r.get("problem_index") or 0),
                "question": question[:120],
                "severity": sev,
                "component": tool,
                "label": C.clean(r.get("label")),
                "attr_rel": C.clean(r.get("attr_rel")),
                "attr_offset": r.get("attr_offset"),
                "attr_len": r.get("attr_len"),
            }
            l3_samples[l3].add(srec)
            if len(parts) == 4:
                l4_samples[code].add(srec)

            if idx_fh is not None:
                idx_fh.write(
                    json.dumps(
                        {
                            "seq": pid,
                            "problem_id": pid,
                            "date": biz_day,
                            "request_time": rtime_iso,
                            "case_id": cid,
                            "bad_case_id": srec["bad_case_id"],
                            "user_id": srec["user_id"],
                            "session_id": sid,
                            "trace_id": tid,
                            "batch_id": batch_id,
                            "model": model,
                            "scope": srec["scope"],
                            "turn_index": srec["turn_index"],
                            "problem_index": srec["problem_index"],
                            "component": tool,
                            "label": srec["label"],
                            "severity": sev,
                            "path": code,
                            "edge": is_edge,
                            "tags": tags,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
    finally:
        if idx_fh is not None:
            idx_fh.close()

    if total == 0:
        raise RuntimeError(f"{model}: PG 中没有已绑定的有效 eval_problems，无法发布聚类树")

    sample_rows_by_pid: dict[int, dict[str, Any]] = {}
    for bkt in list(l3_samples.values()) + list(l4_samples.values()):
        for rec in bkt.picked():
            sample_rows_by_pid[rec["problem_id"]] = rec
    hydrated_samples = hydrate_problems_from_zst(list(sample_rows_by_pid.values()), backend.pread_attr)

    def def_of(pid: int) -> str:
        return C.clean((hydrated_samples.get(pid) or {}).get("definition"))

    def meta_for(nid: str) -> dict[str, Any]:
        if nid in nodes_meta:
            n = nodes_meta[nid]
            return {
                "name": n["name"],
                "plain": n.get("plain", ""),
                "definition": n.get("definition", ""),
                "include": n.get("include", ""),
                "exclude": n.get("exclude", ""),
                "components": n.get("components", []),
            }
        if nid in l4nodes:
            n = l4nodes[nid]
            return {
                "name": n["name"],
                "plain": n.get("plain", ""),
                "definition": n.get("definition", ""),
                "include": n.get("include", ""),
                "exclude": n.get("exclude", ""),
                "components": [],
            }
        return {"name": nid.split(".")[-1], "plain": "", "definition": "", "include": "", "exclude": "", "components": []}

    l4_by_l3: dict[str, list[str]] = collections.defaultdict(list)
    l3_by_l1_l2: dict[tuple[str, str], set[str]] = collections.defaultdict(set)
    l1_seen: set[str] = set()
    for p in path_count:
        ps = p.split(".")
        l1_seen.add(ps[0])
        l3_id = ".".join(ps[:3])
        l3_by_l1_l2[(ps[0], ps[1])].add(l3_id)
        if len(ps) == 4:
            l4_by_l3[l3_id].append(p)

    def build_l3(l3_id: str) -> dict[str, Any]:
        kids_ids = sorted(l4_by_l3.get(l3_id, ()), key=lambda x: (-path_count[x], x))
        base_cnt = path_count.get(l3_id, 0)
        tot_cnt = base_cnt + sum(path_count[k] for k in kids_ids)
        union_sess = set(path_sessions.get(l3_id, ()))
        union_traces = set(path_traces.get(l3_id, ()))
        sev_sum: collections.Counter[str] = collections.Counter(path_sev.get(l3_id, {}))
        for k in kids_ids:
            union_sess |= path_sessions[k]
            union_traces |= path_traces[k]
            sev_sum.update(path_sev[k])

        node = {
            "id": l3_id,
            "level": 3,
            **meta_for(l3_id),
            "count": tot_cnt,
            "sessions": len(union_sess),
            "traces": len(union_traces),
            "severity": dict(sev_sum),
            "share": round(tot_cnt / total, 4),
            "tags": leaf_tags.get(l3_id, []),
            "low_sample": tot_cnt < C.LOW_SAMPLE,
            "recall": f"python3 bin/pg_cluster.py recall --model {model} --node {l3_id}",
            "samples": [_sample_record_to_ref(rec, def_of(rec["problem_id"])) for rec in l3_samples[l3_id].picked()],
        }
        if kids_ids:
            children = []
            for k in kids_ids:
                kc = path_count[k]
                children.append(
                    {
                        "id": k,
                        "level": 4,
                        **meta_for(k),
                        "count": kc,
                        "sessions": len(path_sessions[k]),
                        "traces": len(path_traces[k]),
                        "severity": dict(path_sev[k]),
                        "share": round(kc / total, 4),
                        "share_within_l3": round(kc / max(1, tot_cnt), 3),
                        "low_sample": kc < C.LOW_SAMPLE,
                        "samples": [
                            _sample_record_to_ref(rec, def_of(rec["problem_id"])) for rec in l4_samples[k].picked()
                        ],
                    }
                )
            node["children"] = children
        return node

    l1_children = []
    for l1 in sorted(l1_seen):
        l2_children = []
        l1_total_cnt = 0
        for l2 in ("M1", "M2", "M3", "M4", "M5", "M6", "M7"):
            l3_ids = sorted(l3_by_l1_l2.get((l1, l2), ()))
            if not l3_ids:
                continue
            kids = [build_l3(i) for i in l3_ids]
            c = sum(k["count"] for k in kids)
            l1_total_cnt += c
            l2_children.append(
                {
                    "id": f"{l1}.{l2}",
                    "level": 2,
                    "name": inv["l2"][l2]["name"],
                    "mechanism": l2,
                    "definition": inv["l2"][l2]["definition"],
                    "count": c,
                    "share": round(c / total, 4),
                    "share_within_l1": 0.0,
                    "sessions": len(l2_sessions[(l1, l2)]),
                    "children": kids,
                }
            )
        for l2_node in l2_children:
            l2_node["share_within_l1"] = round(l2_node["count"] / max(1, l1_total_cnt), 4)
        l2_children.sort(key=lambda x: -x["count"])
        l1_children.append(
            {
                "id": l1,
                "level": 1,
                "name": inv["l1"][l1]["name"],
                "definition": inv["l1"][l1]["definition"],
                "count": l1_total_cnt,
                "share": round(l1_total_cnt / total, 4),
                "sessions": len(l1_sessions[l1]),
                "components": sorted(l1_comps[l1]),
                "children": l2_children,
            }
        )
    l1_children.sort(key=lambda x: -x["count"])

    tags_out = [
        {
            "tag": t,
            "name": tagdef.get(t, {}).get("name", t),
            "definition": tagdef.get(t, {}).get("definition", ""),
            "count": tag_count[t],
            "sessions": len(tag_sessions[t]),
            "share": round(tag_count[t] / total, 4),
            "by_l1": dict(tag_by_l1[t]),
        }
        for t in sorted(tag_count, key=lambda x: -tag_count[x])
    ]

    all_stages = sorted((k for k in inv["l1"] if k != "S0"), key=lambda s: int(s[1:]) if s[1:].isdigit() else 99)
    mech_out = []
    for m in ("M1", "M2", "M3", "M4", "M5", "M6", "M7"):
        if not mech_count[m]:
            continue
        mech_out.append(
            {
                "mechanism": m,
                "name": inv["l2"][m]["name"],
                "definition": inv["l2"][m].get("definition", ""),
                "count": mech_count[m],
                "share": round(mech_count[m] / total, 4),
                "sessions": len(mech_sessions[m]),
                "by_l1": {k: mech_by_l1[m][k] for k in all_stages if mech_by_l1[m][k]},
            }
        )

    sessions_all = backend.sessions_all_count(model)
    data_cutoff = max_cutoff_req or (f"{max_cutoff_day}T00:00:00+00:00" if max_cutoff_day else "")
    has_l4 = any(len(p.split(".")) == 4 for p in path_count)
    tree_doc = {
        "meta": {
            "title": "归因问题聚类树",
            "generated_at": now_local().isoformat(timespec="seconds"),
            "pipeline_version": pipeline_version(),
            "model": model,
            "source": "pg16",
            "unit": "原子归因问题条目（每条只归属一个链路 component）",
            "total_items": total,
            "total_traces": len(all_traces),
            "total_sessions": len(all_sessions),
            "total_cases": len(all_cases),
            "sessions_all": sessions_all,
            "depth": 4 if has_l4 else 3,
            "data_cutoff": data_cutoff,
            "edge_flagged": edge_flagged,
            "edge_rate": round(edge_flagged / max(1, total), 4),
            "axes": {
                "level_1": "环节：失败发生在链路哪一段（component 决定）",
                "level_2": "失效机制：动作错在哪一层（7 类统一口径，按 M1→M7 取最早失效点）",
                "level_3": "失效模式：可派工的动作级模式（互斥、穷尽）",
                "level_4": "细分变体：仅在满足三条准入时下钻",
            },
            "counting": "主口径 = 会话数（同一会话同一叶子计 1）；附列 = 条目数",
            "low_sample_threshold": C.LOW_SAMPLE,
            "low_sample_rule": "条目数低于阈值的叶子保留在树中用于定位，但不参与排名比较（统计不稳定）",
            "tags": "横切标签，一条可多标签，不改变树的互斥性",
            "traceability": {
                "principle": "每个叶子带 samples，每条带 trace_id + session_id + problem_id（真源为 PG 16 + 多帧 Zstd）",
                "recall_tool": f"python3 bin/pg_cluster.py recall --model {model} --node <id>",
            },
        },
        "tree": {
            "id": "root",
            "name": "归因聚类",
            "level": 0,
            "count": total,
            "share": 1.0,
            "sessions": len(all_sessions),
            "children": l1_children,
        },
        "mechanism_rollup": mech_out,
        "tag_rollup": tags_out,
    }
    C.jdump(tree_doc, os.path.join(out_dir, "cluster_tree.json"))

    with open(os.path.join(out_dir, "leaves.tsv"), "w", encoding="utf-8") as fh:
        fh.write("path\tl1\tl2\tname\titems\tsessions\tshare\ttags\n")
        for l1 in l1_children:
            for l2 in l1["children"]:
                for l3 in l2["children"]:
                    fh.write(
                        f"{l3['id']}\t{l1['name']}\t{l2['name']}\t{l3['name']}\t{l3['count']}\t"
                        f"{l3['sessions']}\t{l3['share']:.4f}\t{','.join(l3.get('tags', []))}\n"
                    )

    errs: list[str] = []
    seen_tree: collections.Counter[str] = collections.Counter()
    mism = 0
    if invalid_codes:
        errs.append(f"invalid cluster_code in PG: {dict(invalid_codes.most_common(10))}")
    if missing_identity_pids:
        errs.append(f"rows missing trace_id/session_id: problem_ids={missing_identity_pids[:5]}")
    if sum(x["count"] for x in l1_children) != total:
        errs.append("root sum mismatch")
    for l1 in l1_children:
        if sum(x["count"] for x in l1["children"]) != l1["count"]:
            errs.append(f"{l1['id']} sum mismatch")
        for l2 in l1["children"]:
            if sum(x["count"] for x in l2["children"]) != l2["count"]:
                errs.append(f"{l2['id']} sum mismatch")
            for l3 in l2["children"]:
                kids = l3.get("children") or []
                if kids:
                    ksum = sum(x["count"] for x in kids)
                    if ksum > l3["count"]:
                        errs.append(f"{l3['id']} children exceed parent ({ksum} > {l3['count']})")
                    for c in kids:
                        seen_tree[c["id"]] += c["count"]
                    if l3["count"] - ksum:
                        seen_tree[l3["id"]] += l3["count"] - ksum
                else:
                    seen_tree[l3["id"]] += l3["count"]
                if not l3["samples"]:
                    errs.append(f"{l3['id']} no samples")
                for s in l3["samples"]:
                    if not s.get("trace_id") or not s.get("session_id") or s.get("trace_id") not in all_traces:
                        mism += 1
                        errs.append(f"sample 缺可追溯信息：problem_id={s.get('problem_id')} trace={s.get('trace_id')!r}")
    if seen_tree != path_count:
        errs.append("tree leaf counts != PG path counts")

    verify_doc = {
        "leaves": len(seen_tree),
        "total": total,
        "locator_mismatch": mism,
        "errors": len(errs),
        "items": errs[:50],
    }
    C.jdump(verify_doc, os.path.join(out_dir, "verify.json"))
    if errs or mism:
        raise RuntimeError(f"{model} 校验失败：errors={len(errs)}, locator_mismatch={mism}, first={errs[:3]}")

    C.cmd_report(argparse.Namespace(out=out_dir))
    font = chart_font or os.environ.get("CLUSTER_CHART_FONT", "")
    C.cmd_chart(argparse.Namespace(out=out_dir, font=font))
    _write_syndrome(out_dir, inv, tree_doc, sess_mechs, sess_leaves, total)
    manifest_doc = _write_manifest(out_dir, tree_doc, include_item_index=write_item_index)

    return {
        "total_items": total,
        "total_traces": len(all_traces),
        "total_sessions": len(all_sessions),
        "leaves": len(seen_tree),
        "l4_leaves": sum(len(l3.get("children", [])) for l1 in l1_children for l2 in l1["children"] for l3 in l2["children"]),
        "edge_flagged": edge_flagged,
        "data_cutoff": data_cutoff,
        "verify": f"err={verify_doc['errors']},mismatch={verify_doc['locator_mismatch']}",
        "tree_doc": tree_doc,
        "verify_doc": verify_doc,
        "manifest_doc": manifest_doc,
    }


def publish_model(
    backend: PGBackend,
    model: str,
    *,
    release_tag: str | None = None,
    rebind_all: bool = False,
    bind_batch_size: int = 500,
    dry_run: bool = False,
    reason: str = "manual",
) -> dict[str, Any]:
    t0 = time.monotonic()
    ver = pipeline_version()
    tag = release_tag or f"v{ver}_{now_local().strftime('%Y%m%d')}"
    stage_dir = os.path.join(ROOT, "runs", "_pg_publish", model, "out")
    print(f"  [publish] {model}: 本地只读游标聚合 PG 有效条目 -> {stage_dir}（tag={tag}，reason={reason}）")
    agg = build_tree_from_pg(backend, model, stage_dir, write_item_index=rebind_all)
    pub_res: dict[str, Any] = {"dry_run": True, "release_tag": tag}
    rebound = 0
    if not dry_run:
        artifact_rel_dir = install_deliverables_to_disk(backend.data_root, model, tag, stage_dir)
        pub_res = backend.publish_cluster_tree(
            model=model,
            tree_doc=agg["tree_doc"],
            release_tag=tag,
            verify_doc=agg["verify_doc"],
            manifest_doc=agg["manifest_doc"],
            artifact_rel_dir=artifact_rel_dir,
            set_current=True,
        )
        if rebind_all:
            idx_path = os.path.join(stage_dir, "item_index.jsonl")
            batch: list[dict[str, Any]] = []
            tree_id = pub_res.get("tree_id")
            with open(idx_path, encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    r = json.loads(line)
                    batch.append(
                        {
                            "problem_id": int(r["problem_id"]),
                            "cluster_code": r["path"],
                            "is_edge": bool(r.get("edge")),
                            "tags": list(r.get("tags") or []),
                        }
                    )
                    if len(batch) >= bind_batch_size:
                        rebound += backend.bind_clusters(
                            batch,
                            tree_id=tree_id,
                            cluster_version=ver,
                            batch_size=bind_batch_size,
                        )["updated"]
                        batch.clear()
            if batch:
                rebound += backend.bind_clusters(
                    batch,
                    tree_id=tree_id,
                    cluster_version=ver,
                    batch_size=bind_batch_size,
                )["updated"]
        print(
            f"  [publish] {model}: 已发版 tag={pub_res.get('release_tag', tag)} "
            f"tree_id={pub_res.get('tree_id')} nodes={pub_res.get('nodes')} "
            f"dir={artifact_rel_dir} rebound={rebound}"
        )
        append_ledger(
            {
                "at": now_local().isoformat(timespec="seconds"),
                "channel": "aime",
                "tree": model,
                "mode": "pg_publish",
                "reason": reason,
                "release_tag": pub_res.get("release_tag", tag),
                "tree_id": pub_res.get("tree_id"),
                "items": agg["total_items"],
                "delta": rebound,
                "elapsed_s": int(time.monotonic() - t0),
                "verify": agg["verify"],
                "version": ver,
            }
        )
    else:
        print(f"  [publish][dry-run] {model}: items={agg['total_items']} leaves={agg['leaves']} {agg['verify']}（未落盘、未调 POST /clusters/publish）")
    agg_summary = {k: v for k, v in agg.items() if k not in ("tree_doc", "verify_doc", "manifest_doc")}
    return {"agg": agg_summary, "publish": pub_res, "rebound": rebound}


def should_daily_publish(
    backend: PGBackend,
    model: str,
    daily_publish_hour: int,
    *,
    bound_count: int | None = None,
    now_dt: datetime.datetime | None = None,
) -> tuple[bool, str]:
    """纯 HTTP 判断当日定时窗口（默认 CST 04:00 起）是否需要自动发版。"""
    if daily_publish_hour < 0:
        return False, ""
    now_dt = now_dt or now_local()
    if now_dt.hour < daily_publish_hour:
        return False, ""
    ver = pipeline_version()
    today_tag = f"v{ver}_{now_dt.strftime('%Y%m%d')}"
    cur = backend.current_tree_info(model, include_nodes=False)
    if cur is None:
        return True, "initial-tree"
    if str(cur.get("release_tag") or "") != today_tag:
        if str(cur.get("version") or "") != ver:
            return True, "version-upgrade"
        if bound_count is None:
            stats = backend.model_cluster_stats([model]).get(model) or {}
            bound_count = int(stats.get("bound") or 0)
        if bound_count > 0 and bound_count != int(cur.get("total_items") or 0):
            return True, "daily-window"
        # 即使重评替换后总数恰好相等，若当日尚未发版且距离上次发版已跨自然日，也允许有数据时刷新
        gen_str = str(cur.get("generated_at") or "")
        if bound_count > 0 and gen_str[:10] < now_dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d"):
            return True, "daily-window"
    return False, ""


# ---------------------------------------------------------------- incremental & backfill-l4 (Pure HTTP)
def run_incremental_model(
    backend: PGBackend,
    model: str,
    *,
    worker_id: str | None = None,
    limit: int = 5000,
    claim_batch_size: int = 500,
    lease_seconds: int = 1800,
    include_payload: bool = True,
    concurrency: int = 4,
    chunk_size: int = 60,
    l4_leaves: list[str] | None = None,
    bind_batch_size: int = 500,
    dry_run: bool = False,
    no_bind: bool = False,
    auto_publish_new_leaf: bool = True,
    daily_publish_hour: int = -1,
    classify_runner=run_classify_subprocess,
    l4_runner=run_l4_subprocess,
    gateway_checker=CL.healthy_gateways,
    s13_llm_caller=None,
) -> dict[str, Any]:
    """全 HTTP 租约驱动的单模型增量聚类：claim(l3) → fail(unregistered) → L3+L4 → bind → 自动发版检查。"""
    t0 = time.monotonic()
    ver = pipeline_version()
    wid = worker_id or default_worker_id()
    repair_log = os.environ.get("CLUSTER_REPAIR_LOG", os.path.join(ROOT, "logs", "missing_leaf_aime.jsonl"))
    rep_base = repair_log_count(repair_log)

    print(f"\n=== {model} (Data Core HTTP incremental, worker={wid}) ===")
    if dry_run:
        stats = backend.model_cluster_stats([model]).get(model) or {}
        print(
            f"  [dry-run] 只读查询 monitor/summary：total={stats.get('total', 0)} "
            f"bound={stats.get('bound', 0)} pending={stats.get('pending', 0)}（不调用 /clusters/claim）"
        )
        return {
            "model": model,
            "status": "dry_run",
            "fetched": 0,
            "pending": int(stats.get("pending") or 0),
            "bound": 0,
            "rc": 0,
        }

    inv, _, l4nodes = C.taxonomy()
    valid_l3 = {n["id"] for n in inv["nodes"]}
    valid_l4 = set(l4nodes)
    leaf_tags = C.jload(os.path.join(ROOT, "taxonomy", "leaf_tags.json"), {}) or {}
    active_l4_leaves = (
        l4_registry.effective_l4_leaves(l4_leaves, data_root=backend.data_root)
        if l4_leaves
        else []
    )
    l4_target_set = set(active_l4_leaves)

    cur_tree = backend.current_tree_info(model, include_nodes=True)
    tree_id = int(cur_tree["tree_id"]) if cur_tree else None
    existing_node_codes: set[str] = set(cur_tree["node_codes"]) if cur_tree else set()

    total_fetched = 0
    total_valid = 0
    total_unregistered = 0
    total_failed_rows = 0
    total_classified = 0
    total_l4_upgraded = 0
    total_s13_items = 0
    total_s13_traces = 0
    total_bound = 0
    total_changes = 0
    all_unregistered: list[dict[str, Any]] = []
    new_leaf_codes: set[str] = set()
    partial_issue = False
    blocked = False
    gw_verified = False
    gateways_cache: list[str] = []

    max_total = int(limit) if limit and limit > 0 else 0
    per_claim = max(1, min(int(claim_batch_size), 2000))
    batch_idx = 0

    while True:
        if max_total > 0 and total_fetched >= max_total:
            break
        want = min(per_claim, max_total - total_fetched) if max_total > 0 else per_claim
        rows = backend.claim_clusters(
            model,
            worker_id=wid,
            mode="l3",
            limit=want,
            lease_seconds=lease_seconds,
            include_payload=include_payload,
        )
        if not rows:
            break

        batch_idx += 1
        total_fetched += len(rows)
        in_flight: set[int] = {int(r["problem_id"]) for r in rows}
        prev_sigint = signal.getsignal(signal.SIGINT)
        prev_sigterm = signal.getsignal(signal.SIGTERM)

        def _on_term(signum, _frame):
            raise SystemExit(128 + signum)

        try:
            try:
                signal.signal(signal.SIGINT, _on_term)
                signal.signal(signal.SIGTERM, _on_term)
            except ValueError:
                pass  # 非主线程单测跳过信号注册

            print(
                f"  [批次 {batch_idx}] 领取租约 {len(rows)} 条"
                f"（include_payload={include_payload}，lease={lease_seconds}s）"
            )
            hydrated = hydrate_claimed_rows(rows, backend)
            final_answers = hydrate_trace_signals_ro(rows, backend)
            valid_items, unregistered = build_delta_items(rows, hydrated, channel="aime", final_answers=final_answers)

            # 1. 未登记组件毒丸立即显式上报 clusters/fail(status="unregistered") 隔离
            if unregistered:
                partial_issue = True
                total_unregistered += len(unregistered)
                all_unregistered.extend(unregistered)
                unreg_fail_items = [
                    {
                        "problem_id": int(u["problem_id"]),
                        "status": "unregistered",
                        "error": f"unregistered component: {u['component_raw'] or '<empty>'}",
                    }
                    for u in unregistered
                ]
                if not no_bind:
                    backend.fail_clusters(wid, unreg_fail_items)
                    in_flight -= {int(u["problem_id"]) for u in unregistered}
                uniq = sorted({u["component_raw"] for u in unregistered})
                action_note = "[--no-bind] 跳过上报，稍后退回 pending" if no_bind else "已上报 clusters/fail(unregistered)"
                print(
                    f"  WARN 隔离未登记组件 {len(unregistered)} 条（{len(uniq)} 种：{', '.join(uniq[:5])}）"
                    f" -> {action_note}",
                    file=sys.stderr,
                )

            if not valid_items:
                if no_bind and in_flight:
                    _release_in_flight(backend, wid, in_flight, "no-bind release")
                    in_flight.clear()
                if no_bind or len(rows) < want:
                    break
                continue

            total_valid += len(valid_items)
            # 1b. Trace-level S13 异常生成前置拦截（L1 规则 + L2 灰区核验）
            s13_assign, normal_items, s13_stats, s13_blocked, gw_verified, gateways_cache = intercept_s13_items(
                valid_items,
                gateway_checker=gateway_checker,
                gw_verified=gw_verified,
                gateways=gateways_cache,
                enable_gray_llm=True,
                s13_llm_caller=s13_llm_caller,
            )
            if s13_blocked:
                print("  BLOCKED 归类网关全部不可达（S13 灰区核验），释放当前批次租约回 pending", file=sys.stderr)
                _release_in_flight(backend, wid, in_flight, "gateway blocked")
                in_flight.clear()
                blocked = True
                break
            if s13_assign:
                total_s13_items += s13_stats["intercepted_items"]
                total_s13_traces += s13_stats["l1_traces"] + s13_stats["l2_traces"]
                print(
                    f"  S13 前置拦截：{s13_stats['intercepted_items']} 条 / "
                    f"{s13_stats['l1_traces'] + s13_stats['l2_traces']} traces"
                    f"（L1规则={s13_stats['l1_traces']}, L2灰区确认={s13_stats['l2_traces']}）"
                )

            item_by_pid = {int(it["problem_id"]): it for it in valid_items}
            l3_map: dict[int, tuple[str, bool]] = {}
            l4_overlay: dict[int, tuple[str, bool]] = {}

            if normal_items:
                # 2. 有待走常规 L3 归类条目才探活归类网关；不可达则立刻无损退租(pending)
                if not gw_verified:
                    gateways_cache = gateway_checker()
                    if not gateways_cache:
                        print("  BLOCKED 归类网关全部不可达，释放当前批次租约回 pending", file=sys.stderr)
                        _release_in_flight(backend, wid, in_flight, "gateway blocked")
                        in_flight.clear()
                        blocked = True
                        break
                    gw_verified = True

                delta_dir = os.path.join(ROOT, "runs", "_pg_delta", model)
                n_chunks = write_delta_workdir(delta_dir, normal_items, chunk_size=chunk_size)
                print(f"  合法待归类 {len(normal_items)} 条 -> {n_chunks} 片（chunk_size={chunk_size}）")

                cls_rc = classify_runner(delta_dir, concurrency, repair_log)
                unresolved_map: dict[int, dict[str, Any]] = {}
                if cls_rc != 0:
                    partial_issue = True
                    unresolved_map = collect_unresolved_details(delta_dir)
                    saved = archive_unresolved_files(delta_dir, model)
                    print(
                        f"  WARN classify 返回 rc={cls_rc}（已留痕 {len(saved)} 份，失败条目将上报 clusters/fail，其余合法分片继续回填）",
                        file=sys.stderr,
                    )

                normal_pids = {int(it["problem_id"]) for it in normal_items}
                l3_map = collect_l3_assignments(delta_dir, normal_pids, valid_l3)

                # 3. 分类失败条目细分上报：明确缺叶 nofit -> max_attempts=1 立即隔离；瞬时异常 -> max_attempts=3 自动重试
                missing_pids = sorted(normal_pids - set(l3_map))
                if missing_pids:
                    partial_issue = True
                    total_failed_rows += len(missing_pids)
                    fail_items = []
                    for pid in missing_pids:
                        urec = unresolved_map.get(pid) or {}
                        if urec.get("repair") == "none":
                            fail_items.append(
                                {
                                    "problem_id": pid,
                                    "status": "failed",
                                    "max_attempts": 1,
                                    "error": f"missing_leaf(nofit): model_path={urec.get('model_path', '')} {urec.get('error', '')}"[:500],
                                }
                            )
                        else:
                            fail_items.append(
                                {
                                    "problem_id": pid,
                                    "status": "failed",
                                    "max_attempts": 3,
                                    "error": str(urec.get("error") or "classify chunk failed")[:500],
                                }
                            )
                    if not no_bind:
                        backend.fail_clusters(wid, fail_items)
                        in_flight -= set(missing_pids)
                        print(f"  WARN {len(missing_pids)} 条未获合法 L3 判定 -> 已上报 clusters/fail", file=sys.stderr)
                    else:
                        print(f"  WARN {len(missing_pids)} 条未获合法 L3 判定 -> [--no-bind] 跳过上报", file=sys.stderr)

                # 4. L4 下钻（仅命中目标父叶的条目）
                l4_hits = [pid for pid, (path, _) in l3_map.items() if path in l4_target_set]
                if l4_hits and active_l4_leaves:
                    print(f"  L4 下钻：命中 {len(l4_hits)} 条 -> 调 l4_apply.py（并发 {concurrency}）")
                    l4_rc = l4_runner(delta_dir, ",".join(active_l4_leaves), concurrency, force=False)
                    if l4_rc != 0:
                        print(f"  WARN l4_apply 返回 rc={l4_rc}，未成功下钻条目暂以 3 段路径回填", file=sys.stderr)
                    l4_overlay = collect_l4_overlay(delta_dir, normal_pids, valid_l4)
                    total_l4_upgraded += len(l4_overlay)
                    print(f"  L4 覆盖：{len(l4_overlay)}/{len(l4_hits)} 条升至 4 段")
                    if not no_bind:
                        unfit_map = collect_l4_unfit(delta_dir, normal_pids, valid_l4)
                        if unfit_map:
                            unfit_recs = []
                            for upid, upath in sorted(unfit_map.items()):
                                uit = item_by_pid.get(upid) or {}
                                unfit_recs.append(
                                    {
                                        "problem_id": upid,
                                        "model": model,
                                        "leaf": ".".join(upath.split(".")[:3]),
                                        "assigned_path": upath,
                                        "session_id": uit.get("session_id") or "",
                                        "component": uit.get("component") or "",
                                        "label": uit.get("label") or "",
                                        "definition": uit.get("definition") or "",
                                        "reason": uit.get("reason") or "",
                                    }
                                )
                            l4_registry.append_unfit_candidates(unfit_recs, data_root=backend.data_root)
                            print(f"  L4 装不下信号：记录 {len(unfit_recs)} 条候选样本至 l4_unfit_candidates.jsonl")
            else:
                delta_dir = None

            final_assign: dict[int, tuple[str, bool]] = dict(s13_assign)
            final_assign.update(l3_map)
            for pid, (l4_path, l4_edge) in l4_overlay.items():
                if pid in final_assign:
                    final_assign[pid] = (l4_path, bool(final_assign[pid][1] or l4_edge))

            if not final_assign:
                if no_bind and in_flight:
                    _release_in_flight(backend, wid, in_flight, "no-bind release")
                    in_flight.clear()
                if no_bind or len(rows) < want:
                    break
                continue

            bindings: list[dict[str, Any]] = []
            max_cutoff = ""
            for pid in sorted(final_assign):
                code, is_edge = final_assign[pid]
                l3_code = ".".join(code.split(".")[:3])
                bindings.append(
                    {
                        "problem_id": pid,
                        "cluster_code": code,
                        "is_edge": bool(is_edge),
                        "tags": leaf_tags.get(l3_code, []),
                    }
                )
                rt = item_by_pid[pid].get("request_time_iso") or ""
                if rt and rt > max_cutoff:
                    max_cutoff = rt
                if code not in existing_node_codes:
                    new_leaf_codes.add(code)
                if l3_code not in existing_node_codes:
                    new_leaf_codes.add(l3_code)

            total_classified += len(bindings)
            if no_bind:
                print(f"  [--no-bind] 已完成分类 {len(bindings)} 条（L4={len(l4_overlay)}），释放租约回 pending")
                _release_in_flight(backend, wid, in_flight, "no-bind release")
                in_flight.clear()
            else:
                bind_stats = backend.bind_clusters(
                    bindings,
                    tree_id=tree_id,
                    cluster_version=ver,
                    data_cutoff=max_cutoff or None,
                    batch_size=bind_batch_size,
                )
                in_flight -= {int(b["problem_id"]) for b in bindings}
                total_bound += bind_stats["updated"]
                total_changes += bind_stats["changes_emitted"]
                print(
                    f"  回填 PG：提交 {len(bindings)} 条 -> updated={bind_stats['updated']}, "
                    f"changes_emitted={bind_stats['changes_emitted']}, cutoff={max_cutoff or '-'}"
                )
                if delta_dir and not partial_issue:
                    shutil.rmtree(delta_dir, ignore_errors=True)

            if no_bind or len(rows) < want:
                break
        except BaseException as exc:  # noqa: BLE001
            _release_in_flight(backend, wid, in_flight, f"interrupted: {type(exc).__name__}: {exc}")
            in_flight.clear()
            raise
        finally:
            try:
                signal.signal(signal.SIGINT, prev_sigint)
                signal.signal(signal.SIGTERM, prev_sigterm)
            except ValueError:
                pass
            if in_flight:
                _release_in_flight(backend, wid, in_flight, "unhandled leftover lease")
                in_flight.clear()

    if all_unregistered:
        unreg_path = write_unregistered_log(model, all_unregistered)
        print(f"  未登记组件明细已写入 {unreg_path}（补登记后运行 python3 bin/pg_cluster.py requeue --model {model}）", file=sys.stderr)

    if blocked:
        return {"model": model, "status": "blocked", "fetched": total_fetched, "bound": total_bound, "rc": 3}

    # 无新增待聚条目（或仅隔离毒丸后）：仍检查每日发版窗口
    if total_fetched == 0:
        print("  无可领取待聚类条目（pending = 0），跳过")
        pub_triggered = False
        stats_after = backend.model_cluster_stats([model]).get(model) or {}
        if not no_bind:
            need_pub, reason = should_daily_publish(
                backend, model, daily_publish_hour, bound_count=int(stats_after.get("bound") or 0)
            )
            if need_pub:
                publish_model(backend, model, reason=reason)
                pub_triggered = True
        append_ledger(
            {
                "at": now_local().isoformat(timespec="seconds"),
                "channel": "aime",
                "tree": model,
                "mode": "pg_incremental",
                "items": int(stats_after.get("bound") or 0),
                "delta": 0,
                "elapsed_s": int(time.monotonic() - t0),
                "verify": "noop",
                "version": ver,
            }
        )
        return {"model": model, "status": "noop", "fetched": 0, "bound": 0, "published": pub_triggered, "rc": 0}

    pub_triggered = False
    stats_after = backend.model_cluster_stats([model]).get(model) or {}
    if not no_bind:
        if auto_publish_new_leaf and new_leaf_codes and total_bound > 0:
            print(
                f"  检测到首次命中节点 {sorted(new_leaf_codes)[:6]}（共 {len(new_leaf_codes)} 个），自动触发整树发版以同步 cluster_nodes"
            )
            publish_model(backend, model, reason=f"new-leaf:{len(new_leaf_codes)}")
            pub_triggered = True
        else:
            need_pub, reason = should_daily_publish(
                backend, model, daily_publish_hour, bound_count=int(stats_after.get("bound") or 0)
            )
            if need_pub:
                publish_model(backend, model, reason=reason)
                pub_triggered = True

    rep_ok, rep_nofit = repair_log_delta(repair_log, rep_base)
    row_ledger: dict[str, Any] = {
        "at": now_local().isoformat(timespec="seconds"),
        "channel": "aime",
        "tree": model,
        "mode": "pg_incremental",
        "items": int(stats_after.get("bound") or 0),
        "delta": total_bound,
        "changes": total_changes,
        "l4_upgraded": total_l4_upgraded,
        "elapsed_s": int(time.monotonic() - t0),
        "verify": "partial" if partial_issue else "ok",
        "version": ver,
    }
    if rep_ok or rep_nofit:
        row_ledger["repaired"], row_ledger["nofit"] = rep_ok, rep_nofit
    if total_unregistered:
        row_ledger["unregistered"] = total_unregistered
    if total_failed_rows:
        row_ledger["failed"] = total_failed_rows
    if total_s13_items:
        row_ledger["s13_items"] = total_s13_items
        row_ledger["s13_traces"] = total_s13_traces
    append_ledger(row_ledger)

    return {
        "model": model,
        "status": "partial_failed" if partial_issue else ("classified_no_bind" if no_bind else "ok"),
        "fetched": total_fetched,
        "valid": total_valid,
        "unregistered": total_unregistered,
        "failed": total_failed_rows,
        "classified": total_classified,
        "s13_traces": total_s13_traces,
        "s13_items": total_s13_items,
        "l4_upgraded": total_l4_upgraded,
        "bound": total_bound,
        "changes_emitted": total_changes,
        "published": pub_triggered,
        "rc": 1 if partial_issue else 0,
    }


def _fetch_force_l4_batch_ro(
    backend: PGBackend,
    model: str,
    leaves: list[str],
    after_pid: int,
    limit: int,
) -> list[dict[str, Any]] | None:
    """使用只读单调游标拉取下一批待强制重钻 L4 的问题；无本地 RO 能力时返回 None。"""
    if not hasattr(backend, "connect_ro"):
        return None
    exact = list(leaves)
    prefixes = [f"{lf}.%" for lf in leaves]
    try:
        with backend.connect_ro("aime_cluster_l4_force_ro") as conn:
            rows = conn.execute(
                """
                SELECT
                    p.problem_id, p.component, p.label, p.cluster_code, p.is_edge,
                    p.scope, p.turn_index, p.problem_index,
                    o.attr_offset, o.attr_len, pf.rel_path AS attr_rel,
                    i.session_id
                FROM public.eval_problems p
                JOIN public.eval_outputs o ON o.output_id = p.output_id AND o.is_latest = TRUE
                JOIN public.eval_inputs i ON i.input_id = p.input_id AND NOT i.is_deleted
                LEFT JOIN public.pack_files pf ON pf.file_id = o.attr_file_id
                WHERE p.model = %s
                  AND p.problem_id > %s
                  AND (p.cluster_code = ANY(%s) OR p.cluster_code LIKE ANY(%s))
                ORDER BY p.problem_id ASC
                LIMIT %s
                """,
                (model, int(after_pid), exact, prefixes, int(limit)),
            ).fetchall()
    except Exception:
        return None
    return [dict(r) for r in rows]


def run_backfill_l4_model(
    backend: PGBackend,
    model: str,
    leaves: list[str],
    *,
    worker_id: str | None = None,
    force: bool = False,
    limit: int = 5000,
    claim_batch_size: int = 500,
    lease_seconds: int = 1800,
    include_payload: bool = True,
    concurrency: int = 4,
    bind_batch_size: int = 500,
    dry_run: bool = False,
    l4_runner=run_l4_subprocess,
    gateway_checker=CL.healthy_gateways,
) -> dict[str, Any]:
    """L4 补钻与强制重钻（增量走 HTTP 租约，force=True 优先单调 RO 游标防死循环并去重兜底）。"""
    wid = worker_id or default_worker_id()
    print(f"\n=== {model} (Data Core HTTP backfill-l4: {','.join(leaves)}, worker={wid}) ===")
    if dry_run:
        rows = backend.query_clusters(models=[model], group_by="l4", limit=2000)
        l3_only = sum(int(r.get("problem_cnt") or 0) for r in rows if r.get("l3_leaf") in leaves and not r.get("l4_subleaf"))
        print(f"  [dry-run] 只读估算目标父叶未下钻条目（来自 stats_daily_cluster）：{l3_only} 条（不调用 /clusters/claim）")
        return {"model": model, "candidates": l3_only, "bound": 0, "rc": 0}

    _, _, l4nodes = C.taxonomy()
    valid_l4 = set(l4nodes)
    leaf_tags = C.jload(os.path.join(ROOT, "taxonomy", "leaf_tags.json"), {}) or {}
    cur_tree = backend.current_tree_info(model, include_nodes=False)
    tree_id = int(cur_tree["tree_id"]) if cur_tree else None

    total_candidates = 0
    total_bound = 0
    max_total = int(limit) if limit and limit > 0 else 0
    per_claim = max(1, min(int(claim_batch_size), 2000))
    gw_verified = False
    after_pid = 0
    seen_pids: set[int] = set()

    while True:
        if max_total > 0 and total_candidates >= max_total:
            break
        want = min(per_claim, max_total - total_candidates) if max_total > 0 else per_claim
        ro_cursor_mode = False
        rows: list[dict[str, Any]]
        if force:
            ro_rows = _fetch_force_l4_batch_ro(backend, model, leaves, after_pid, want)
            if ro_rows is not None:
                ro_cursor_mode = True
                rows = ro_rows
                if not rows:
                    break
                after_pid = max(int(r["problem_id"]) for r in rows)
                raw_len = len(rows)
            else:
                raw_rows = backend.claim_clusters(
                    model,
                    worker_id=wid,
                    mode="l4",
                    l3_leaves=leaves,
                    force_l4=True,
                    limit=want,
                    lease_seconds=lease_seconds,
                    include_payload=include_payload,
                )
                raw_len = len(raw_rows)
                rows = [r for r in raw_rows if int(r["problem_id"]) not in seen_pids]
                if not rows:
                    break
        else:
            raw_rows = backend.claim_clusters(
                model,
                worker_id=wid,
                mode="l4",
                l3_leaves=leaves,
                force_l4=False,
                limit=want,
                lease_seconds=lease_seconds,
                include_payload=include_payload,
            )
            raw_len = len(raw_rows)
            rows = raw_rows
            if not rows:
                break

        seen_pids.update(int(r["problem_id"]) for r in rows)
        orig_by_pid = {int(r["problem_id"]): r for r in rows}
        total_candidates += len(rows)
        in_flight = set() if ro_cursor_mode else {int(r["problem_id"]) for r in rows}

        try:
            if not gw_verified:
                if not gateway_checker():
                    print("  BLOCKED 归类网关全部不可达，恢复 L4 在飞租约回 clustered", file=sys.stderr)
                    _restore_l4_in_flight(backend, wid, in_flight, orig_by_pid, "l4 gateway blocked", batch_size=bind_batch_size)
                    in_flight.clear()
                    return {"model": model, "candidates": total_candidates, "bound": total_bound, "rc": 3}
                gw_verified = True

            hydrated = hydrate_claimed_rows(rows, backend)
            work_dir = os.path.join(ROOT, "runs", "_pg_l4", model)
            shutil.rmtree(work_dir, ignore_errors=True)
            os.makedirs(os.path.join(work_dir, "assign"), exist_ok=True)

            valid_pids: set[int] = set()
            edge_old: dict[int, bool] = {}
            with (
                open(os.path.join(work_dir, "items.jsonl"), "w", encoding="utf-8") as ifh,
                open(os.path.join(work_dir, "assign", "base.out.jsonl"), "w", encoding="utf-8") as afh,
            ):
                for r in rows:
                    pid = int(r["problem_id"])
                    prob = hydrated.get(pid) or {}
                    tool, _, _ = C.canon_component(C.clean(r.get("component") or prob.get("component")))
                    valid_pids.add(pid)
                    edge_old[pid] = bool(r.get("is_edge"))
                    ifh.write(
                        json.dumps(
                            {
                                "seq": pid,
                                "component": tool,
                                "label": C.clean(r.get("label") or prob.get("label")),
                                "definition": C.clean(prob.get("definition")),
                                "reason": C.clean(prob.get("reason")),
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                    afh.write(
                        json.dumps(
                            {"seq": pid, "path": C.clean(r.get("cluster_code")), "edge": bool(r.get("is_edge"))},
                            ensure_ascii=False,
                        )
                        + "\n"
                    )

            print(f"  待补钻 L4 条目：{len(valid_pids)} 条" + (f"（after_pid={after_pid}）" if ro_cursor_mode else ""))
            l4_runner(work_dir, ",".join(leaves), concurrency, force=force)
            overlay = collect_l4_overlay(work_dir, valid_pids, valid_l4)
            unfit_map = collect_l4_unfit(work_dir, valid_pids, valid_l4)
            if unfit_map:
                by_pid = {int(r["problem_id"]): r for r in rows}
                unfit_recs = []
                for upid, upath in sorted(unfit_map.items()):
                    raw_r = by_pid.get(upid) or {}
                    prob = hydrated.get(upid) or {}
                    tool, _, _ = C.canon_component(C.clean(raw_r.get("component") or prob.get("component")))
                    unfit_recs.append(
                        {
                            "problem_id": upid,
                            "model": model,
                            "leaf": ".".join(upath.split(".")[:3]),
                            "assigned_path": upath,
                            "session_id": C.clean(raw_r.get("session_id") or prob.get("session_id")),
                            "component": tool or C.clean(raw_r.get("component")),
                            "label": C.clean(raw_r.get("label") or prob.get("label")),
                            "definition": C.clean(prob.get("definition")),
                            "reason": C.clean(prob.get("reason")),
                        }
                    )
                l4_registry.append_unfit_candidates(unfit_recs, data_root=backend.data_root)
                print(f"  L4 装不下信号：记录 {len(unfit_recs)} 条候选样本至 l4_unfit_candidates.jsonl")

            if overlay:
                bindings = [
                    {
                        "problem_id": pid,
                        "cluster_code": code,
                        "is_edge": bool(l4_edge) if force else bool(edge_old.get(pid, False) or l4_edge),
                        "tags": leaf_tags.get(".".join(code.split(".")[:3]), []),
                    }
                    for pid, (code, l4_edge) in sorted(overlay.items())
                ]
                stats = backend.bind_clusters(
                    bindings,
                    tree_id=tree_id,
                    cluster_version=pipeline_version(),
                    batch_size=bind_batch_size,
                )
                in_flight -= set(overlay)
                total_bound += stats["updated"]
                print(f"  L4 回填：提交 {len(bindings)} 条 -> updated={stats['updated']}, changes={stats['changes_emitted']}")

            unmatched = sorted(in_flight)
            if unmatched:
                backend.fail_clusters(
                    wid,
                    [{"problem_id": pid, "status": "failed", "max_attempts": 3, "error": "l4_apply produced no 4-seg path"} for pid in unmatched],
                )
                in_flight.clear()
                print(f"  WARN {len(unmatched)} 条未产出 4 段路径，已上报 clusters/fail", file=sys.stderr)

            shutil.rmtree(work_dir, ignore_errors=True)
            if raw_len < want:
                break
        except BaseException as exc:  # noqa: BLE001
            _restore_l4_in_flight(backend, wid, in_flight, orig_by_pid, f"l4 interrupted: {type(exc).__name__}: {exc}", batch_size=bind_batch_size)
            in_flight.clear()
            raise

    if total_candidates == 0:
        print("  无待补钻 L4 条目，跳过")
    return {"model": model, "candidates": total_candidates, "bound": total_bound, "rc": 0}


# ---------------------------------------------------------------- CLI commands
def resolve_models(backend: PGBackend, models_arg: str, only_arg: str) -> list[str]:
    if only_arg:
        return parse_csv_arg(only_arg)
    if models_arg and models_arg.lower() != "auto":
        return parse_csv_arg(models_arg)
    return backend.discover_models()


def _make_backend(args: argparse.Namespace) -> PGBackend:
    return PGBackend(
        data_core_url=args.data_core_url or None,
        pg_core_path=args.pg_core_path,
        data_root=args.data_root or None,
    )


def cmd_status(args: argparse.Namespace) -> int:
    backend = _make_backend(args)
    print(f"Data Core URL: {backend.base_url}")
    try:
        health = backend.health_check()
        print(
            f"5003 health: ok={health.get('ok')} pg={health.get('pg')} "
            f"latest_seq={(health.get('counts') or {}).get('latest_seq')}"
        )
    except Exception as exc:  # noqa: BLE001
        print(f"5003 health: FAIL ({exc})", file=sys.stderr)
        return 1

    models = resolve_models(backend, args.models, args.only)
    if not models:
        print("  (未发现任何模型)")
        return 0

    cl_stats = backend.model_cluster_stats(models)
    trees = {str(t.get("model")): t for t in backend.list_cluster_trees(current_only=True, include_nodes=False)}
    l4_by_model: collections.Counter[str] = collections.Counter()
    try:
        for r in backend.query_clusters(models=models, group_by="l4", limit=2000):
            if r.get("l4_subleaf"):
                l4_by_model[str(r.get("model") or "")] += int(r.get("problem_cnt") or 0)
    except Exception as exc:  # noqa: BLE001
        print(f"  WARN query/clusters(l4) 失败：{exc}", file=sys.stderr)

    for m in models:
        st = cl_stats.get(m) or {}
        cur = trees.get(m)
        tag = cur.get("release_tag") if cur else "(none)"
        cutoff = cur.get("data_cutoff") if cur else "-"
        tid = cur.get("tree_id") if cur else "-"
        print(
            f"  {m:16s} total={st.get('total', 0):>7d} bound={st.get('bound', 0):>7d} "
            f"pending={st.get('pending', 0):>5d} l4={l4_by_model[m]:>7d} "
            f"tree_id={tid} current={tag} cutoff={cutoff}"
        )
    return 0


def cmd_incremental(args: argparse.Namespace) -> int:
    lock = acquire_lock()
    if lock is None:
        print("另一批聚类正在运行，本次跳过（锁 runs/.lock）")
        return 0
    try:
        backend = _make_backend(args)
        models = resolve_models(backend, args.models, args.only)
        if not models:
            print("未从 Data Core 发现任何模型，跳过")
            return 0
        if (
            os.environ.get("CLUSTER_L4_AUTO_EVOLVE", "").strip() == "1"
            and args.daily_publish_hour >= 0
            and not args.dry_run
            and not args.no_bind
            and now_local().hour >= int(args.daily_publish_hour)
        ):
            try:
                import l4_evolve  # noqa: E402

                st = l4_registry.load_evolve_state(data_root=str(backend.data_root))
                today = now_local().strftime("%Y-%m-%d")
                if st.get("last_auto_evolve_day") != today:
                    print(f"\n=== 动态 L4 每日演化窗口触发 ({today}) ===")
                    l4_evolve.run_evolve(
                        backend,
                        models,
                        mode="auto",
                        concurrency=args.concurrency,
                        backfill_fn=run_backfill_l4_model,
                        publish_fn=publish_model,
                    )
            except Exception as exc:  # noqa: BLE001
                print(f"  WARN 动态 L4 每日演化异常（不影响常规增量）：{exc}", file=sys.stderr)

        l4_leaves = parse_csv_arg(args.l4_leaves)
        worst_rc = 0
        for m in models:
            try:
                res = run_incremental_model(
                    backend,
                    m,
                    worker_id=args.worker_id or None,
                    limit=args.limit,
                    claim_batch_size=args.claim_batch_size,
                    lease_seconds=args.lease_seconds,
                    include_payload=not args.local_pread,
                    concurrency=args.concurrency,
                    chunk_size=args.chunk_size,
                    l4_leaves=l4_leaves,
                    bind_batch_size=args.bind_batch_size,
                    dry_run=args.dry_run,
                    no_bind=args.no_bind,
                    auto_publish_new_leaf=not args.no_auto_publish_new_leaf,
                    daily_publish_hour=args.daily_publish_hour,
                )
                rc = int(res.get("rc", 0))
            except Exception as exc:  # noqa: BLE001
                print(f"  ✗ {m} 异常失败：{exc}", file=sys.stderr)
                rc = 1
            if rc == 3 and worst_rc == 0:
                worst_rc = 3
            elif rc != 0:
                worst_rc = 1
        return worst_rc
    finally:
        lock.close()


def cmd_publish(args: argparse.Namespace) -> int:
    lock = acquire_lock()
    if lock is None:
        print("另一批聚类正在运行，本次跳过（锁 runs/.lock）")
        return 0
    try:
        backend = _make_backend(args)
        models = resolve_models(backend, args.models, args.only)
        if not models:
            print("未从 Data Core 发现任何模型，跳过")
            return 0
        rc = 0
        for m in models:
            try:
                publish_model(
                    backend,
                    m,
                    release_tag=args.release_tag or None,
                    rebind_all=args.rebind_all,
                    bind_batch_size=args.bind_batch_size,
                    dry_run=args.dry_run,
                    reason=args.reason,
                )
            except Exception as exc:  # noqa: BLE001
                print(f"  ✗ {m} 发版失败：{exc}", file=sys.stderr)
                rc = 1
        return rc
    finally:
        lock.close()


def cmd_backfill_l4(args: argparse.Namespace) -> int:
    lock = acquire_lock()
    if lock is None:
        print("另一批聚类正在运行，本次跳过（锁 runs/.lock）")
        return 0
    try:
        backend = _make_backend(args)
        models = resolve_models(backend, args.models, args.only)
        leaves = parse_csv_arg(args.leaves)
        if not leaves:
            sys.exit("缺少 --leaves")
        worst_rc = 0
        for m in models:
            res = run_backfill_l4_model(
                backend,
                m,
                leaves,
                worker_id=args.worker_id or None,
                force=args.force,
                limit=args.limit,
                claim_batch_size=args.claim_batch_size,
                lease_seconds=args.lease_seconds,
                include_payload=not args.local_pread,
                concurrency=args.concurrency,
                bind_batch_size=args.bind_batch_size,
                dry_run=args.dry_run,
            )
            if res["rc"] != 0:
                worst_rc = res["rc"]
        return worst_rc
    finally:
        lock.close()


def cmd_requeue(args: argparse.Namespace) -> int:
    backend = _make_backend(args)
    models = parse_csv_arg(args.models) if args.models and args.models.lower() != "auto" else None
    statuses = parse_csv_arg(args.statuses) or ["unregistered", "failed"]
    pids = [int(x) for x in parse_csv_arg(args.problem_ids)] if args.problem_ids else None
    res = backend.requeue_clusters(
        model=args.model or None,
        models=models,
        statuses=statuses,
        problem_ids=pids,
        limit=args.limit,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_recall(args: argparse.Namespace) -> int:
    backend = _make_backend(args)
    is_root = args.node == "root"
    qres = backend.query_traces(
        models=[args.model],
        cluster_code=None if is_root else args.node,
        is_clustered=True if is_root else None,
        limit=max(1, min(int(args.limit), 200)),
        offset=0,
    )
    items = qres.get("items") or []
    print(f"model={args.model} node={args.node} matched_traces={qres.get('total', len(items))} showing={len(items)}")
    for tr in items:
        iid = tr.get("input_id")
        print("-" * 96)
        print(
            f"[input_id={iid}] {fmt_date_str(tr.get('biz_day'))}  severity={C.clean(tr.get('max_severity'))}  "
            f"problems={tr.get('problem_count', 0)} (clustered={tr.get('clustered_problems', 0)})"
        )
        print(f"      trace={C.clean(tr.get('trace_id'))} session={C.clean(tr.get('session_id'))}")
        print(f"      question: {C.clean(tr.get('question_text'))[:200]}")
        if args.full and iid is not None:
            detail = backend.get_detail(int(iid), text_mode="raw")
            attr = detail.get("attribution") if isinstance(detail.get("attribution"), dict) else {}
            probs: list[dict[str, Any]] = []
            for t in attr.get("turns") or []:
                if isinstance(t, dict):
                    probs.extend(p for p in C.as_list(t.get("problem")) if isinstance(p, dict))
            for p in attr.get("session_problem") or []:
                if isinstance(p, dict):
                    probs.append(p)
            for p in probs[:5]:
                print(
                    f"      - [{C.clean(p.get('severity'))}] {C.clean(p.get('component'))}: {C.clean(p.get('label'))}"
                )
                if p.get("definition"):
                    print(f"        definition: {C.clean(p.get('definition'))[:400]}")
                if p.get("reason"):
                    print(f"        reason: {C.clean(p.get('reason'))[:400]}")
    return 0


def cmd_evolve_l4(args: argparse.Namespace) -> int:
    import l4_evolve  # noqa: E402

    lock = None if (args.dry_run or args.propose_only) else acquire_lock()
    if not (args.dry_run or args.propose_only) and lock is None:
        print("另一批聚类正在运行，本次跳过（锁 runs/.lock）")
        return 0
    try:
        backend = _make_backend(args)
        models = resolve_models(backend, args.models, args.only)
        if not models:
            print("未从 Data Core 发现任何模型，跳过")
            return 0
        only_leaves = parse_csv_arg(args.only_leaves) if args.only_leaves else None
        res = l4_evolve.run_evolve(
            backend,
            models,
            mode=args.mode,
            only_leaves=only_leaves,
            propose_only=args.propose_only,
            dry_run=args.dry_run,
            max_splits=args.max_splits,
            min_leaf_size=args.min_leaf_size,
            concurrency=args.concurrency,
            backfill_fn=run_backfill_l4_model,
            publish_fn=publish_model,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    finally:
        if lock is not None:
            lock.close()


def _downgrade_removed_l4_bindings(backend: PGBackend, removed: list[str]) -> int:
    """将 PG 中仍指向被回滚动态 L4 子类的最新有效绑定降级回 3 段父叶。"""
    if not removed or not hasattr(backend, "connect_ro"):
        return 0
    try:
        with backend.connect_ro("aime_cluster_l4_rollback_ro") as conn:
            rows = conn.execute(
                """
                SELECT p.problem_id, p.cluster_code, p.is_edge
                FROM public.eval_problems p
                JOIN public.eval_outputs o ON o.output_id = p.output_id AND o.is_latest = TRUE
                JOIN public.eval_inputs i ON i.input_id = p.input_id AND NOT i.is_deleted
                WHERE p.cluster_code = ANY(%s)
                ORDER BY p.problem_id ASC
                """,
                (removed,),
            ).fetchall()
    except Exception:
        rows = []
    if not rows:
        return 0
    leaf_tags = C.jload(os.path.join(ROOT, "taxonomy", "leaf_tags.json"), {}) or {}
    bindings = []
    for r in rows:
        d = dict(r)
        parent = str(d.get("cluster_code") or "").rsplit(".", 1)[0]
        bindings.append(
            {
                "problem_id": int(d["problem_id"]),
                "cluster_code": parent,
                "is_edge": bool(d.get("is_edge")),
                "tags": leaf_tags.get(parent, []),
            }
        )
    res = backend.bind_clusters(bindings, cluster_version=pipeline_version(), batch_size=500)
    return int(res.get("updated") or len(bindings))


def cmd_rollback_l4(args: argparse.Namespace) -> int:
    lock = acquire_lock()
    if lock is None:
        print("另一批聚类正在运行，本次跳过（锁 runs/.lock）")
        return 0
    try:
        backend = _make_backend(args)
        removed = l4_registry.rollback_dynamic_l4(args.target, data_root=backend.data_root)
        downgraded = 0
        if removed:
            downgraded = _downgrade_removed_l4_bindings(backend, removed)
            import l4_evolve  # noqa: E402

            state = l4_registry.load_evolve_state(data_root=backend.data_root)
            now_dt = now_local()
            cd_days = l4_evolve.default_thresholds()["cooldown_days"]
            for p_leaf in sorted({c.rsplit(".", 1)[0] for c in removed if c.count(".") == 3}):
                l4_evolve._set_cooldown(state, f"split:{p_leaf}", cd_days, f"rollback:{args.target}", now_dt)
                l4_evolve._set_cooldown(state, f"extend:{p_leaf}", cd_days, f"rollback:{args.target}", now_dt)
            l4_registry.save_evolve_state(state, data_root=backend.data_root)
        out: dict[str, Any] = {"target": args.target, "removed": removed, "downgraded": downgraded, "published": []}
        if removed and args.publish:
            models = resolve_models(backend, args.models, args.only)
            for m in models:
                publish_model(backend, m, reason=f"l4-rollback:{args.target}")
                out["published"].append(m)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    finally:
        lock.close()


def run_rollback_s13_model(
    backend: PGBackend,
    model: str,
    backup_jsonl: str,
    *,
    bind_batch_size: int = 500,
    publish: bool = False,
) -> dict[str, Any]:
    """根据 backfill-s13 生成的备份 JSONL，将 problem_id 恢复到回刷前的 cluster_code。"""
    if not os.path.isfile(backup_jsonl):
        raise FileNotFoundError(f"backup_jsonl not found: {backup_jsonl}")
    leaf_tags = C.jload(os.path.join(ROOT, "taxonomy", "leaf_tags.json"), {}) or {}
    seen_pids: set[int] = set()
    total_rows = 0
    skipped_empty = 0
    bindings: list[dict[str, Any]] = []
    with open(backup_jsonl, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            total_rows += 1
            pid = int(row["problem_id"])
            if pid in seen_pids:
                continue
            seen_pids.add(pid)
            prev_code = str(row.get("prev_cluster_code") or "").strip()
            if not prev_code:
                skipped_empty += 1
                continue
            l3_prefix = ".".join(prev_code.split(".")[:3])
            tags = leaf_tags.get(prev_code) or leaf_tags.get(l3_prefix) or []
            bindings.append(
                {
                    "problem_id": pid,
                    "cluster_code": prev_code,
                    "is_edge": False,
                    "tags": tags,
                }
            )
    bound_updated = 0
    published = False
    if bindings:
        cur_tree = backend.current_tree_info(model, include_nodes=False)
        tree_id = int(cur_tree["tree_id"]) if cur_tree else None
        res = backend.bind_clusters(
            bindings,
            tree_id=tree_id,
            cluster_version=pipeline_version(),
            batch_size=bind_batch_size,
        )
        bound_updated = int(res.get("updated") or 0)
        if publish:
            publish_model(backend, model, reason=f"rollback-s13:{len(bindings)}")
            published = True
    return {
        "model": model,
        "backup_jsonl": backup_jsonl,
        "total_rows": total_rows,
        "restored_bindings": len(bindings),
        "skipped_empty": skipped_empty,
        "bound_updated": bound_updated,
        "published": published,
    }


def cmd_rollback_s13(args: argparse.Namespace) -> int:
    lock = acquire_lock()
    if lock is None:
        print("另一批聚类正在运行，本次跳过（锁 runs/.lock）")
        return 0
    try:
        backend = _make_backend(args)
        res = run_rollback_s13_model(
            backend,
            args.model,
            args.backup_jsonl,
            bind_batch_size=args.bind_batch_size,
            publish=args.publish,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    finally:
        lock.close()


def _iter_traces_from_answers_jsonl(
    backend: PGBackend,
    model: str,
    jsonl_path: str,
) -> list[dict[str, Any]]:
    """从离线 JSONL（trace_id, question, final_answer, finish_reason, 可选 problem_ids/problems）加载回刷输入。"""
    rows: list[dict[str, Any]] = []
    need_lookup: list[str] = []
    with open(jsonl_path, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("model") and rec["model"] != model:
                continue
            tid = C.clean(rec.get("trace_id"))
            if not tid:
                continue
            probs = rec.get("problems")
            if probs is None and isinstance(rec.get("problem_ids"), list):
                probs = [{"problem_id": int(pid), "cluster_code": "", "component": "", "label": ""} for pid in rec["problem_ids"]]
            item = {
                "trace_id": tid,
                "question": C.clean(rec.get("question") or rec.get("question_text")),
                "final_answer": rec.get("final_answer"),
                "finish_reason": C.clean(rec.get("finish_reason")),
                "problems": list(probs or []),
            }
            if not item["problems"]:
                need_lookup.append(tid)
            rows.append(item)
    if need_lookup and hasattr(backend, "lookup_trace_problems_ro"):
        try:
            mapped = backend.lookup_trace_problems_ro(model, need_lookup)
        except Exception:
            mapped = {}
        for item in rows:
            if not item["problems"]:
                item["problems"] = mapped.get(item["trace_id"], [])
    return rows


def run_backfill_s13_model(
    backend: PGBackend,
    model: str,
    *,
    limit: int = 0,
    days: int = 0,
    since: str = "",
    concurrency: int = 4,
    sample_per_leaf: int = 30,
    answers_jsonl: str = "",
    with_llm_gray: bool = False,
    apply: bool = False,
    bind_batch_size: int = 500,
    publish: bool = False,
    report_out: str = "",
    s13_llm_caller=None,
    gateway_checker=CL.healthy_gateways,
) -> dict[str, Any]:
    """存量 S13 定向干跑抽检与批量回刷：默认仅 dry-run 产出每叶统计与抽样报告，加 --apply 才写库。"""
    ver = pipeline_version()
    leaf_tags = C.jload(os.path.join(ROOT, "taxonomy", "leaf_tags.json"), {}) or {}
    inv, _, _ = C.taxonomy()
    leaf_names = {n["id"]: n["name"] for n in inv["nodes"]}

    effective_since = str(since or "").strip()
    if not effective_since and days > 0 and not answers_jsonl:
        max_d = backend.max_biz_day_ro(model) if hasattr(backend, "max_biz_day_ro") else ""
        base_dt = (
            datetime.date.fromisoformat(max_d[:10])
            if max_d and len(max_d) >= 10
            else now_local().date()
        )
        effective_since = (base_dt - datetime.timedelta(days=max(0, int(days) - 1))).isoformat()

    print(
        f"\n=== {model} (backfill-s13: mode={'apply' if apply else 'dry_run'}, "
        f"since={effective_since or 'ALL'}, with_llm_gray={with_llm_gray}) ==="
    )

    trace_iter = (
        _iter_traces_from_answers_jsonl(backend, model, answers_jsonl)
        if answers_jsonl
        else backend.iter_traces_for_s13(model, since_day=effective_since)
    )

    scanned = 0
    skipped_already_s13 = 0
    l1_hits = 0
    l2_hits = 0
    gray_traces: list[dict[str, Any]] = []
    gray_by_tid: dict[str, dict[str, Any]] = {}
    hit_by_leaf_traces: collections.Counter[str] = collections.Counter()
    hit_by_leaf_problems: collections.Counter[str] = collections.Counter()
    samples_by_leaf: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    seen_by_leaf: dict[str, int] = collections.Counter()
    hit_bindings: list[dict[str, Any]] = []
    backup_rows: list[dict[str, Any]] = []
    rng = random.Random(42)

    def _record_hit(tr: dict[str, Any], path: str, edge: bool, reason: str, layer: str) -> None:
        nonlocal l1_hits, l2_hits
        if layer == "L1":
            l1_hits += 1
        else:
            l2_hits += 1
        probs = tr.get("problems") or []
        hit_by_leaf_traces[path] += 1
        hit_by_leaf_problems[path] += len(probs)
        seen_by_leaf[path] += 1
        k = max(1, int(sample_per_leaf))
        sample_obj = {
            "trace_id": tr["trace_id"],
            "layer": layer,
            "reason": reason,
            "question": QG.clean_question(tr.get("question"), max_chars=180),
            "answer_preview": QG.make_answer_preview(tr.get("final_answer"), head=200, tail=200),
            "problem_count": len(probs),
            "prev_codes": sorted({str(p.get("cluster_code") or "") for p in probs if p.get("cluster_code")}),
        }
        bucket = samples_by_leaf[path]
        if len(bucket) < k:
            bucket.append(sample_obj)
        else:
            j = rng.randrange(seen_by_leaf[path])
            if j < k:
                bucket[j] = sample_obj

        tags = leaf_tags.get(path, [])
        for p in probs:
            hit_bindings.append(
                {
                    "problem_id": int(p["problem_id"]),
                    "cluster_code": path,
                    "is_edge": bool(edge),
                    "tags": tags,
                }
            )
            backup_rows.append(
                {
                    "problem_id": int(p["problem_id"]),
                    "trace_id": tr["trace_id"],
                    "prev_cluster_code": str(p.get("cluster_code") or ""),
                    "new_cluster_code": path,
                    "layer": layer,
                    "reason": reason,
                }
            )

    for tr in trace_iter:
        if limit > 0 and scanned >= limit:
            break
        probs = tr.get("problems") or []
        if not probs:
            continue
        scanned += 1
        if all(str(p.get("cluster_code") or "").startswith("S13.") for p in probs):
            skipped_already_s13 += 1
            continue
        fa = tr.get("final_answer")
        if fa is None:
            continue
        res = QG.rule_check_trace(
            tr.get("question"),
            fa,
            finish_reason=tr.get("finish_reason", ""),
            trace_status=tr.get("trace_status", ""),
            attr_items=probs,
        )
        if res["decision"] == "hit":
            _record_hit(tr, res["path"], bool(res["edge"]), res["reason"], "L1")
        elif res["decision"] == "gray" and with_llm_gray:
            m = res["metrics"]
            tid = tr["trace_id"]
            gray_by_tid[tid] = tr
            gray_traces.append(
                {
                    "trace_id": tid,
                    "question": tr.get("question", ""),
                    "answer_preview": m["answer_preview"],
                    "raw_len": m["raw_len"],
                    "effective_len": m["effective_len"],
                    "finish_reason": m["finish_reason"],
                    "attr_clues": " || ".join(
                        f"{p.get('label', '')}" for p in probs[:3] if p.get("label")
                    ),
                }
            )

    print(f"  规则扫描完成：scanned={scanned:,} L1_hits={l1_hits:,} gray_candidates={len(gray_traces):,}")
    if gray_traces and with_llm_gray:
        call_text_fn = s13_llm_caller
        if call_text_fn is None:
            gws = gateway_checker()
            if not gws:
                raise RuntimeError("启用 --with-llm-gray 但归类网关不可达")
            call_text_fn = lambda p: _extract_response_text(CL.call(gws, p))
        prompt_path = os.path.join(ROOT, "prompts", "07_s13_verify.md")
        prompt_tpl = open(prompt_path, encoding="utf-8").read() if os.path.isfile(prompt_path) else ""
        if prompt_tpl:
            batch_sz = 30
            batches = [gray_traces[i : i + batch_sz] for i in range(0, len(gray_traces), batch_sz)]
            print(f"  L2 灰区 LLM 核验：{len(gray_traces)} traces -> {len(batches)} 批（并发 {concurrency}）")
            gray_hits: dict[str, tuple[str, bool]] = {}
            workers = max(1, min(int(concurrency), len(batches)))
            if workers == 1:
                gray_hits = QG.verify_gray_traces_llm(gray_traces, call_text_fn, prompt_tpl, batch_size=batch_sz)
            else:
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                    futs = [
                        pool.submit(QG.verify_gray_traces_llm, b, call_text_fn, prompt_tpl, batch_size=batch_sz)
                        for b in batches
                    ]
                    for f in concurrent.futures.as_completed(futs):
                        gray_hits.update(f.result())
            for tid, (path, is_edge) in gray_hits.items():
                if tid in gray_by_tid:
                    _record_hit(gray_by_tid[tid], path, bool(is_edge), "llm_gray_confirmed", "L2")

    ts = now_local().strftime("%Y%m%d_%H%M%S")
    json_path = report_out or os.path.join(ROOT, "logs", f"backfill_s13_{model}_{ts}.json")
    md_path = os.path.splitext(json_path)[0] + ".md"
    os.makedirs(os.path.dirname(os.path.abspath(json_path)), exist_ok=True)

    total_hit_traces = l1_hits + l2_hits
    report = {
        "model": model,
        "mode": "apply" if apply else "dry_run",
        "since_day": effective_since or None,
        "generated_at": now_local().isoformat(timespec="seconds"),
        "scanned_traces": scanned,
        "skipped_already_s13": skipped_already_s13,
        "gray_candidates": len(gray_traces),
        "l1_hit_traces": l1_hits,
        "l2_hit_traces": l2_hits,
        "total_hit_traces": total_hit_traces,
        "total_hit_problems": len(hit_bindings),
        "hit_rate_traces": round(total_hit_traces / max(1, scanned), 6),
        "by_leaf": {
            lf: {
                "name": leaf_names.get(lf, ""),
                "traces": hit_by_leaf_traces[lf],
                "problems": hit_by_leaf_problems[lf],
            }
            for lf in sorted(hit_by_leaf_traces)
        },
        "samples": {lf: samples_by_leaf[lf] for lf in sorted(samples_by_leaf)},
    }

    bound_updated = 0
    published = False
    backup_jsonl = ""
    if apply and hit_bindings:
        backup_dir = os.path.dirname(os.path.abspath(json_path)) if report_out else os.path.join(ROOT, "logs")
        os.makedirs(backup_dir, exist_ok=True)
        backup_jsonl = os.path.join(backup_dir, f"backfill_s13_prev_{model}_{ts}.jsonl")
        with open(backup_jsonl, "w", encoding="utf-8") as bfh:
            for br in backup_rows:
                bfh.write(json.dumps(br, ensure_ascii=False) + "\n")
        cur_tree = backend.current_tree_info(model, include_nodes=False)
        tree_id = int(cur_tree["tree_id"]) if cur_tree else None
        bind_stats = backend.bind_clusters(
            hit_bindings,
            tree_id=tree_id,
            cluster_version=ver,
            batch_size=bind_batch_size,
        )
        bound_updated = int(bind_stats.get("updated") or 0)
        if publish:
            publish_model(backend, model, reason=f"backfill-s13:{total_hit_traces}")
            published = True
    report["bound_updated"] = bound_updated
    report["published"] = published
    if backup_jsonl:
        report["backup_jsonl"] = backup_jsonl

    C.jdump(report, json_path)
    md_lines = [
        f"# S13 存量定向回刷报告（{model} · {'APPLY' if apply else 'DRY-RUN'}）",
        "",
        f"- 起始日期：{effective_since or 'ALL'}",
        f"- 扫描 trace：{scanned:,}（跳过已归 S13：{skipped_already_s13:,}，灰区送审：{len(gray_traces):,}）",
        f"- 命中 trace：{total_hit_traces:,}（{report['hit_rate_traces']:.2%}；L1规则={l1_hits:,}，L2灰区={l2_hits:,}）",
        f"- 涉及 problem：{len(hit_bindings):,}（实际写库更新={bound_updated:,}，已发版={published}）",
        "",
        "## 各子类命中分布",
        "",
        "| 叶子 | 名称 | 命中 trace | 涉及 problem |",
        "|---|---|---:|---:|",
    ]
    for lf, st in report["by_leaf"].items():
        md_lines.append(f"| `{lf}` | {st['name']} | {st['traces']:,} | {st['problems']:,} |")
    for lf, s_list in report["samples"].items():
        md_lines += ["", f"## 抽样复核 `{lf}` {leaf_names.get(lf, '')}（{len(s_list)} 条）", ""]
        for idx, sm in enumerate(s_list, 1):
            md_lines.append(
                f"{idx}. `{sm['trace_id']}` [{sm['layer']}:{sm['reason']}] prev={sm['prev_codes']} "
                f"| Q={sm['question']!r} | A={sm['answer_preview'][:140]!r}"
            )
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(md_lines) + "\n")

    report["report_json"] = json_path
    report["report_md"] = md_path
    return report


def cmd_backfill_s13(args: argparse.Namespace) -> int:
    lock = acquire_lock() if args.apply else None
    if args.apply and lock is None:
        print("另一批聚类正在运行，本次跳过（锁 runs/.lock）")
        return 0
    try:
        backend = _make_backend(args)
        models = resolve_models(backend, args.models, args.only)
        if not models:
            print("未从 Data Core 发现任何模型，跳过")
            return 0
        results = []
        for m in models:
            res = run_backfill_s13_model(
                backend,
                m,
                limit=args.limit,
                days=args.days,
                since=args.since,
                concurrency=args.concurrency,
                sample_per_leaf=args.sample_per_leaf,
                answers_jsonl=args.answers_jsonl,
                with_llm_gray=args.with_llm_gray,
                apply=args.apply,
                bind_batch_size=args.bind_batch_size,
                publish=args.publish,
                report_out=args.report_out if len(models) == 1 else "",
            )
            results.append(res)
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    finally:
        if lock is not None:
            lock.close()


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="AIME PG 16 + Data Core HTTP 原生聚类流水线")
    ap.add_argument("--data-core-url", default="", help="Data Core 基地址（默认读 DATA_CORE_URL 或 .runtime/pg_endpoint.json）")
    ap.add_argument("--pg-core-path", default=DEFAULT_PG_CORE_PATH)
    ap.add_argument("--data-root", default=os.environ.get("AIME_DATA_ROOT", ""))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="通过 HTTP 查看各模型聚类队列与当前发版树")
    p_st.add_argument("--models", default=os.environ.get("CLUSTER_MODELS", "auto"))
    p_st.add_argument("--only", default="")
    p_st.set_defaults(fn=cmd_status)

    p_inc = sub.add_parser("incremental", help="HTTP 租约拉取 → 毒丸隔离 → L3/L4 归类 → /clusters/bind 回填")
    p_inc.add_argument("--models", default=os.environ.get("CLUSTER_MODELS", "auto"))
    p_inc.add_argument("--only", default="")
    p_inc.add_argument("--worker-id", default="")
    p_inc.add_argument("--limit", type=int, default=int(os.environ.get("CLUSTER_PG_BATCH_LIMIT", "5000")))
    p_inc.add_argument("--claim-batch-size", type=int, default=int(os.environ.get("CLUSTER_CLAIM_BATCH_SIZE", "500")))
    p_inc.add_argument("--lease-seconds", type=int, default=int(os.environ.get("CLUSTER_LEASE_SECONDS", "1800")))
    p_inc.add_argument("--local-pread", action="store_true", help="同机模式改用本地 Zstd pread（默认 include_payload=true 纯 HTTP）")
    p_inc.add_argument("--concurrency", type=int, default=int(os.environ.get("CLUSTER_CONCURRENCY", "4")))
    p_inc.add_argument("--chunk-size", type=int, default=60)
    p_inc.add_argument("--l4-leaves", default=DEFAULT_L4_LEAVES)
    p_inc.add_argument("--bind-batch-size", type=int, default=500)
    p_inc.add_argument("--dry-run", action="store_true", help="纯只读检查 monitor/summary，不调用 /clusters/claim")
    p_inc.add_argument("--no-bind", action="store_true", help="归类后不回填，并释放租约回 pending")
    p_inc.add_argument("--no-auto-publish-new-leaf", action="store_true")
    p_inc.add_argument("--daily-publish-hour", type=int, default=-1, help="CST 每日自动发版窗口起始小时（如 4；-1 关闭）")
    p_inc.set_defaults(fn=cmd_incremental)

    p_pub = sub.add_parser("publish", help="本地只读流式游标生成 10 件交付物 + POST /clusters/publish 发版")
    p_pub.add_argument("--models", default=os.environ.get("CLUSTER_MODELS", "auto"))
    p_pub.add_argument("--only", default="")
    p_pub.add_argument("--release-tag", default="")
    p_pub.add_argument("--rebind-all", action="store_true", help="同时按分批 POST /clusters/bind 执行全量差异重绑")
    p_pub.add_argument("--bind-batch-size", type=int, default=500)
    p_pub.add_argument("--dry-run", action="store_true", help="仅聚合校验到本地暂存目录，不落盘不调 /clusters/publish")
    p_pub.add_argument("--reason", default="manual")
    p_pub.set_defaults(fn=cmd_publish)

    p_l4 = sub.add_parser("backfill-l4", help="HTTP 租约拉取 mode=l4 补钻 L4 并回填")
    p_l4.add_argument("--models", default=os.environ.get("CLUSTER_MODELS", "auto"))
    p_l4.add_argument("--only", default="")
    p_l4.add_argument("--worker-id", default="")
    p_l4.add_argument("--leaves", required=True)
    p_l4.add_argument("--force", action="store_true")
    p_l4.add_argument("--limit", type=int, default=5000)
    p_l4.add_argument("--claim-batch-size", type=int, default=500)
    p_l4.add_argument("--lease-seconds", type=int, default=1800)
    p_l4.add_argument("--local-pread", action="store_true")
    p_l4.add_argument("--concurrency", type=int, default=int(os.environ.get("CLUSTER_CONCURRENCY", "4")))
    p_l4.add_argument("--bind-batch-size", type=int, default=500)
    p_l4.add_argument("--dry-run", action="store_true")
    p_l4.set_defaults(fn=cmd_backfill_l4)

    p_rq = sub.add_parser("requeue", help="通过 POST /clusters/requeue 将隔离条目重入队")
    p_rq.add_argument("--model", default="")
    p_rq.add_argument("--models", default="")
    p_rq.add_argument("--statuses", default="unregistered,failed")
    p_rq.add_argument("--problem-ids", default="")
    p_rq.add_argument("--limit", type=int, default=5000)
    p_rq.add_argument("--dry-run", action="store_true")
    p_rq.set_defaults(fn=cmd_requeue)

    p_rec = sub.add_parser("recall", help="通过 GET /query/traces + /detail 召回节点样本")
    p_rec.add_argument("--model", required=True)
    p_rec.add_argument("--node", required=True)
    p_rec.add_argument("--limit", type=int, default=5)
    p_rec.add_argument("--full", action="store_true")
    p_rec.set_defaults(fn=cmd_recall)

    p_ev = sub.add_parser("evolve-l4", help="动态 L4 演化：新拆大叶 + 扩充 unfit 子类（四道硬门禁）")
    p_ev.add_argument("--models", default=os.environ.get("CLUSTER_MODELS", "auto"))
    p_ev.add_argument("--only", default="")
    p_ev.add_argument("--only-leaves", default="", help="限定评估的 L3 父叶列表，逗号分隔")
    p_ev.add_argument("--mode", choices=["auto", "split", "extend"], default="auto")
    p_ev.add_argument("--propose-only", action="store_true", help="跑完整归纳+四道门禁验证，但不写盘不回填不发版")
    p_ev.add_argument("--dry-run", action="store_true", help="仅只读统计候选父叶，不调网关")
    p_ev.add_argument("--max-splits", type=int, default=None)
    p_ev.add_argument("--min-leaf-size", type=int, default=None)
    p_ev.add_argument("--concurrency", type=int, default=int(os.environ.get("CLUSTER_CONCURRENCY", "4")))
    p_ev.set_defaults(fn=cmd_evolve_l4)

    p_rb = sub.add_parser("rollback-l4", help="一键回滚运行态动态 L4 子类（可选立即发版同步 PG）")
    p_rb.add_argument("--target", required=True, help="4 段子类 ID（如 S5.M4.2.1）或 3 段父叶 ID（如 S5.M4.2）")
    p_rb.add_argument("--models", default=os.environ.get("CLUSTER_MODELS", "auto"))
    p_rb.add_argument("--only", default="")
    p_rb.add_argument("--publish", action="store_true", help="回滚后立即发布新树对齐 PG cluster_nodes")
    p_rb.set_defaults(fn=cmd_rollback_l4)

    p_s13 = sub.add_parser("backfill-s13", help="存量 S13 定向干跑抽检与回刷（默认 dry-run 输出每叶统计与抽样）")
    p_s13.add_argument("--models", default=os.environ.get("CLUSTER_MODELS", "auto"))
    p_s13.add_argument("--only", default="")
    p_s13.add_argument("--limit", type=int, default=0, help="最多扫描 trace 数（0=全量）")
    p_s13.add_argument("--days", type=int, default=0, help="仅扫描最近 N 天（按模型最新 biz_day 反推；0=全量）")
    p_s13.add_argument("--since", default="", help="指定起始 biz_day（YYYY-MM-DD，优先于 --days）")
    p_s13.add_argument("--concurrency", type=int, default=int(os.environ.get("CLUSTER_CONCURRENCY", "4")))
    p_s13.add_argument("--sample-per-leaf", type=int, default=30, help="每类抽样条数（默认 30）")
    p_s13.add_argument("--answers-jsonl", default="", help="可选离线 trace QA JSONL 文件")
    p_s13.add_argument("--with-llm-gray", action="store_true", help="对灰区样本同时调轻量 LLM 核验（默认纯规则零 LLM）")
    p_s13.add_argument("--apply", action="store_true", help="确认抽检无误后实际调 /clusters/bind 写入 PG")
    p_s13.add_argument("--bind-batch-size", type=int, default=500)
    p_s13.add_argument("--publish", action="store_true", help="--apply 后立即整树发版")
    p_s13.add_argument("--report-out", default="", help="指定报告 JSON 输出路径")
    p_s13.set_defaults(fn=cmd_backfill_s13)

    p_rbs13 = sub.add_parser("rollback-s13", help="根据 backfill-s13 备份 JSONL 还原 cluster_code")
    p_rbs13.add_argument("--model", required=True)
    p_rbs13.add_argument("--backup-jsonl", required=True)
    p_rbs13.add_argument("--bind-batch-size", type=int, default=500)
    p_rbs13.add_argument("--publish", action="store_true")
    p_rbs13.set_defaults(fn=cmd_rollback_s13)

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    return int(args.fn(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
