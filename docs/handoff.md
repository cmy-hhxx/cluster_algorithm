# 交接：AIME 聚类（弗吉尼亚｜Data Core HTTP + PG 16 原生版）

> 快照 **2026-11-29 CST**｜版本 **4.8.0**｜后端 **Data Core HTTP + PG 16（静态发版只读游标）**
> 写给接手的人：先看这一份。日常操作见 [runbook.md](runbook.md)，异常排查见 [troubleshooting.md](troubleshooting.md)。

## 1. 一分钟结论

AIME 的生产聚类运行在**弗吉尼亚（`aime_rsi_data`）**，所有增量状态机、查询与树发版元数据全部通过 **Data Core HTTP（`DATA_CORE_URL/api/v1/data-core/*`）**完成；模型列表由 `GET /monitor/summary` 动态发现（无硬编码）：

- **唯一状态真源是 PG `public.eval_problems`**（`cluster_status ∈ {pending, claimed, clustered, unregistered, failed}`，不再扫旧 `.jsonl`、不再维护本地 `run_merged` 基线、不再生成 `cases/badcase/goldencase_aime.jsonl`）。
- **HTTP 租约增量 + 毒丸隔离**：tmux 守护每 **15 分钟（900s）**调 `POST /clusters/claim(mode="l3", include_payload=true)` 分批领取租约 → 跑 L3 + L4 → `POST /clusters/bind` 回填；未登记组件立即调 `POST /clusters/fail(status="unregistered")` 隔离，彻底消除 15 分钟死循环重扫；补登记后 `python3 bin/pg_cluster.py requeue` 一键重入队。
- **跨机与鉴权就绪**：统一基地址 `DATA_CORE_URL`（未配时从 `/mnt/aime_eval_ssd/1_aime/.runtime/pg_endpoint.json` 解析 `host:5003`，最后回退 `http://127.0.0.1:5003`）；支持纯密钥 `DATA_CORE_API_TOKEN`（兼容 `DATA_CORE_TOKEN`，`Authorization: Bearer <SECRET>`，严禁带 `admin:` 等前缀），`.deploy/env.sh` 强制 `chmod 600`。
- **按日/新叶整树发版**：每日 **CST 04:00** 窗口（及首次命中休眠叶时）用本地只读流式游标 `iter_bound_problems` 聚合 50 万+ 条有效问题生成 **10 件静态交付物**，原子切换 `cluster_tree/<model>/current -> v<ver>_<YYYYMMDD>`，最后调 `POST /clusters/publish` 写入 PG `cluster_trees`/`cluster_nodes`。
- **模块边界**：`bench_module/` 已整体迁回 `eval_data_server/dynamic_bench/` 并从本仓删除；`bin/run_trees.sh` / `bin/discover_trees.py` 等文件模式流水线仅保留给问财通道（`channel_daemon.sh wencai`）。

## 2. 连接服务器与三分钟自检

```bash
ssh aime_rsi_data
cd /mnt/aime_eval_ssd/code/2_cluster_algorithm
source .deploy/env.sh
tmux ls                                   # cluster-incr-aime / cluster-watch-aime
bin/preflight.sh                          # 8 项预检：0 FAIL / 0 BLOCKED（纯 HTTP）
python3 bin/pg_cluster.py status          # 5003 health + 动态模型队列 + current tag
cat logs/incr_status_aime.json            # 最近一轮 rc / 时间
tail -n 6 runs/_runs.jsonl                # 最近增量与发版账本
```

连接信息唯一来源为仓库根 `.servers.conf`（已 gitignore）；端口 `2473`，容器重启或换端口后先 `ssh -O exit aime_rsi_data`。

## 3. 目录与关键路径

```text
/mnt/aime_eval_ssd/
├── 1_aime/                                         AIME_DATA_ROOT（冷数据与交付根）
│   ├── .runtime/pg_endpoint.json                   5003/PG 动态发现地址
│   ├── eval_output/<model>/<YYYY>/<MMDD>/*.jsonl.zst
│   └── cluster_tree/<model>/
│       ├── current -> v<ver>_<YYYYMMDD>            原子软链
│       └── v<ver>_<YYYYMMDD>/                      10 个交付文件（不含 item_index.jsonl）
└── code/2_cluster_algorithm/
    ├── bin/pg_cluster.py                           Data Core HTTP 主入口（status/incremental/publish/backfill-l4/requeue/recall）
    ├── runs/_runs.jsonl                            增量与发版统一账本
    ├── runs/_pg_delta/<model>/                     增量临时工作目录（成功后自动清理）
    ├── runs/_pg_publish/<model>/out/               发版暂存目录
    ├── logs/                                       incremental/watchdog/failures/missing_leaf/unregistered
    └── .deploy/                                    env.sh（chmod 600）+ DEPLOYED.json + 字体
```

