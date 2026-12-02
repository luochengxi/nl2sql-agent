# Agent 输出正确性企业级改造方案（状态机 + 结果版本化）

> **实施状态（2026-11-25）：阶段 0–4 全部落地**，代码与 golden 已同步。
> 实施中增补两处设计细节：①守卫拒绝的 `status=rejected`（区别于执行失败 `error`），
> 避免 `no_tool_status:["error"]` 误判守卫生效为缺陷；②`$contains` 关键词锚定
> 「华东」而非「华东明细」——实际 reason 是"用户要求展开华东近7日订单明细"。
> 未代跑 golden（用户偏好），自检为 py_compile + 纯内存链路模拟，待用户端到端验证。

> 缘起：HP-037「近7日各区域订单量，展开华东明细」在一轮内产生 3 次工具调用，
> 第 2 次 `query_metrics(filters=华东)` 覆盖了第 1 次正确的 4 行区域结果，
> 出口返回 `[[310]]`。同类问题 HP-019 曾靠 `compare_result` 独立快照规避。
>
> 目标：把「本轮主结果是什么」的决定权从**模型调用顺序**收回到**编排器确定性机制**，
> 不依赖模型「正好不多查」。本文给出完整设计，含状态机、结果版本化、工具契约、
> 出口校验、可观测性与评测适配，以及分阶段落地计划。

---

## 1. 核心判断：问题本质是控制权归属

当前实现里，`ctx["last_result"]` 是一个**无主的共享槽位**：任何 `query_metrics`
成功都往里写，谁最后写谁赢（`dispatcher.py:137-140`）。出口 `orchestrator.py:398-401`
又无条件读它。于是「主结果」实际上由**模型的多余调用**决定。

此前的两个候选方案都属运行时补丁：

| 方案 | 本质 | 局限 |
|---|---|---|
| 首次成功锁定 | 按写入顺序取第一个 | 仍依赖「第一次恰好是主查询」，探查性首查会锁错 |
| `purpose` 显式角色 | 模型自己声明主/辅 | 依赖模型做对更难的语义判断，标错则出口空 |

企业级做法是把防线前移。按「错误在哪一层被挡住」分为四层，越靠下越根本：

| 层 | 机制 | 挡住什么 | 依赖模型正确? |
|---|---|---|---|
| ④ 出口校验 | 意图投影与结果结构比对 | 错误结果生成但不交给用户 | 否 |
| ③ 结果版本化 | `result_ref` + `final_ref`，按标记取值 | 后写覆盖先写 | 否 |
| ② 状态机编排 | 显式状态转移，禁止 `QUERYED → QUERY` | 多余调用产生 | 否 |
| ① 工具契约 | 消费类工具只接受 ref，不接受查询参数 | 错误调用在 schema 层不可表示 | 部分 |

**本方案四层全做**，但以 ② 状态机为核心——它把「允许发生什么」变成代码事实，
其余三层围绕它服务。

---

## 2. 状态机（核心新增）

### 2.1 状态存放位置：turn 级 ctx

状态存在 `ctx["state"]`，而 ctx 本身就是 `_TURN_CTX[trace_id][turn_index]`
（`dispatcher.py:27`）。因此：

- **一个 turn 一个状态实例**，新轮次从 `INIT` 重新开始——这是多轮会话不受影响的根本原因。
- 跨轮继承读的是前一 turn 锁定的 `final_ref` 对应的 plan（见 §2.5），不读「最后写入的变量」。
- `trace_id` 跨轮共享只用于链路聚合，状态不跨轮共享。

### 2.2 状态与事件

状态：`INIT` → `QUERYED` → `ENRICHED` → `DONE`，异常支路 `FAILED`。

事件由工具名映射（`turn_state.py` 内一张表）：

| 事件 | 触发工具 | 是否改变状态 |
|---|---|---|
| `QUERY` | `query_metrics` | 是（INIT→QUERYED） |
| `ENRICH` | `compare_period` / `export_result` / `drilldown_detail` | 是（→ENRICHED） |
| `CONSULT` | `search_caliber` / `get_data_dictionary` / `query_history` | 否（只读咨询） |
| `STOP` | 本轮无 `tool_calls` | 是（→DONE） |
| `ERROR` | 参数校验失败或执行异常 | 是（→FAILED） |

### 2.3 转移表（守卫规则）

