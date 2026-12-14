#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PG 16 + Data Core HTTP 原生聚类流水线确定性回归测试（v4.8.0，零外网、零真实 PG/5003 依赖）。"""
from __future__ import annotations

import datetime
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bin"))

import cluster as C  # noqa: E402
import pg_cluster as PG  # noqa: E402


class FakeDataCoreBackend:
    """内存桩：完整模拟 5003 Data Core HTTP 租约状态机 + 本地 publish 只读游标。"""

    def __init__(
        self,
        *,
        data_root: str,
        pending_rows=None,
        l4_rows=None,
        blobs=None,
        trees=None,
        bound_rows=None,
        models=None,
    ):
        self.base_url = "http://127.0.0.1:5003"
        self.data_root = Path(data_root)
        self.blobs = dict(blobs or {})
        self.bound_rows = list(bound_rows or [])
        self.trees = list(trees or [])
        self.models = list(models or [])

        # 模拟 eval_problems 队列状态机
        self.queue: dict[int, dict] = {}
        self.statuses: dict[int, str] = {}
        self.attempts: dict[int, int] = {}
        for r in pending_rows or []:
            pid = int(r["problem_id"])
            self.queue[pid] = dict(r)
            self.statuses[pid] = "pending"
            self.attempts[pid] = 0

        self.l4_queue: dict[int, dict] = {}
        self.l4_statuses: dict[int, str] = {}
        for r in l4_rows or []:
            pid = int(r["problem_id"])
            self.l4_queue[pid] = dict(r)
            self.l4_statuses[pid] = "clustered"

        self.pread_calls = []
        self.claim_calls = []
        self.bind_calls = []
        self.fail_calls = []
        self.requeue_calls = []
        self.publish_calls = []
        self.query_clusters_rows = []
        self.traces_items = []
        self.details_by_input = {}

    def health_check(self):
        return {"ok": True, "pg": "ok", "counts": {"latest_seq": 100}}

    def get_monitor_summary(self, models=None):
        ms = models or self.models or sorted({r["model"] for r in self.bound_rows} | {r["model"] for r in self.queue.values()})
        out = []
        for m in ms:
            pending = sum(1 for pid, r in self.queue.items() if r["model"] == m and self.statuses[pid] == "pending")
            bound = sum(1 for r in self.bound_rows if r["model"] == m)
            out.append({"name": m, "total_problems": bound + pending, "clustered_problems": bound, "pending_problems": pending})
        return {"cluster": {"models": out}}

    def list_cluster_trees(self, *, model=None, current_only=True, include_nodes=False):
        res = [t for t in self.trees if not model or t.get("model") == model]
        if include_nodes:
            return res
        return [{k: v for k, v in t.items() if k != "nodes"} for t in res]

    def current_tree_info(self, model: str, *, include_nodes: bool = True):
        for t in self.trees:
            if t.get("model") == model:
                node_codes = {n["code"] for n in (t.get("nodes") or []) if n.get("code")} if include_nodes else set()
                return {**t, "node_codes": node_codes}
        return None

    def discover_models(self):
        if self.models:
            return list(self.models)
        return sorted({r["model"] for r in self.bound_rows} | {r["model"] for r in self.queue.values()})

    def model_cluster_stats(self, models=None):
        s = self.get_monitor_summary(models)
        return {
            m["name"]: {
                "total": m["total_problems"],
                "bound": m["clustered_problems"],
                "pending": m["pending_problems"],
            }
            for m in s["cluster"]["models"]
        }

    def query_clusters(self, *, models=None, group_by="l4", limit=2000):
        return list(self.query_clusters_rows)

    def query_traces(self, *, models=None, cluster_code=None, is_clustered=None, limit=50, offset=0):
        return {"total": len(self.traces_items), "limit": limit, "offset": offset, "items": list(self.traces_items[:limit])}

    def get_detail(self, input_id: int, *, text_mode="raw"):
        return dict(self.details_by_input.get(int(input_id), {}))

    def claim_clusters(
        self,
        model: str,
        *,
        worker_id: str,
        mode: str = "l3",
        l3_leaves=None,
        force_l4: bool = False,
        limit: int = 500,
        lease_seconds: int = 1800,
        include_payload: bool = True,
    ):
        self.claim_calls.append(
            {
                "model": model,
                "worker_id": worker_id,
                "mode": mode,
                "l3_leaves": list(l3_leaves) if l3_leaves else None,
                "force_l4": force_l4,
                "limit": limit,
                "lease_seconds": lease_seconds,
                "include_payload": include_payload,
            }
        )
        claimed = []
        if mode == "l3":
            for pid in sorted(self.queue):
                if len(claimed) >= limit:
                    break
                r = self.queue[pid]
                if r["model"] == model and self.statuses[pid] == "pending":
                    self.statuses[pid] = "claimed"
                    row = dict(r)
                    if not include_payload:
                        row.pop("problem_detail", None)
                    claimed.append(row)
        else:
            for pid in sorted(self.l4_queue):
                if len(claimed) >= limit:
                    break
                r = self.l4_queue[pid]
                if r["model"] == model and self.l4_statuses[pid] == "clustered":
                    self.l4_statuses[pid] = "claimed"
                    claimed.append(dict(r))
        return claimed

    def bind_clusters(self, bindings, *, tree_id=None, cluster_version=None, data_cutoff=None, batch_size=500):
        self.bind_calls.append(
            {
                "bindings": list(bindings),
                "tree_id": tree_id,
                "cluster_version": cluster_version,
                "data_cutoff": data_cutoff,
                "batch_size": batch_size,
            }
        )
        for b in bindings:
            pid = int(b["problem_id"])
            if pid in self.statuses:
                self.statuses[pid] = "clustered"
            if pid in self.l4_statuses:
                self.l4_statuses[pid] = "clustered"
        return {"updated": len(bindings), "changes_emitted": len(bindings)}

    def fail_clusters(self, worker_id: str, items, *, batch_size: int = 1000):
        self.fail_calls.append({"worker_id": worker_id, "items": list(items)})
        results = []
        for it in items:
            pid = int(it["problem_id"])
            st = it["status"]
            if pid in self.statuses:
                if st == "failed":
                    self.attempts[pid] = self.attempts.get(pid, 0) + 1
                    max_att = int(it.get("max_attempts") or 3)
                    self.statuses[pid] = "failed" if self.attempts[pid] >= max_att else "pending"
                else:
                    self.statuses[pid] = st
            if pid in self.l4_statuses:
                self.l4_statuses[pid] = "clustered" if st == "pending" else st
            results.append({"problem_id": pid, "applied": True, "cluster_status": self.statuses.get(pid, st)})
        return {"updated": len(results), "results": results}

    def requeue_clusters(self, *, model=None, models=None, statuses=None, problem_ids=None, limit=5000, dry_run=False):
        self.requeue_calls.append(
            {"model": model, "models": models, "statuses": statuses, "problem_ids": problem_ids, "limit": limit, "dry_run": dry_run}
        )
        target_statuses = set(statuses or ["unregistered", "failed"])
        target_models = set(models or ([model] if model else []))
        matched = []
        for pid in sorted(self.queue):
            r = self.queue[pid]
            if target_models and r["model"] not in target_models:
                continue
            if problem_ids and pid not in set(problem_ids):
                continue
            if self.statuses[pid] in target_statuses:
                matched.append(pid)
                if not dry_run:
                    self.statuses[pid] = "pending"
                    self.attempts[pid] = 0
        return {"requeued": len(matched), "problem_ids": matched, "dry_run": dry_run}

    def publish_cluster_tree(
        self,
        *,
        model: str,
        tree_doc: dict,
        release_tag=None,
        verify_doc=None,
        manifest_doc=None,
        artifact_rel_dir=None,
        set_current: bool = True,
    ):
        self.publish_calls.append(
            {
                "model": model,
                "release_tag": release_tag,
                "artifact_rel_dir": artifact_rel_dir,
                "set_current": set_current,
                "tree_doc": tree_doc,
                "verify_doc": verify_doc,
                "manifest_doc": manifest_doc,
            }
        )
        return {
            "tree_id": 99,
            "model": model,
            "version": tree_doc.get("version"),
            "release_tag": release_tag,
            "is_current": set_current,
            "nodes": 12,
            "artifact_rel_dir": artifact_rel_dir,
        }

    def pread_attr(self, rel_path: str, offset: int, length: int):
        key = (rel_path, int(offset), int(length))
        self.pread_calls.append(key)
        if key not in self.blobs:
            raise FileNotFoundError(f"missing blob {key}")
        return self.blobs[key]

    def sessions_all_count(self, model: str) -> int:
        return len({C.usable_sid(r.get("session_id")) or r["trace_id"] for r in self.bound_rows}) + 5

    def iter_bound_problems(self, model: str, itersize: int = 10000):
        for r in self.bound_rows:
            if r["model"] == model:
                yield dict(r)


