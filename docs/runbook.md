# 运行手册（AIME / 弗吉尼亚｜Data Core HTTP + PG 16 版）

> 收到「跑一下 AIME / 查一下聚类 / 隔离重入队」时按本文执行。架构现状见 [handoff.md](handoff.md)，异常排查见 [troubleshooting.md](troubleshooting.md)。

## 0. 固定前提

| 项 | 值 |
|---|---|
| 渠道 / 后端 | `aime` / `pg`（由 `.deploy/env.sh` 固定，权限 `600`） |
| 机器 | 弗吉尼亚 `aime_rsi_data` |
| 代码目录 | `/mnt/aime_eval_ssd/code/2_cluster_algorithm` |
| Data Core 基地址 | `DATA_CORE_URL`（默认 `http://127.0.0.1:5003`，未配时自动读 `.runtime/pg_endpoint.json`） |
| 鉴权 | `DATA_CORE_API_TOKEN`（兼容 `DATA_CORE_TOKEN`，纯密钥**不要带 `admin:` 等前缀**，所有 HTTP 走 Bearer） |
| 模型列表 | `CLUSTER_MODELS=auto`（由 `GET /monitor/summary` 动态发现，无硬编码） |
| 并发 / 节奏 | 并发 **4**；守护每 **900 秒（15 分钟）**增量回填 + 每日 **CST 04:00** 自动发版 |

**不要在本机跑生产**：本机改代码，然后 `./deploy_local.sh aime` 同步并预检。

## 1. 开始前

```bash
ssh aime_rsi_data
cd /mnt/aime_eval_ssd/code/2_cluster_algorithm
source .deploy/env.sh          # 必须：加载 venv / DATA_CORE_URL / TOKEN / 网关 / TZ
bin/preflight.sh               # 8 项纯 HTTP 预检：0 FAIL 且 0 BLOCKED 才可开跑
python3 bin/pg_cluster.py status
```

与守护进程共享 `runs/.lock` 并发锁；手动做大批次发版或补钻时建议先按 §5 暂停守护。

## 2. 常用命令

### 2.1 手动触发一轮增量回填（HTTP `claim` → `bind` / `fail`）

```bash
python3 bin/pg_cluster.py incremental
python3 bin/pg_cluster.py incremental --only aime_fast --limit 2000
python3 bin/pg_cluster.py incremental --dry-run          # 纯只读查 monitor/summary，不调 /clusters/claim
python3 bin/pg_cluster.py incremental --no-bind          # 试跑分类后释放租约回 pending，不回填
```

- 无可领取待聚条目时秒级 `noop`，不探活归类网关。
- 遇到未登记组件时：合法行照常回填，未登记行立即上报 `POST /clusters/fail(status="unregistered")` 隔离并落盘 `logs/unregistered_<model>.json`（首轮 `rc=1` 告警，次轮起自动跳过不再死循环）。
- 网关阻塞（`rc=3`）或进程被 `SIGINT`/`SIGTERM` 中断时：自动把在飞租约无损退回 `pending`（不消耗 `cluster_attempts`）。

### 2.2 登记新组件 / 补叶后重入队（`POST /clusters/requeue`）

```bash
# 先预览将被重入队的隔离问题
python3 bin/pg_cluster.py requeue --model aime_expert --statuses unregistered --dry-run
# 确认后重入队，再跑一轮增量即可补聚
python3 bin/pg_cluster.py requeue --model aime_expert --statuses unregistered,failed
python3 bin/pg_cluster.py incremental --only aime_expert
```

### 2.3 手动整树发版（本地只读流式聚合 10 件套 + `POST /clusters/publish`）

```bash
python3 bin/pg_cluster.py publish                        # 生成 10 件套、切 current 软链、调 POST /clusters/publish
python3 bin/pg_cluster.py publish --only aime_expert --dry-run
python3 bin/pg_cluster.py publish --rebind-all           # 仅大改分类法时全量分批调 POST /clusters/bind 重绑
```

### 2.4 新增 L4 叶子后补钻历史条目（HTTP `claim(mode="l4")`）