| 当前状态 | 事件 | 允许 | 动作 | 新状态 |
|---|---|---|---|---|
| INIT | QUERY 且返回非空 | ✓ | 写 `result_001`，锁 `final_ref` | QUERYED |
| INIT | QUERY 但空结果 | ✓ | 写 ref 但**不锁** final_ref，允许再查 | INIT |
| INIT | ENRICH | ✗ | 拒绝：无主结果可消费 | INIT |
| QUERYED | **QUERY** | **✗** | **拒绝：主结果已锁定（HP-037 病根）** | QUERYED |
| QUERYED | ENRICH | ✓ | 消费 final_ref，写派生结果 | ENRICHED |
| QUERYED | STOP | ✓ | 出口 | DONE |
| ENRICHED | QUERY | ✗ | 拒绝 | ENRICHED |
| ENRICHED | ENRICH | ✓ | 允许多个/重复 enrichment（幂等） | ENRICHED |
| ENRICHED | STOP | ✓ | 出口 | DONE |
| 任意 | ERROR | ✓ | 记 error span，可继续决策 | FAILED |

两个关键边界：

1. **空结果不锁 final_ref**：首查为空时允许再查，避免把「探查性首查」锁死。
2. **同轮内禁止二次 QUERY，改口径走新一轮**：用户说「改成按区域」应产生
   `turn_index+1`，而不是同轮重查。这与现有多轮设计一致，不构成功能损失。

### 2.4 拒绝时的返回结构（让模型能自我纠正）

拒绝不是抛异常（见 `dispatcher.py` 顶部注释：错误要变成可断言的 span），
而是返回结构化 error，并给出下一步指引：

```python
{
    "status": "error",
    "error": ("invalid_transition: 主结果已锁定 result_001。"
              "下钻/导出/对比请直接调用消费工具并传 result_ref=result_001，"
              "不要重新调用 query_metrics。"),
}
```

模型收到后，通常会在下一轮改调 `drilldown_detail`。若仍重复，`MAX_ROUNDS=3` 兜底。

### 2.5 与多轮继承的衔接

`prior_turns()`（`dispatcher.py:73-99`）当前读 `ctx["last_plan"]`。改为读
`ctx["results"][ctx["final_ref"]].plan`：

- 继承的是**上一轮真正交付给用户的那次查询**，而不是最后一次写入。
- 空结果无 final_ref 的轮次不会被当成继承事实（与现有「失败轮不注入」语义一致）。

---

## 3. 结果版本化

### 3.1 数据结构（`models.py` 新增）

```python
@dataclass
class ResultSnapshot:
    ref: str                  # result_001
    plan: QueryPlan
    result: QueryResult       # executor.QueryResult，全量 rows
    sql: str
    meta: dict                # 原 payload：row_count/columns[:10]/rows[:5]/view
    round: int
    ts: str
```

在 turn ctx 中增加：

```python
ctx["results"]: dict[str, ResultSnapshot] = {}
ctx["final_ref"]: str | None = None
ctx["state"]: str = "INIT"
```

### 3.2 query_metrics 写入逻辑（`dispatcher.py:107-141` 改造）

```python
# 原：if result.rows: ctx["last_result"] = result; ctx["last_plan"] = plan
if result.rows:
    ref = f"result_{len(ctx.setdefault('results', {})) + 1:03d}"
    ctx["results"][ref] = ResultSnapshot(
        ref=ref, plan=plan, result=result,
        sql=compiled.sql, meta=payload, round=round_no, ts=now_iso(),
    )
    if ctx.get("final_ref") is None:
        ctx["final_ref"] = ref          # 只有第一次成功锁定为交付结果
    payload["result_ref"] = ref
```

保留 `last_result` / `last_plan` 作为过渡别名（读时转发到 final_ref），
待全部调用点迁移后删除——不改 golden 语义，不外露旧行为缺陷。

### 3.3 出口读取（`orchestrator.py:398-401` 改造）

```python
ctx = dispatcher.get_ctx(trace_id, turn_index)
snap = dispatcher.final_snapshot(ctx)     # ctx["results"][ctx["final_ref"]]
```

`compare` 快照逻辑（`orchestrator.py:406-419`）保留，但来源改为
`ctx["results"][final_ref]`，不再依赖可漂移的 `last_result`。

---

## 4. 工具契约改造（`tool_schemas.py`）

### 4.1 query_metrics 返回 ref

在 description 里明确：「返回 `result_ref`，下钻/导出/对比必须使用该 ref」。

### 4.2 消费类工具接受 ref

