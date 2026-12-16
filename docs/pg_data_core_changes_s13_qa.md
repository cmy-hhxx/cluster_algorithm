# `pg_data_core` 配合 `S13` 异常生成拦截与 QA 上下文接入契约

> 对应聚类版本：**4.10.0+**｜目标代码根：`/opt/pg_data_core/pg_data_core/`  
> 所有改动保持向后兼容：`cluster_algorithm` 在未收到 `final_answer` 时自动跳过 `S13` 拦截、正常退化运行。

## 改动总览

| 优先级 | 项 | 核心目的 |
|---|---|---|
| **P0** | `POST /api/v1/data-core/clusters/claim` 透传最终答复 `final_answer` + `finish_reason` | 让增量聚类按 `trace_id` 粒度执行 `S13`（空白中断/截断乱码/兜底报错/空壳无结论）前置拦截，并在 `S9`/`S11` 归类时附带呈现摘要 |
| **P1** | `public.eval_outputs` 暴露 `final_answer`（及可选 `finish_reason`）供只读游标流式扫描 | 让 `bin/pg_cluster.py backfill-s13` 对百万级存量条目零 LLM 成本跑一轮干跑抽检与定向回刷 |
| **确认** | `POST /api/v1/data-core/clusters/bind` 兼容 `l1_stage='S13'` | 确认无硬编码 `S1..S12` 白名单拦截 |

---

## 1. [P0] `/clusters/claim` (`include_payload=true`) 透传 `final_answer` 与 `finish_reason`

### 现状
- 目前 `claim` 返回每条 `eval_problems` 的 `question_text` 与 `problem_detail`，但不包含模型最终交付给用户的文本 `final_answer`。

### 改动要求
1. 在 `include_payload=true` 时，每条返回记录附加以下可选字段（取自对应 `eval_outputs` / 原始 trace 的最终 assistant 输出）：
   - `final_answer: str | null`：
     - **严禁清洗掉诊断标签**：完整保留 `<think>`、`<tool_call>`、`<vis-html>`、`{"visual":"unknown",...}`、`[citation:1]` 等结构标签；
     - 若原文为空串 `""`，**必须原样返回 `""`（不要转成 `null`）**——聚类侧约定 `null` 表示“上游未提供该字段（跳过 S13）”，`""` 表示“真实空答复（命中 `S13.M3.1`）”；
     - 为控制单条租约响应体积，若单条超过 16,384 字符，可保留前 8,000 字符 + `\n...[省略 N 字]...\n` + 后 8,000 字符（不要在 `<tool_call>`/`<think>` 中间粗暴截断尾窗）。
   - `finish_reason: str | null`：上游流式或推理接口原始结束原因（如 `"stop"` / `"length"` / `"error"` / `"timeout"` / `"cancelled"`，缺失返回 `null` 或 `""`）。
   - `answer_len: int | null`（可选）：原始 `final_answer` 未截断总字符数。
2. 同一 `trace_id` 在同一批 `claim` 中有多条 `eval_problems` 时，允许按需在每行携带（或在服务端复用同一字符串引用）；聚类侧已按 `trace_id` 去重判定，同一 trace 命中的 `S13.*` 会同步绑定该 trace 下全部 `problem_id`。

---

## 2. [P1] 存量 `S13` 回刷只读数据源支持

`bin/pg_cluster.py backfill-s13` 默认先跑 `--dry-run`（输出各叶命中数与每叶随机 30 条人工抽检），确认后再加 `--apply` 调 `/clusters/bind` 写库：

1. **推荐方案**：在 `public.eval_outputs` 表（或物化读取视图）增加 `final_answer TEXT` 与 `finish_reason TEXT`（随 ETL 入库写入，并一次性回填历史 `eval_outputs`）。
   - `bin/pg_cluster.py` 的 `iter_traces_for_s13()` 会自动检测 `information_schema.columns`：若存在 `eval_outputs.final_answer`，即走本地只读游标流式扫描，零 HTTP 分页开销。
2. **过渡方案（未改表前）**：直接导出一份离线 JSONL（每行 `{"trace_id": "...", "model": "...", "question": "...", "final_answer": "...", "finish_reason": "..."}`），通过 `--answers-jsonl <path>` 传入 `backfill-s13`，脚本会自动通过只读游标映射 `trace_id → problem_id` 完成抽检与回刷。

---

## 3. `bind_problem_clusters` 与 `publish-cluster` 兼容性确认

- `bind_problem_clusters` 按 `cluster_code.split(".")` 拆出 `l1_stage`（将收到 `"S13"`）、`l2_mechanism`（`"M1"` / `"M3"`）、`l3_leaf`（如 `"S13.M3.1"`）、`l4_subleaf`（`null`），无新增表结构需求。
- 请确认 `pg_data_core` 内无硬编码 `S1..S12` 枚举校验，且 `publish-cluster` 写入 `cluster_nodes` 时正常接纳 `S13` 节点。
- 注意：`S13` 重绑定已有 `problem_id` 时，差异条件 `p.cluster_code IS DISTINCT FROM new_code` 会自然触发更新并补写 `public.changes`（与既有契约一致）。

---

## 4. 联调验收检查

1. 构造 2 条 mock 数据调 `POST /api/v1/data-core/clusters/claim`（`include_payload=true`）：一条 `final_answer=""`、一条 `final_answer` 含 `<vis-html ref="..."/>` 正常正文：
   - 返回体保留 `""`（非 `null`）与原始 `<vis-html>` 标签；
   - 跑 `python3 bin/pg_cluster.py incremental --only <model> --limit 10` 后，`""` trace 下全部 problem 绑定为 `S13.M3.1`，正常 trace 仍走 `S1`–`S12`。
2. 跑一次存量干跑抽检（零写库）：
   - `python3 bin/pg_cluster.py backfill-s13 --only aime_fast --limit 10000`
   - 检查输出报告 `logs/backfill_s13_*.md` 中每叶命中分布与 30 条抽样，误杀率 `< 2%` 后再追加 `--apply --publish`。