> `/opt/cluster-venv/pyvenv.cfg` 已开启 `include-system-site-packages = true`，同时具备 `PIL`（画图）与系统 Python 的 `psycopg` / `zstandard`。

## 4. 自动增量与看门狗

```text
tmux: cluster-incr-aime   bin/channel_daemon.sh aime
        └─ 每 900s: python3 bin/pg_cluster.py incremental --concurrency 4 --daily-publish-hour 4
             ├─ POST /clusters/claim(mode=l3, include_payload=true, lease=1800s)
             ├─ 未登记组件 -> POST /clusters/fail(status=unregistered) 隔离；网关阻塞/中断 -> pending
             ├─ L3 归类 → L4 下钻 → 分批 POST /clusters/bind
             └─ 命中休眠新叶 / 到达 CST 04:00 窗口 → 本地只读流式聚合 + POST /clusters/publish

tmux: cluster-watch-aime  bin/watch_daemon.sh aime
        └─ 每 300s 检查 cluster-incr-aime，缺失即拉起
```

**停 / 起（维护期先放暂停标记，避免 `eval_supervisor.sh` 30s 内自动自愈拉回）：**

```bash
# 停（维护期间）
touch runs/.daemon_pause
tmux kill-session -t cluster-watch-aime
tmux kill-session -t cluster-incr-aime

# 恢复（或一键自愈：自动补齐 /opt/cluster-venv + tzdata + 双守护）
rm -f runs/.daemon_pause
bash bin/ensure_aime_pg_daemon.sh
```

> 容器重建自愈：`/opt/eval_supervisor.sh`（已备份至 `/mnt/aime_eval_ssd/.service_backup/`）每 30 秒巡检，若检测到 `/opt/cluster-venv` 或聚类 tmux 会话缺失且无 `runs/.daemon_pause`，在 `5003` 就绪后自动调用 `bin/ensure_aime_pg_daemon.sh` 恢复环境与双守护。

## 5. 交付物（每棵树 10 件）

| 文件 | 说明 |
|---|---|
| `cluster_brief.md` | **一页纸结论**（Top 问题、L4 高优子类、机制层分布），业务先看这个 |
| `cluster_summary.md` | 段 / 机制 / 标签 / L4 分布及各段 Top 模式 |
| `cluster_tree.json` / `.txt` | 结构化主树与终端树形打印（经 `POST /clusters/publish` 写入 PG） |
| `leaves.tsv` | 叶子明细表 |
| `syndrome.md` / `.json` | 会话级失效机制共现组合 |
| `cluster_matrix.png` | 环节 × 机制热力图 |
| `MANIFEST.json` / `verify.json` | 产物校验和与自检报告（强制 `errors=0` 且 `locator_mismatch=0`） |

> 原 1GB+ 的 `item_index.jsonl` 已由 PG `public.eval_problems` 取代；按节点召回样本请用 `python3 bin/pg_cluster.py recall --model <model> --node S9.M5.1 --limit 5 --full`。

## 6. 风险与铁律

- **毒丸隔离与严格分类法门禁**：未登记组件写 `logs/unregistered_<model>.json` 并同步上报 `POST /clusters/fail(status="unregistered")`（首轮 `rc=1` 告警，次轮起不再重扫）；缺叶 `nofit` 上报 `status="failed", max_attempts=1`；补齐组件/叶子并部署后，用 `python3 bin/pg_cluster.py requeue --model <model>` 重入队。
- **跨机鉴权配置**：5003 开启 Token 鉴权前，在本机 `.deploy/local.conf` 配置 `VA_DATA_CORE_URL` 与纯密钥 `VA_DATA_CORE_API_TOKEN`（禁止 `admin:` 前缀），执行 `./deploy_local.sh aime` 自动渲染 `chmod 600 .deploy/env.sh` 并重启 `cluster-incr-aime`。
- **代码同步**：服务器无 `.git`，本机改完后统一 `./deploy_local.sh aime`，版本以 `.deploy/DEPLOYED.json` 为准。