| 工具 | 现有参数 | 改动 |
|---|---|---|
| `compare_period` | `business_line`, `compare_type` | 增 `result_ref`（可选，缺省用 final_ref） |
| `export_result` | `fmt` | 增 `result_ref` |
| `drilldown_detail` | `reason` | 增 `result_ref` |

服务端处理：若模型传了 ref，校验它存在且等于 final_ref，否则 error；
若不传，用 final_ref。这样既不强迫模型填对，又杜绝消费错误结果。

注意：这些工具本身**没有** `business_line`/`metrics`/`filters` 参数，
所以无法重新查数——契约层面已经限制了「重新查询」的可能，缺口只在
「隐式取 last_result」，改为显式 final_ref 即补齐。

### 4.3 prompt 调整（`orchestrator.py:332-335`）

原文「导出和下钻必须先调 query_metrics 拿到结果」容易被理解成
「要为下钻单独查一次」。改为：

> 一次取数只调用一次 query_metrics，它返回 result_ref。
> 下钻、导出、对比直接用该 result_ref 调用对应工具，不要再次查询。

---

## 5. 出口校验 guard（新增 `src/core/output_guard.py`）

在组装 `ChatResponse` 之前执行，校验「意图的可验证投影」与结果结构一致：

```python
def validate(ctx, req) -> list[str]:
    fails = []
    ref = ctx.get("final_ref")
    if not ref or ref not in ctx.get("results", {}):
        return ["没有已锁定的最终结果"]
    snap = ctx["results"][ref]
    rows = snap.result.rows
    if not rows:
        fails.append("最终结果为空")
    # 维度/列一致性：plan 声明的维度应能在 columns 中找到对应列
    for d in snap.plan.dimensions:
        col = semantic()["dimensions"].get(d, {}).get("column")
        if col and col not in snap.meta.get("columns_all", []):
            fails.append(f"维度 {d} 的列缺失")
    # SQL 与结果同源
    if snap.sql not in (ctx.get("last_meta") or {}).get("sql", snap.sql):
        fails.append("SQL 与结果快照不一致")
    return fails
```

校验失败时：记 `guard_blocked` span（`kind="guard"`），返回 `fallback`，
**不返回错误结果**。这是测试左移——golden 里的一部分断言在运行时也生效。

边界：guard 只做结构一致性，不做语义正确性（「各区域是否真有 4 行」由 golden 断言）。
两者职责分离，避免 guard 变成不可靠的 NLP 判定。

---

## 6. 可观测性增强（`observability/trace.py`）

新增 `kind="transition"` span，让状态机可审计、可断言：

```python
def transition(trace_id, turn_index, round_no, *,
               from_state, event, to_state, allowed, reason="",
               final_ref=None, session_id="", user_id="") -> None:
    _write({
        "ts": ..., "trace_id": trace_id, "span_id": uuid.uuid4().hex[:8],
        "kind": "transition", "session_id": session_id, "user_id": user_id,
        "turn_index": turn_index, "round": round_no,
        "from_state": from_state, "event": event, "to_state": to_state,
        "allowed": allowed, "reason": reason, "final_ref": final_ref,
    })
```

同时给 `tool_call` span 增加 `result_ref` / `final_ref` 字段。
`trace(trace_id, turn_index)` 查询接口不变。

---

## 7. 评测体系适配

### 7.1 runner 支持包含断言（HP-037 的 reason）

`run_fc100.py` 新增通用操作符 `$contains`：

```python
def _arg_equal(want, got, key: str) -> bool:
    if key == "dimensions":
        return _dims_equal(want, got)
    if isinstance(want, dict) and "$contains" in want:
        return isinstance(got, str) and want["$contains"] in got
    return got == want
```

`check_hard` 中原 `(got == want)` 改为调用 `_arg_equal(want, got, key)`。
HP-037 golden 的 `expected_tools[1].args_contract.reason` 改为：

```json
"reason": {"$contains": "华东明细"}
```

yaml 同步：

```yaml
      reason:
        $contains: 华东明细
```

### 7.2 golden 新增状态断言（防回归）

新增可选字段 `verdict.state_expect`：

```yaml
    state_expect:
      final_ref: result_001
      rejected_events: ['QUERY@QUERYED']
      allowed_transitions: ['INIT->QUERYED', 'QUERYED->ENRICHED']
```

runner 从 `trace.transition` span 中核对：
- 不存在被拒绝的 QUERYED→QUERY 时，`rejected_events` 为空；
- HP-037 这类「模型确实多查」的用例，断言**存在**一次 `allowed=false` 的
  QUERYED→QUERY，证明守卫生效（而不是靠模型学乖）。