def _sample_row(
    pid: int,
    *,
    model: str = "aime_fast",
    trace_id: str = "t1",
    session_id: str = "s1",
    scope: str = "turn",
    turn_index: int = 0,
    problem_index: int = 0,
    component: str = "finquery",
    label: str = "取数超时",
    severity: str = "P1",
    cluster_code: str | None = None,
    is_edge: bool = False,
    attr_rel: str = "eval_output/aime_fast/2026/1129/attribution_part_0000.jsonl.zst",
    attr_offset: int = 0,
    attr_len: int = 128,
    req_dt: datetime.datetime | None = None,
    problem_detail: dict | None = None,
):
    req_dt = req_dt or datetime.datetime(2026, 11, 29, 6, 0, 0, tzinfo=datetime.timezone.utc)
    row = {
        "problem_id": pid,
        "output_id": 100 + pid,
        "input_id": 200 + pid,
        "model": model,
        "biz_day": datetime.date(2026, 11, 29),
        "trace_id": trace_id,
        "scope": scope,
        "turn_index": turn_index,
        "problem_index": problem_index,
        "severity": severity,
        "component": component,
        "component_family": component,
        "label": label,
        "cluster_code": cluster_code,
        "is_edge": is_edge,
        "tags": [],
        "attr_offset": attr_offset,
        "attr_len": attr_len,
        "attr_rel": attr_rel,
        "session_id": session_id,
        "user_id": "u1",
        "batch_id": "2026-11-29",
        "case_id": trace_id,
        "request_time": req_dt,
        "question_text": "AAPL 营收是多少",
    }
    if problem_detail is not None:
        row["problem_detail"] = problem_detail
    return row