```bash
python3 bin/pg_cluster.py backfill-l4 --leaves S9.M5.1,S9.M5.2 --limit 5000
python3 bin/pg_cluster.py backfill-l4 --leaves S9.M5.1 --dry-run   # 只读估算，不领租约
# 重判已下钻条目加 --force；补钻完执行一次 publish 刷新整树报告
```

### 2.5 按节点召回样本（纯 HTTP `GET /query/traces` + `GET /detail/<id>`）

```bash
python3 bin/pg_cluster.py recall --model aime_fast --node S9.M5.1 --limit 5 --full
```

## 3. 一轮内部做了什么

```text
增量（每 15 分钟，全 HTTP 状态机）
  POST /api/v1/data-core/clusters/claim (mode=l3, limit=500 循环至 5000, lease=1800s, include_payload=true)
    → 校验组件：未登记立即 POST /clusters/fail(status="unregistered") 隔离
    → 分片（60/片）→ classify.py（L3）→ 缺叶 nofit 上报 failed(max_attempts=1)，瞬时失败 max_attempts=3
    → 命中 12 个 L4 父叶时调 l4_apply.py
    → 分批（500/批）POST /clusters/bind（服务端自动置 clustered 并清租约）
    → 首次命中休眠叶 或 到达 CST 04:00 窗口 → 自动触发整树发版

整树发版（每日 / 手动 / 新叶触发）
  本地 PG 只读流式游标 iter_bound_problems 聚合全量有效问题（避免 200 条分页 HTTP 拉全库）
    → 仅对各叶代表性抽样做 Zstd pread 补 definition
    → 产出 10 件静态交付物、严格校验 verify.json（errors=0, locator_mismatch=0）
    → 写入 cluster_tree/<model>/v<ver>_<YYYYMMDD>/ 并原子切换 current 软链
    → POST /api/v1/data-core/clusters/publish 写入 PG cluster_trees / cluster_nodes
```

## 4. 监控与验收口径

```bash
tmux ls
tail -f logs/incremental-aime.log
cat logs/incr_status_aime.json
tail -n 6 runs/_runs.jsonl
python3 bin/pg_cluster.py status
```

满足以下四条即正常：
1. `tmux ls` 同时存在 `cluster-incr-aime` 与 `cluster-watch-aime`；
2. `logs/incr_status_aime.json` 中 `rc=0`；
3. `pg_cluster.py status` 显示 `5003 health: ok=True`，各模型 `pending` 维持低位或归零，`current` 指向最新日快照；
4. `/mnt/aime_eval_ssd/1_aime/cluster_tree/<model>/current/verify.json` 满足 `errors=0`、`locator_mismatch=0`。

## 5. 停 / 起守护与容器重建自愈

```bash
# 维护期暂停（必须先放 runs/.daemon_pause，否则 eval_supervisor.sh 30s 内会自动拉起）
touch runs/.daemon_pause
tmux kill-session -t cluster-watch-aime
tmux kill-session -t cluster-incr-aime

# 恢复（幂等一键补齐 /opt/cluster-venv + tzdata + 双守护）
rm -f runs/.daemon_pause
bash bin/ensure_aime_pg_daemon.sh
```

- **5003 开启 Token 鉴权时的切换步骤**：在本机 `.deploy/local.conf` 写入 `VA_DATA_CORE_URL` 与纯密钥 `VA_DATA_CORE_API_TOKEN` → 执行 `./deploy_local.sh aime`（自动 `chmod 600 .deploy/env.sh`）→ `ssh aime_rsi_data "tmux kill-session -t cluster-incr-aime && bash /mnt/aime_eval_ssd/code/2_cluster_algorithm/bin/ensure_aime_pg_daemon.sh"` 让守护重新加载环境变量。

## 6. 变更与回滚

- 代码或分类法变更：本地 `python3 bin/taxonomy_lint.py` + `python3 bin/pack_cluster_pkg.py --sync` + `python3 -m unittest discover -s tests -p "test_*.py"` 通过后，执行 `./deploy_local.sh aime`。
- 问财通道（乌兰 `eval_data`）仍保持文件模式（`bin/channel_daemon.sh wencai` / `bin/run_trees.sh`），不受 AIME PG/HTTP 改造影响。