### 7.3 报告增强

`records[]` 增加 `final_ref`、`state_trace`（transition 摘要），
`resp_digest` 带 `result_ref`，便于定位是哪一版结果被交付。

---

## 8. 文件级改动清单

| 文件 | 改动 | 阶段 |
|---|---|---|
| `docs/Agent输出正确性企业级改造方案.md` | 本文档 | — |
| `src/core/turn_state.py`（新） | 状态定义、事件映射、转移表、守卫、拒绝消息 | 1 |
| `src/core/models.py` | `ResultSnapshot`；`ChatResponse` 加 `result_ref` | 1 |
| `src/core/dispatcher.py` | ctx 增 results/final_ref/state；版本化写入；`final_snapshot()`；`prior_turns()` 改读 final_ref；消费工具改读 final_ref；`execute()` 接入守卫 | 1 |
| `src/core/orchestrator.py` | 初始化 state；守卫接入；出口读 final_snapshot；prompt 改；compare 快照来源改 | 1 |
| `src/observability/trace.py` | `transition()` span；tool_call 增 ref 字段 | 1 |
| `src/core/tool_schemas.py` | query_metrics 返回 ref；三个消费工具加 `result_ref` | 2 |
| `src/core/output_guard.py`（新） | 出口结构一致性校验 + guard span | 3 |
| `tests/golden/run_fc100.py` | `$contains`；state 断言；报告增 ref/transition | 1 / 4 |
| `tests/golden/golden_cases_fc100.jsonl/.yaml` | HP-037 reason 改 `$contains`；新增 `state_expect`（HP-037/019/030） | 1 / 4 |
| `tests/golden/fc100_testpoints.md` | 同步 HP-037 测试点说明 | 1 |

---

## 9. 分阶段落地与验证

| 阶段 | 内容 | 验证点 | 预期 |
|---|---|---|---|
| 0 止血 | HP-037 reason 改 `$contains` + runner 支持 | `--id HP-037 --skip-soft` | 仅剩前 3 条红（真实缺陷，如实暴露） |
| 1 核心 | 状态机 + 结果版本化 + 出口读 final_ref + transition span | 同上 | 4 条全绿；trace 有一次 `allowed=false` 的 QUERYED→QUERY |
| 2 契约 | schema 加 result_ref + prompt 改 + 消费工具强制 ref | 全量 `--skip-soft` | 无新增失败；HP-019/020/021 对比断言仍绿 |
| 3 guard | 出口校验 + guard span | 构造不一致结果（自测） | 返回 fallback 而非错误结果 |
| 4 评测 | golden `state_expect` + 报告增强 | `--id HP-037 --id HP-030` | 状态断言可捕获回归 |

验证命令（用户自行执行，助手不代跑）：

```bash
cd ~/nl2sql-agent
.venv/bin/python tests/golden/run_fc100.py --id HP-037 --skip-soft
.venv/bin/python tests/golden/run_fc100.py --id HP-030 --skip-soft
.venv/bin/python tests/golden/run_fc100.py --category happy_path --skip-soft
```

---

## 10. 风险与边界

| 风险 | 处理 |
|---|---|
| 模型被拒绝后卡死或反复重试 | `MAX_ROUNDS=3` 兜底；拒绝消息给出明确下一步 |
| 首查是探查性查询被误锁 | 空结果不锁 final_ref（§2.3 边界 1） |
| guard 过严误杀合法结果 | guard 只查结构一致性，语义留给 golden |
| 旧调用点仍读 `last_result` | 过渡期保留别名转发，迁移完成后删除 |
| 多轮会话状态串扰 | 状态存 turn 级 ctx，`trace_id` 只做链路聚合 |
| 跨轮继承读到被覆盖的 plan | `prior_turns()` 改读 final_ref 对应快照（§2.5） |

## 11. 设计原则固化

- **控制权归属**：「本轮主结果是什么」由编排器确定性决定，不由模型调用顺序决定。
- **错误不可表示优于运行时补救**：工具契约能挡住的，不留到守卫；守卫能挡住的，不留到测试。
- **如实暴露**：golden 期望值不因实现缺陷而放宽；断言方式（如 `$contains`）的改进
  只针对「语义等价的表达差异」，不针对「结果错误」。
- **可观测**：每次状态转移都是 span，评测断言与线上排查共用同一份证据。