class TestPGClusterHTTP(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pg_cluster_v48_")
        self.data_root = os.path.join(self.tmp, "data_root")
        os.makedirs(os.path.join(self.data_root, "cluster_tree"), exist_ok=True)
        self._orig_root = PG.ROOT
        self._orig_append_ledger = PG.append_ledger
        self.ledger_rows = []
        PG.ROOT = self.tmp
        PG.append_ledger = lambda row: self.ledger_rows.append(row)
        os.symlink(os.path.join(ROOT, "VERSION.json"), os.path.join(self.tmp, "VERSION.json"))
        os.symlink(os.path.join(ROOT, "taxonomy"), os.path.join(self.tmp, "taxonomy"))

    def tearDown(self):
        PG.ROOT = self._orig_root
        PG.append_ledger = self._orig_append_ledger
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_resolve_data_core_url_priority(self):
        rt_dir = os.path.join(self.data_root, ".runtime")
        os.makedirs(rt_dir, exist_ok=True)
        with open(os.path.join(rt_dir, "pg_endpoint.json"), "w", encoding="utf-8") as fh:
            json.dump({"host": "10.244.166.137", "port": 5432}, fh)

        clean_env = {"DATA_CORE_URL": "", "DATA_CORE_BIND_URL": "", "DATA_CORE_HEALTH_URL": ""}
        with mock.patch.dict(os.environ, clean_env, clear=False):
            # 1) 显式参数最高优先，自动剥离 /api/v1/data-core 后缀
            self.assertEqual(
                PG.resolve_data_core_url("http://10.1.2.3:5003/api/v1/data-core/clusters/bind", self.data_root),
                "http://10.1.2.3:5003",
            )
            # 2) 未配 env 且跨机时回落到 .runtime/pg_endpoint.json 的 host + :5003
            self.assertEqual(PG.resolve_data_core_url(None, self.data_root), "http://10.244.166.137:5003")
            # 2b) 同机 Pod（hostname 或本机 IP 命中）自动折回 127.0.0.1:5003，避免开鉴权后 Pod IP 401
            with open(os.path.join(rt_dir, "pg_endpoint.json"), "w", encoding="utf-8") as fh:
                json.dump({"host": "10.244.166.137", "hostname": "same-pod-host", "port": 5432}, fh)
            with mock.patch("socket.gethostname", return_value="same-pod-host"):
                self.assertEqual(PG.resolve_data_core_url(None, self.data_root), "http://127.0.0.1:5003")
            with open(os.path.join(rt_dir, "pg_endpoint.json"), "w", encoding="utf-8") as fh:
                json.dump({"host": "10.244.166.137", "port": 5432}, fh)
            with mock.patch.object(PG, "_local_host_ips", return_value={"127.0.0.1", "10.244.166.137"}):
                self.assertEqual(PG.resolve_data_core_url(None, self.data_root), "http://127.0.0.1:5003")
            # 3) pg_endpoint.json 也不存在时回退 127.0.0.1:5003
            self.assertEqual(PG.resolve_data_core_url(None, os.path.join(self.tmp, "missing")), "http://127.0.0.1:5003")

        # 4) DATA_CORE_URL 优先于旧 DATA_CORE_BIND_URL 与 pg_endpoint.json
        with mock.patch.dict(
            os.environ,
            {
                "DATA_CORE_URL": "http://10.9.9.9:5003/",
                "DATA_CORE_BIND_URL": "http://10.8.8.8:5003/api/v1/data-core/clusters/bind",
            },
            clear=False,
        ):
            self.assertEqual(PG.resolve_data_core_url(None, self.data_root), "http://10.9.9.9:5003")

    def test_http_json_bearer_token_and_prefix_warning(self):
        captured_reqs = []

        class _FakeResp:
            def __init__(self, body: bytes):
                self._body = body

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class _FakeOpener:
            def open(self, req, timeout=None):
                captured_reqs.append(req)
                return _FakeResp(b'{"ok": true, "data": {"x": 1}}')

        PG._TOKEN_PREFIX_WARNED = False
        with (
            mock.patch.dict(os.environ, {"DATA_CORE_API_TOKEN": "pure_secret_xyz", "DATA_CORE_TOKEN": "fallback_tok"}, clear=False),
            mock.patch("urllib.request.build_opener", return_value=_FakeOpener()),
        ):
            res = PG.http_json("http://127.0.0.1:5003/api/v1/data-core/health")
        self.assertTrue(res["ok"])
        self.assertEqual(captured_reqs[0].get_header("Authorization"), "Bearer pure_secret_xyz")

        # DATA_CORE_API_TOKEN 为空时回落读取 DATA_CORE_TOKEN
        with (
            mock.patch.dict(os.environ, {"DATA_CORE_API_TOKEN": "", "DATA_CORE_TOKEN": "alt_secret_456"}, clear=False),
            mock.patch("urllib.request.build_opener", return_value=_FakeOpener()),
        ):
            PG.http_json("http://127.0.0.1:5003/api/v1/data-core/health")
        self.assertEqual(captured_reqs[1].get_header("Authorization"), "Bearer alt_secret_456")

        # 误带 admin: 前缀时输出明确 stderr 告警
        PG._TOKEN_PREFIX_WARNED = False
        stderr_buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"DATA_CORE_API_TOKEN": "admin:bad_prefix", "DATA_CORE_TOKEN": ""}, clear=False),
            mock.patch("urllib.request.build_opener", return_value=_FakeOpener()),
            mock.patch("sys.stderr", stderr_buf),
        ):
            PG.http_json("http://127.0.0.1:5003/api/v1/data-core/health")
        self.assertIn("角色前缀", stderr_buf.getvalue())

    def test_hydrate_prefers_http_payload_and_falls_back_to_zst_pread(self):
        rel = "a.zst"
        doc = {
            "turns": [{"problem": [{"component": "finquery", "label": "L0", "definition": "def_zst", "reason": "r_zst"}]}],
            "session_problem": [{"component": "answer-synthesis", "label": "LS", "definition": "def_sess", "reason": "r_sess"}],
        }
        backend = FakeDataCoreBackend(data_root=self.data_root, blobs={(rel, 100, 500): doc})
        rows = [
            _sample_row(1, problem_detail={"definition": "def_http", "reason": "r_http"}),
            _sample_row(2, scope="turn", turn_index=0, problem_index=0, attr_rel=rel, attr_offset=100, attr_len=500),
            _sample_row(3, scope="session", turn_index=0, problem_index=0, attr_rel=rel, attr_offset=100, attr_len=500),
        ]
        hydrated = PG.hydrate_claimed_rows(rows, backend)
        self.assertEqual(hydrated[1]["definition"], "def_http")
        self.assertEqual(hydrated[2]["definition"], "def_zst")
        self.assertEqual(hydrated[3]["definition"], "def_sess")
        # 行 1 走 HTTP payload 不调 pread；行 2/3 同帧只 pread 1 次
        self.assertEqual(len(backend.pread_calls), 1)

    def test_incremental_dry_run_is_strictly_readonly(self):
        rows = [_sample_row(1, problem_detail={"definition": "d", "reason": "r"})]
        backend = FakeDataCoreBackend(data_root=self.data_root, pending_rows=rows)
        gw_called = []
        res = PG.run_incremental_model(
            backend,
            "aime_fast",
            dry_run=True,
            gateway_checker=lambda: gw_called.append(1) or ["http://gw"],
        )
        self.assertEqual(res["rc"], 0)
        self.assertEqual(res["status"], "dry_run")
        self.assertEqual(res["pending"], 1)
        self.assertEqual(backend.claim_calls, [])
        self.assertEqual(backend.bind_calls, [])
        self.assertEqual(backend.fail_calls, [])
        self.assertEqual(gw_called, [])

    def test_incremental_poison_pill_isolation_then_clean_second_round_and_requeue(self):
        rel = "a.zst"
        doc = {"turns": [{"problem": [{"definition": "行超限"}, {"definition": "缺字段"}]}]}
        t_later = datetime.datetime(2026, 11, 29, 8, 30, 0, tzinfo=datetime.timezone.utc)
        pending = [
            _sample_row(101, trace_id="t101", session_id="None", problem_index=0, component="finquery", req_dt=t_later, problem_detail={"definition": "行超限", "reason": "oom"}),
            _sample_row(102, trace_id="t102", session_id="s102", problem_index=1, component="finquery", problem_detail={"definition": "缺字段", "reason": "missing"}),
            _sample_row(103, trace_id="t103", session_id="s103", problem_index=2, component="watchlist-ops-unknown-999", problem_detail={"definition": "未知组件", "reason": "boom"}),
        ]
        bound_after = [
            _sample_row(101, trace_id="t101", session_id="t101", problem_index=0, component="finquery", cluster_code="S3.M3.2.1", attr_rel=rel, attr_offset=0, attr_len=50, req_dt=t_later),
            _sample_row(102, trace_id="t102", session_id="s102", problem_index=1, component="finquery", cluster_code="S3.M4.1", attr_rel=rel, attr_offset=0, attr_len=50),
        ]
        today_tag = f"v{PG.pipeline_version()}_{PG.now_local().strftime('%Y%m%d')}"
        backend = FakeDataCoreBackend(
            data_root=self.data_root,
            pending_rows=pending,
            blobs={(rel, 0, 50): doc},
            bound_rows=bound_after,
            trees=[
                {
                    "tree_id": 2,
                    "model": "aime_fast",
                    "version": PG.pipeline_version(),
                    "release_tag": today_tag,
                    "total_items": 2,
                    "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "nodes": [{"code": "S3.M4.1"}],
                }
            ],
        )

        def fake_classify(work_dir, concurrency, repair_log):
            out = os.path.join(work_dir, "assign", "S3_c001.out.jsonl")
            with open(out, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"seq": 101, "path": "S3.M3.2", "edge": False}) + "\n")
                fh.write(json.dumps({"seq": 102, "path": "S3.M4.1", "edge": True}) + "\n")
            return 0

        def fake_l4(work_dir, leaves_csv, concurrency, *, force=False):
            out = os.path.join(work_dir, "assign", "zz_l4.out.jsonl")
            with open(out, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"seq": 101, "path": "S3.M3.2.1", "edge": False}) + "\n")
            return 0

        # 第一轮：103 被显式隔离为 unregistered，101/102 完成 L3+L4 并 bind + 触发 HTTP publish
        res1 = PG.run_incremental_model(
            backend,
            "aime_fast",
            l4_leaves=["S3.M3.2"],
            classify_runner=fake_classify,
            l4_runner=fake_l4,
            gateway_checker=lambda: ["http://gw"],
        )
        self.assertEqual(res1["rc"], 1)
        self.assertEqual(res1["unregistered"], 1)
        self.assertEqual(res1["bound"], 2)
        self.assertEqual(res1["l4_upgraded"], 1)
        self.assertTrue(res1["published"])
        self.assertEqual(backend.statuses[103], "unregistered")
        self.assertEqual(backend.fail_calls[0]["items"][0]["status"], "unregistered")
        self.assertEqual(backend.fail_calls[0]["items"][0]["problem_id"], 103)
        self.assertEqual(len(backend.publish_calls), 1)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "logs", "unregistered_aime_fast.json")))

        # 第二轮：毒丸 103 不再被 claim -> 干净 noop (rc=0)
        res2 = PG.run_incremental_model(
            backend,
            "aime_fast",
            gateway_checker=lambda: self.fail("noop 轮不应探活网关"),
        )
        self.assertEqual(res2["rc"], 0)
        self.assertEqual(res2["status"], "noop")
        self.assertEqual(res2["fetched"], 0)

        # requeue 后可重新被 claim
        rq = backend.requeue_clusters(model="aime_fast", statuses=["unregistered"])
        self.assertEqual(rq["requeued"], 1)
        self.assertEqual(rq["problem_ids"], [103])
        self.assertEqual(backend.statuses[103], "pending")
        reclaimed = backend.claim_clusters("aime_fast", worker_id="w2", mode="l3", limit=10)
        self.assertEqual([r["problem_id"] for r in reclaimed], [103])

    def test_incremental_classify_partial_failure_distinguishes_nofit_and_transient(self):
        pending = [
            _sample_row(201, component="finquery", problem_detail={"definition": "d1", "reason": "r1"}),
            _sample_row(202, component="finquery", problem_detail={"definition": "d2", "reason": "r2"}),
        ]
        backend = FakeDataCoreBackend(data_root=self.data_root, pending_rows=pending)

        def fake_classify_fail(work_dir, concurrency, repair_log):
            with open(os.path.join(work_dir, "unresolved_S3_c001.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    [
                        {"seq": 201, "repair": "none", "model_path": "S3.M9.9", "error": "no matching leaf"},
                        {"seq": 202, "repair": "error", "error": "http 429 timeout"},
                    ],
                    fh,
                    ensure_ascii=False,
                )
            return 1

        res = PG.run_incremental_model(
            backend,
            "aime_fast",
            classify_runner=fake_classify_fail,
            gateway_checker=lambda: ["http://gw"],
        )
        self.assertEqual(res["rc"], 1)
        self.assertEqual(res["failed"], 2)
        items_by_pid = {it["problem_id"]: it for it in backend.fail_calls[0]["items"]}
        self.assertEqual(items_by_pid[201]["max_attempts"], 1)  # 明确缺叶立即隔离
        self.assertEqual(items_by_pid[202]["max_attempts"], 3)  # 瞬时异常允许重试
        self.assertEqual(backend.statuses[201], "failed")
        self.assertEqual(backend.statuses[202], "pending")

    def test_incremental_gateway_blocked_and_no_bind_release_leases_to_pending(self):
        pending = [_sample_row(301, component="finquery", problem_detail={"definition": "d", "reason": "r"})]
        backend = FakeDataCoreBackend(data_root=self.data_root, pending_rows=pending)

        # 网关阻塞 -> 租约退回 pending，返回 rc=3
        res_blk = PG.run_incremental_model(
            backend,
            "aime_fast",
            gateway_checker=lambda: [],
        )
        self.assertEqual(res_blk["rc"], 3)
        self.assertEqual(backend.statuses[301], "pending")
        self.assertEqual(backend.fail_calls[-1]["items"][0]["status"], "pending")

        # --no-bind -> 分类后不回填、退回 pending 且不循环重领
        def fake_classify_ok(work_dir, concurrency, repair_log):
            with open(os.path.join(work_dir, "assign", "S3_c001.out.jsonl"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"seq": 301, "path": "S3.M4.1", "edge": False}) + "\n")
            return 0

        res_nb = PG.run_incremental_model(
            backend,
            "aime_fast",
            claim_batch_size=1,
            limit=5,
            no_bind=True,
            classify_runner=fake_classify_ok,
            gateway_checker=lambda: ["http://gw"],
        )
        self.assertEqual(res_nb["rc"], 0)
        self.assertEqual(res_nb["status"], "classified_no_bind")
        self.assertEqual(res_nb["fetched"], 1)  # 不重复循环领取
        self.assertEqual(backend.bind_calls, [])
        self.assertEqual(backend.statuses[301], "pending")

    def test_publish_model_writes_10_files_flips_symlink_and_calls_http_publish(self):
        rel = "a.zst"
        doc = {
            "turns": [{"problem": [{"definition": "def_l4_1"}, {"definition": "def_l4_2"}]}],
            "session_problem": [{"definition": "def_sess"}],
        }
        bound = [
            _sample_row(1, trace_id="t1", session_id="s1", scope="turn", problem_index=0, component="finquery", cluster_code="S3.M3.2.1", attr_rel=rel, attr_offset=0, attr_len=20),
            _sample_row(2, trace_id="t1", session_id="s1", scope="turn", problem_index=1, component="finquery", cluster_code="S3.M3.2.2", attr_rel=rel, attr_offset=0, attr_len=20),
            _sample_row(3, trace_id="t2", session_id="s2", scope="session", problem_index=0, component="finquery", cluster_code="S3.M4.1", is_edge=True, attr_rel=rel, attr_offset=0, attr_len=20),
        ]
        backend = FakeDataCoreBackend(data_root=self.data_root, blobs={(rel, 0, 20): doc}, bound_rows=bound)
        res = PG.publish_model(backend, "aime_fast", release_tag="v4.8.0_20261129", rebind_all=True)

        self.assertEqual(res["agg"]["total_items"], 3)
        self.assertEqual(res["agg"]["total_sessions"], 2)
        self.assertEqual(res["agg"]["verify"], "err=0,mismatch=0")
        self.assertEqual(res["rebound"], 3)
        self.assertEqual(len(backend.publish_calls), 1)
        pub = backend.publish_calls[0]
        self.assertEqual(pub["artifact_rel_dir"], "cluster_tree/aime_fast/v4.8.0_20261129")

        # 校验本地落盘 10 件套 + current 软链原子指向新版本（不含 item_index.jsonl）
        rel_dir = os.path.join(self.data_root, "cluster_tree", "aime_fast", "v4.8.0_20261129")
        cur_link = os.path.join(self.data_root, "cluster_tree", "aime_fast", "current")
        self.assertTrue(os.path.islink(cur_link))
        self.assertEqual(os.readlink(cur_link), "v4.8.0_20261129")
        files = sorted(os.listdir(rel_dir))
        self.assertEqual(files, sorted(PG.DELIVERABLE_FILES))
        self.assertNotIn("item_index.jsonl", files)

        # 验证父叶 sessions 并集去重
        l3_m32 = next(
            l3
            for l1 in pub["tree_doc"]["tree"]["children"]
            for l2 in l1["children"]
            for l3 in l2["children"]
            if l3["id"] == "S3.M3.2"
        )
        self.assertEqual(l3_m32["count"], 2)
        self.assertEqual(l3_m32["sessions"], 1)
        self.assertEqual(l3_m32["samples"][0]["definition"], "def_l4_1")
        # rebind_all 走 HTTP bind_clusters
        self.assertEqual(len(backend.bind_calls), 1)
        self.assertEqual(backend.bind_calls[0]["tree_id"], 99)

    def test_backfill_l4_http_claim_bind_fail_and_dry_run(self):
        l4_rows = [
            _sample_row(501, component="finquery", cluster_code="S3.M3.2", is_edge=True, problem_detail={"definition": "d1", "reason": "r1"}),
            _sample_row(502, component="finquery", cluster_code="S3.M3.2", is_edge=False, problem_detail={"definition": "d2", "reason": "r2"}),
        ]
        backend = FakeDataCoreBackend(
            data_root=self.data_root,
            l4_rows=l4_rows,
            trees=[{"tree_id": 5, "model": "aime_fast", "nodes": []}],
        )
        backend.query_clusters_rows = [{"model": "aime_fast", "l3_leaf": "S3.M3.2", "l4_subleaf": "", "problem_cnt": 2}]

        dry = PG.run_backfill_l4_model(backend, "aime_fast", ["S3.M3.2"], dry_run=True)
        self.assertEqual(dry["candidates"], 2)
        self.assertEqual(backend.claim_calls, [])

        def fake_l4(work_dir, leaves_csv, concurrency, *, force=False):
            with open(os.path.join(work_dir, "assign", "zz_l4.out.jsonl"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"seq": 501, "path": "S3.M3.2.1", "edge": False}) + "\n")
            return 0

        res = PG.run_backfill_l4_model(
            backend,
            "aime_fast",
            ["S3.M3.2"],
            l4_runner=fake_l4,
            gateway_checker=lambda: ["http://gw"],
        )
        self.assertEqual(res["rc"], 0)
        self.assertEqual(res["bound"], 1)
        self.assertEqual(backend.claim_calls[0]["mode"], "l4")
        self.assertEqual(backend.bind_calls[0]["bindings"][0]["cluster_code"], "S3.M3.2.1")
        self.assertTrue(backend.bind_calls[0]["bindings"][0]["is_edge"])
        # 未下钻的 502 上报 clusters/fail
        self.assertEqual(backend.fail_calls[0]["items"][0]["problem_id"], 502)

    def test_dynamic_models_and_http_recall(self):
        backend = FakeDataCoreBackend(data_root=self.data_root, models=["aime_v2_pro", "aime_nano"])
        self.assertEqual(PG.resolve_models(backend, "auto", ""), ["aime_v2_pro", "aime_nano"])
        self.assertEqual(PG.resolve_models(backend, "auto", "aime_nano"), ["aime_nano"])

        backend.traces_items = [
            {
                "input_id": 77,
                "biz_day": "2026-11-29",
                "max_severity": "P0",
                "problem_count": 1,
                "clustered_problems": 1,
                "trace_id": "tr_77",
                "session_id": "s_77",
                "question_text": "特斯拉毛利率",
            }
        ]
        backend.details_by_input[77] = {
            "attribution": {
                "turns": [{"problem": [{"severity": "P0", "component": "finquery", "label": "取数错", "definition": "口径错", "reason": "证据"}]}]
            }
        }
        buf = io.StringIO()
        args = PG.build_parser().parse_args(["recall", "--model", "aime_v2_pro", "--node", "S3.M3.2", "--full"])
        with mock.patch.object(PG, "_make_backend", return_value=backend), mock.patch("sys.stdout", buf):
            rc = PG.cmd_recall(args)
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("matched_traces=1", out)
        self.assertIn("特斯拉毛利率", out)
        self.assertIn("口径错", out)

    def test_incremental_logs_l4_unfit_and_cli_evolve_rollback_parse(self):
        unfit_log = os.path.join(self.tmp, "unfit.jsonl")
        runtime_dir = os.path.join(self.tmp, "tax_rt")
        backend = FakeDataCoreBackend(
            data_root=self.data_root,
            pending_rows=[
                _sample_row(
                    601,
                    trace_id="t601",
                    session_id="sess_601",
                    problem_index=0,
                    component="终稿生成轮",
                    problem_detail={"definition": "d601", "reason": "r601", "label": "权证混用"},
                )
            ],
        )

        def fake_cls(work_dir, concurrency, repair_log):
            with open(os.path.join(work_dir, "assign", "S9_c001.out.jsonl"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"seq": 601, "path": "S9.M2.1", "edge": False}) + "\n")
            return 0

        def fake_l4(work_dir, leaves_csv, concurrency, force=False):
            with open(os.path.join(work_dir, "assign", "zz_l4.out.jsonl"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"seq": 601, "path": "S9.M2.1.1", "edge": True, "unfit": True}) + "\n")
            return 0

        with mock.patch.dict(os.environ, {"CLUSTER_L4_RUNTIME_DIR": runtime_dir, "CLUSTER_L4_UNFIT_LOG": unfit_log}):
            res = PG.run_incremental_model(
                backend,
                "aime_fast",
                l4_leaves=["S9.M2.1"],
                auto_publish_new_leaf=False,
                classify_runner=fake_cls,
                l4_runner=fake_l4,
                gateway_checker=lambda: ["http://gw"],
            )
            self.assertEqual(res["rc"], 0)
            self.assertEqual(res["l4_upgraded"], 1)
            self.assertTrue(os.path.isfile(unfit_log))
            recs = [json.loads(l) for l in open(unfit_log, encoding="utf-8") if l.strip()]
            self.assertEqual(len(recs), 1)
            self.assertEqual((recs[0]["problem_id"], recs[0]["leaf"], recs[0]["session_id"]), (601, "S9.M2.1", "sess_601"))

            # CLI evolve-l4 / rollback-l4 解析与调度
            args_ev = PG.build_parser().parse_args(["evolve-l4", "--propose-only", "--mode", "extend", "--only-leaves", "S9.M2.1"])
            with (
                mock.patch.object(PG, "_make_backend", return_value=backend),
                mock.patch("l4_evolve.run_evolve", return_value={"accepted": [], "rejected": []}) as ev_mock,
            ):
                self.assertEqual(PG.cmd_evolve_l4(args_ev), 0)
            self.assertTrue(ev_mock.call_args.kwargs["propose_only"])

            args_rb = PG.build_parser().parse_args(["rollback-l4", "--target", "S5.M4.2"])
            with mock.patch.object(PG, "_make_backend", return_value=backend):
                self.assertEqual(PG.cmd_rollback_l4(args_rb), 0)

    def test_force_backfill_l4_terminates_without_infinite_loop(self):
        # 1) HTTP 回退分支：重复返回已见过 pid 且 limit=0 时必须立即终止，并刷新 is_edge=False
        row_a = _sample_row(
            701,
            trace_id="t701",
            session_id="s701",
            problem_index=0,
            component="终稿生成轮",
            cluster_code="S9.M2.1.2",
            is_edge=True,
            problem_detail={"definition": "母公司", "reason": "r"},
        )
        backend = FakeDataCoreBackend(data_root=self.data_root, pending_rows=[], l4_rows=[row_a])
        # 让 claim(force_l4=True) 每次都返回同一批（模拟 5003 无游标重复返回）
        def fake_claim(model, **kw):
            return [dict(backend.l4_queue[701], problem_detail={"definition": "母公司", "reason": "r"})]

        backend.claim_clusters = fake_claim  # type: ignore[method-assign]

        def fake_l4(work_dir, leaves_csv, concurrency, force=False):
            with open(os.path.join(work_dir, "assign", "zz_l4.out.jsonl"), "w", encoding="utf-8") as fh:
                for line in open(os.path.join(work_dir, "items.jsonl"), encoding="utf-8"):
                    seq = json.loads(line)["seq"]
                    fh.write(json.dumps({"seq": seq, "path": "S9.M2.1.2", "edge": False}) + "\n")
            return 0

        res_http = PG.run_backfill_l4_model(
            backend,
            "aime_fast",
            ["S9.M2.1"],
            force=True,
            limit=0,
            claim_batch_size=1,
            l4_runner=fake_l4,
            gateway_checker=lambda: ["http://gw"],
        )
        self.assertEqual(res_http["candidates"], 1)
        self.assertEqual(res_http["bound"], 1)
        self.assertFalse(backend.bind_calls[0]["bindings"][0]["is_edge"], "force 重钻应允许刷新旧 edge=True 为 False")

        # 2) RO 游标分支：按 problem_id > after_pid 严格递增翻页直到空
        ro_rows = [
            {
                "problem_id": pid,
                "component": "终稿生成轮",
                "label": f"l{pid}",
                "cluster_code": "S9.M2.1.2",
                "is_edge": True,
                "scope": "turn",
                "turn_index": 0,
                "problem_index": 0,
                "attr_offset": 0,
                "attr_len": 10,
                "attr_rel": "r.zst",
                "session_id": f"s{pid}",
            }
            for pid in (801, 802, 803)
        ]

        class _FakeCur:
            def __init__(self, data):
                self._data = data

            def fetchall(self):
                return self._data

        class _FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, _sql, params):
                _model, after_pid, _exact, _pref, lim = params
                return _FakeCur([r for r in ro_rows if r["problem_id"] > after_pid][:lim])

        backend_ro = FakeDataCoreBackend(
            data_root=self.data_root,
            blobs={("r.zst", 0, 10): {"turns": [{"problem": [{"definition": "d", "reason": "r"}]}]}},
        )
        backend_ro.connect_ro = lambda _app="ro": _FakeConn()  # type: ignore[attr-defined]
        res_ro = PG.run_backfill_l4_model(
            backend_ro,
            "aime_fast",
            ["S9.M2.1"],
            force=True,
            limit=0,
            claim_batch_size=2,
            l4_runner=fake_l4,
            gateway_checker=lambda: ["http://gw"],
        )
        self.assertEqual(res_ro["candidates"], 3)
        self.assertEqual(res_ro["bound"], 3)
        self.assertEqual([b["problem_id"] for c in backend_ro.bind_calls for b in c["bindings"]], [801, 802, 803])

    def test_backfill_l4_interrupt_restores_clustered_instead_of_pending(self):
        # 1) 网关阻塞时，已有 cluster_code 的 L4 在飞租约应通过 bind_clusters 恢复为 clustered，而非 fail(status=pending)
        row_blocked = _sample_row(
            901,
            component="finquery",
            cluster_code="S3.M3.2",
            is_edge=True,
            problem_detail={"definition": "d1", "reason": "r1"},
        )
        backend_blocked = FakeDataCoreBackend(
            data_root=self.data_root,
            l4_rows=[row_blocked],
            trees=[{"tree_id": 5, "model": "aime_fast", "nodes": []}],
        )
        res_blocked = PG.run_backfill_l4_model(
            backend_blocked,
            "aime_fast",
            ["S3.M3.2"],
            gateway_checker=lambda: [],
        )
        self.assertEqual(res_blocked["rc"], 3)
        self.assertEqual(backend_blocked.fail_calls, [])
        self.assertEqual(len(backend_blocked.bind_calls), 1)
        self.assertIsNone(backend_blocked.bind_calls[0]["tree_id"])
        self.assertIsNone(backend_blocked.bind_calls[0]["cluster_version"])
        self.assertEqual(
            backend_blocked.bind_calls[0]["bindings"],
            [{"problem_id": 901, "cluster_code": "S3.M3.2", "is_edge": True, "tags": []}],
        )
        self.assertEqual(backend_blocked.l4_statuses[901], "clustered")

        # 2) l4_runner 异常中断时，同样应恢复为 clustered 且不调 fail_clusters
        row_err = _sample_row(
            902,
            component="finquery",
            cluster_code="S3.M3.2",
            is_edge=False,
            problem_detail={"definition": "d2", "reason": "r2"},
        )
        backend_err = FakeDataCoreBackend(
            data_root=self.data_root,
            l4_rows=[row_err],
            trees=[{"tree_id": 5, "model": "aime_fast", "nodes": []}],
        )

        def boom_l4(_work_dir, _leaves_csv, _concurrency, *, force=False):
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            PG.run_backfill_l4_model(
                backend_err,
                "aime_fast",
                ["S3.M3.2"],
                l4_runner=boom_l4,
                gateway_checker=lambda: ["http://gw"],
            )
        self.assertEqual(backend_err.fail_calls, [])
        self.assertEqual(len(backend_err.bind_calls), 1)
        self.assertEqual(
            backend_err.bind_calls[0]["bindings"],
            [{"problem_id": 902, "cluster_code": "S3.M3.2", "is_edge": False, "tags": []}],
        )
        self.assertEqual(backend_err.l4_statuses[902], "clustered")


if __name__ == "__main__":
    unittest.main()
