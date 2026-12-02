"""工具执行器：模型给指令，这里做校验、执行、留痕、出错兜底。

为什么不抛异常：模型填错参数、查询报错都是"无效调用"，
要变成一条 status=error 的 trace 让测试能断言，而不是被异常吞掉。

上下文隔离（企业级链路模型）：
  _TURN_CTX[trace_id][turn_index] = ctx
一个 trace 内多轮各自独立，避免 turn2 的查询覆盖 turn1 的 last_result；
同时提供 prior_turns() 让编排层把前几轮的已解析事实注入模型，实现多轮继承。
"""
from __future__ import annotations

import time

from datetime import datetime

from . import tool_schemas, turn_state
from .executor import run
from .nl2sql import compile
from .rag import get_index
from .time_parser import compare_window
from ..observability import trace
from .models import QueryPlan, TimeRange, Filter, ResultSnapshot

MAX_ROUNDS = 3          # 模型最多决策轮数，超过判超限

# trace 级上下文：trace_id -> turn_index -> ctx
# 同一 trace 内按轮隔离，跨 trace 完全不串数据。
_TURN_CTX: dict[str, dict[int, dict]] = {}


def reset_ctx(trace_id: str | None = None, turn_index: int | None = None) -> None:
    """清理上下文，测试隔离用。不传参数则全清。"""
    if trace_id is None:
        _TURN_CTX.clear()
        return
    if turn_index is None:
        _TURN_CTX.pop(trace_id, None)
    else:
        turns = _TURN_CTX.get(trace_id)
        if turns is not None:
            turns.pop(turn_index, None)


def start_turn(trace_id: str, turn_index: int, query: str,
               *, session_id: str = "", user_id: str = "") -> dict:
    """登记本轮并开始记录。

    query / session_id / user_id 作为本轮元信息写入，供后续 prior_turns()
    构造"会话历史"上下文——这是多轮继承的数据源。
    """
    ctx = _TURN_CTX.setdefault(trace_id, {}).setdefault(turn_index, {})
    ctx.update({
        "query": query,
        "session_id": session_id,
        "user_id": user_id,
        "turn_index": turn_index,
    })
    # 状态机与结果版本化：每轮独立初始化，新一轮从 INIT 重来。
    # setdefault 保证重入 start_turn 不会抹掉已经写入的 results/final_ref。
    ctx.setdefault("state", turn_state.INIT)
    ctx.setdefault("results", {})
    ctx.setdefault("final_ref", None)
    return ctx


def get_ctx(trace_id: str | None = None, turn_index: int | None = None) -> dict:
    """读取某轮上下文快照（编排层补齐响应字段用）。

    返回副本，避免调用方改动污染工具链状态。
    """
    if not trace_id:
        return {}
    turns = _TURN_CTX.get(trace_id, {})
    if turn_index is None:
        return {ti: dict(c) for ti, c in turns.items()}
    return dict(turns.get(turn_index, {}))


def final_snapshot(ctx: dict) -> ResultSnapshot | None:
    """取本轮已锁定的交付结果快照。

    出口、导出、下钻、对比、跨轮继承统一走这里——不读会被覆盖的 last_result。
    """
    ref = ctx.get("final_ref")
    if not ref:
        return None
    snap = (ctx.get("results") or {}).get(ref)
    return snap if isinstance(snap, ResultSnapshot) else None


def resolve_final(ctx: dict, args: dict) -> ResultSnapshot:
    """消费类工具解析 result_ref：传了就校验，没传用 final_ref。

    模型显式传错 ref 时报错而不是静默用主结果——让错误可断言，
    同时不强迫模型必须填对这个可选参数。
    """
    snap = final_snapshot(ctx)
    ref = args.get("result_ref")
    if ref:
        target = (ctx.get("results") or {}).get(ref)
        if target is None:
            raise ValueError(f"result_ref 不存在: {ref}")
        if snap is None or ref != snap.ref:
            raise ValueError(f"result_ref 不是本轮主结果: {ref}（final_ref={snap.ref if snap else None}）")
        return target
    if snap is None:
        raise ValueError("没有可消费的主结果，请先调用 query_metrics")
    return snap


def prior_turns(trace_id: str, before_turn: int) -> list[dict]:
    """取本 trace 内 before_turn 之前各轮的"已解析事实"。

    只返回真实发生过的事：用户原话 + query_metrics 成功写回的 plan 摘要。
    编排层据此构造 system 上下文，让模型继承指标/维度/时间窗/过滤条件。
    没有取数成功的轮次只有 query，不会被当成事实强塞给模型。
    """
    turns = _TURN_CTX.get(trace_id, {})
    out = []
    for ti in sorted(turns):
        if ti >= before_turn:
            continue
        ctx = turns[ti]
        item = {"turn_index": ti, "query": ctx.get("query", "")}
        # 继承「上一轮真正交付给用户的那次查询」，不是最后写入的变量——
        # 后者会被同轮的辅助查询覆盖（HP-019/HP-037 的隐患）。
        snap = final_snapshot(ctx)
        plan = snap.plan if snap is not None else None
        if plan is not None:
            item.update({
                "business_line": plan.business_line,
                "metrics": list(plan.metrics),
                "dimensions": list(plan.dimensions),
                "date_start": plan.time_range.start if plan.time_range else None,
                "date_end": plan.time_range.end if plan.time_range else None,
                "filters": [{"column": f.column, "value": f.value} for f in plan.filters],
            })
        item["row_count"] = len(snap.result.rows) if snap is not None else None
        out.append(item)
    return out


def _handlers() -> dict:
    """工具名 -> 执行函数。集中在这里，注册新工具只改这一处。"""
    from .config import business_lines, semantic
    from .models import QueryPlan, TimeRange

    def query_metrics(a: dict, u, ctx: dict) -> dict:
        allowed_cols = {
            str(d["column"]) for d in semantic()["dimensions"].values() if d.get("column")
        }
        filters = []
        for f in (a.get("filters") or []):
            col, val = f.get("column"), f.get("value")
            if col not in allowed_cols:
                raise ValueError(f"不支持的过滤列: {col}")
            if val in (None, ""):
                continue
            filters.append(Filter(column=col, op="=", value=str(val)))

        plan = QueryPlan(
            business_line=a["business_line"],
            metrics=a["metrics"],
            dimensions=a.get("dimensions", []),
            time_range=TimeRange(start=a["date_start"], end=a["date_end"]),
            filters=filters,
        )
        compiled = compile(plan, u)
        result = run(compiled)

        # 空结果诊断：SQL 成功执行但 0 行时，区分四种合法成因。
        # 诊断失败不抛给上层——主路径必须保证"空集也能出 result"。
        from .empty_diagnosis import diagnose
        diag = diagnose(plan, result, u)
        result.empty_kind = diag.kind
        result.diagnosis_code = diag.code
        result.diagnosis_detail = diag.detail or {}

        payload = {
            "row_count": len(result.rows),
            "columns": result.columns[:10],
            "rows": result.rows[:5],          # 摘要，不塞全量
            "sql": compiled.sql,
            "view": compiled.view,
            "empty_kind": diag.kind,
            "diagnosis_code": diag.code,
            "diagnosis_detail": diag.detail or {},
        }
        # 结果版本化：SQL 执行成功即建快照并锁 final_ref——空集也是合法交付结果，
        # 不建快照会让出口 snap=None 误判成 fallback（BD-001 病根）。
        # 后续 query_metrics 仍生成 ref 存进 results，但不覆盖 final_ref。
        ref = f"result_{len(ctx['results']) + 1:03d}"
        ctx["results"][ref] = ResultSnapshot(
            ref=ref, plan=plan, result=result, sql=compiled.sql,
            meta=payload, round=ctx.get("round_no", 0),
            ts=datetime.now().isoformat(timespec="milliseconds"),
        )
        if ctx.get("final_ref") is None:
            ctx["final_ref"] = ref
        # 过渡别名：保留给尚未迁移的调用点读，禁止再往这里写新逻辑。
        ctx["last_result"] = result
        ctx["last_plan"] = plan
        ctx["last_meta"] = payload
        payload["result_ref"] = ref
        return payload

    def search_caliber(a: dict, u, ctx: dict) -> dict:
        docs = get_index().search(a["query"], a.get("business_line"), top_k=3)
        return {
            "doc_count": len(docs),
            "docs": [d.ref() for d in docs],
        }

    def compare_period(a: dict, u, ctx: dict) -> dict:
        """同比/环比：复用本期 plan 查对比期，按维度对齐输出当前/对比/差值/率值。

        依赖 query_metrics 的 ctx 快照（last_plan + last_result），因此模型
        必须先调 query_metrics。对比结果单独存 ctx["compare_result"]，
        不覆盖 last_result——避免 r2 的额外 query_metrics 冲掉本期结果（HP-019）。
        """
        snap = resolve_final(ctx, a)
        plan, current = snap.plan, snap.result
        if plan is None or current is None or plan.time_range is None:
            raise ValueError("没有可对比的本期结果，请先调用 query_metrics")
        if plan.business_line != a["business_line"]:
            raise ValueError(f"业务线不一致: 本期 {plan.business_line} vs 对比 {a['business_line']}")

        window = compare_window(plan.time_range.start, plan.time_range.end,
                                a["compare_type"])
        if window is None:
            raise ValueError(f"不支持的对比类型: {a['compare_type']}")
        cs, ce = window

        # 同一 plan，只换时间窗：权限、指标、维度、口径全沿用
        cmp_compiled = compile(plan, u, (cs, ce))
        cmp_result = run(cmp_compiled)

        ndim = len(plan.dimensions)
        nmetric = len(plan.metrics)
        # 对齐策略同编排层 _merge_compare：日期按位置，其余按维度 key
        cmap = {tuple(str(r[i]) for i in range(ndim)): r for r in cmp_result.rows}
        positional = ("date" in plan.dimensions
                      and len(current.rows) == len(cmp_result.rows))

        rows = []
        for idx, r in enumerate(current.rows):
            key = tuple(str(r[i]) for i in range(ndim))
            prev = cmp_result.rows[idx] if positional else cmap.get(key)
            metrics = []
            for j in range(nmetric):
                cur_v = r[ndim + j]
                prev_v = prev[ndim + j] if prev is not None else None
                diff = rate = None
                if isinstance(cur_v, (int, float)) and isinstance(prev_v, (int, float)):
                    diff = round(cur_v - prev_v, 4)
                    if prev_v != 0:
                        rate = round(diff / prev_v, 4)
                metrics.append({
                    "metric": plan.metrics[j],
                    "current": cur_v,
                    "previous": prev_v,
                    "diff": diff,
                    "rate": rate,
                })
            rows.append({"dim": list(key), "metrics": metrics})

        payload = {
            "compare_type": a["compare_type"],
            "business_line": a["business_line"],
            "compare_window": {"start": cs, "end": ce},
            "dimensions": list(plan.dimensions),
            "columns": list(current.columns),
            "rows": rows,
            "sql": cmp_compiled.sql,
            "note": "当前值/对比值按维度对齐；增长率=(当前-对比)/对比，对比期为0时为空",
        }
        # 全量存 turn 上下文，编排层出口据此组装响应；不写 last_result
        ctx["compare_result"] = payload
        return {
            "compare_type": a["compare_type"],
            "compare_window": payload["compare_window"],
            "row_count": len(rows),
            "note": "已算出当前值/对比值/差值/增长率，写在响应的 compare 字段",
        }

    def get_data_dictionary(a: dict, u, ctx: dict) -> dict:
        cfg = semantic()
        return {
            "business_lines": list(business_lines()["business_lines"]),
            "metrics": list(cfg["metrics"]),
            "dimensions": list(cfg["dimensions"]),
        }

    def export_result(a: dict, u, ctx: dict) -> dict:
        from ..export.exporter import create_export_token
        snap = resolve_final(ctx, a)
        token = create_export_token(
            u.user_id, snap.result.columns, snap.result.rows, snap.sql, []
        )
        return {"result_ref": snap.ref, "token": token, "fmt": a.get("fmt", "csv"),
                "row_count": len(snap.result.rows)}

    def drilldown_detail(a: dict, u, ctx: dict) -> dict:
        from .drilldown import create_drilldown_token
        snap = resolve_final(ctx, a)
        token = create_drilldown_token(snap.plan, u)
        return {"result_ref": snap.ref, "token": token,
                "note": "明细请用 /api/drilldown 凭证查看"}

    def query_history(a: dict, u, ctx: dict) -> dict:
        from ..memory import long_term
        rows = long_term.history(u.user_id, a.get("limit", 5))
        return {"history_count": len(rows),
                "recent": [r["query"] for r in rows[:5]]}

    return {
        "query_metrics": query_metrics,
        "search_caliber": search_caliber,
        "compare_period": compare_period,
        "get_data_dictionary": get_data_dictionary,
        "export_result": export_result,
        "drilldown_detail": drilldown_detail,
        "query_history": query_history,
    }


def execute(trace_id: str, turn_index: int, round_no: int, call: dict, user,
            *, session_id: str = "", user_id: str = "") -> dict:
    """校验 → 状态机守卫 → 执行 → 打点，返回给编排层回填给模型。

    返回结构固定：{"status": ok|empty|error, "error": 原因或None, "result": 摘要}

    状态机在 handler 之前拦截：QUERYED/ENRICHED 下重复 QUERY 直接返回
    结构化 error（带 result_ref 指引），主结果不会被覆盖（HP-037 病根）。
    每次转移都记 transition span——allowed=false 的转移是评测断言的证据。
    """
    t0 = time.perf_counter()
    name = call.get("name")
    args = call.get("arguments") or {}
    ctx = _TURN_CTX.setdefault(trace_id, {}).setdefault(turn_index, {})
    ctx.setdefault("state", turn_state.INIT)
    ctx.setdefault("results", {})
    ctx.setdefault("final_ref", None)
    ctx["round_no"] = round_no   # handler 构造 ResultSnapshot 时读（作用域传递）
    from_state = ctx["state"]
    event = turn_state.event_of(name)

    err = tool_schemas.validate_call(name, args)
    status = "ok"
    result: dict = {}

    if err is None:
        allowed, to_state, reason = turn_state.guard(from_state, event)
        trace.transition(
            trace_id, turn_index, round_no,
            from_state=from_state, event=event, to_state=to_state,
            allowed=allowed, reason=reason, final_ref=ctx.get("final_ref"),
            session_id=session_id, user_id=user_id,
        )
        if not allowed:
            # 守卫拒绝：不执行 handler，主结果保持锁定，返回可自我纠正的指引。
            # status 单列为 rejected——这是防御生效，不是执行失败（error），
            # 让 golden 的 no_tool_status:["error"] 不会误判守卫生效为缺陷。
            status = "rejected"
            err = turn_state.reject_error(event, from_state, reason, ctx.get("final_ref"))
        else:
            try:
                handler = _handlers().get(name)
                if handler is None:
                    raise KeyError(f"unknown_tool:{name}")
                result = handler(args, user, ctx)
                # 空集单独标记 status=empty 供测试断言，但它仍是成功执行：
                # 工具已建快照并锁 final_ref，状态必须推进到 QUERYED，
                # 否则本轮 STOP 会从 INIT 直接到 DONE，链路证据断裂。
                if result.get("row_count") == 0 or result.get("doc_count") == 0:
                    status = "empty"
                if event == "QUERY":
                    # 只有真正建了交付快照才推进；守卫拒绝/error 不进这里。
                    if ctx.get("final_ref"):
                        ctx["state"] = to_state
                elif event != "CONSULT":
                    ctx["state"] = to_state
            except Exception as e:
                status = "error"
                err = f"{type(e).__name__}: {e}"
                if from_state != turn_state.FAILED:
                    trace.transition(
                        trace_id, turn_index, round_no,
                        from_state=from_state, event="ERROR", to_state=turn_state.FAILED,
                        allowed=True, reason=err, final_ref=ctx.get("final_ref"),
                        session_id=session_id, user_id=user_id,
                    )
                ctx["state"] = turn_state.FAILED
    else:
        # schema 校验失败也算 ERROR：记一条可断言的 transition
        status = "error"
        trace.transition(
            trace_id, turn_index, round_no,
            from_state=from_state, event="ERROR", to_state=turn_state.FAILED,
            allowed=True, reason=err or "schema_error", final_ref=ctx.get("final_ref"),
            session_id=session_id, user_id=user_id,
        )
        ctx["state"] = turn_state.FAILED

    trace.tool_call(
        trace_id, turn_index, round_no, call.get("id"), name, args, result,
        status, (time.perf_counter() - t0) * 1000,
        error=err, session_id=session_id, user_id=user_id,
        result_ref=result.get("result_ref"), final_ref=ctx.get("final_ref"),
    )
    return {"status": status, "error": err, "result": result}


def mark_done(trace_id: str, turn_index: int, round_no: int,
              *, session_id: str = "", user_id: str = "") -> None:
    """模型本轮不再调工具（STOP）：转移到 DONE 并留痕。"""
    ctx = _TURN_CTX.get(trace_id, {}).get(turn_index)
    if ctx is None:
        return
    from_state = ctx.get("state", turn_state.INIT)
    _, to_state, _ = turn_state.guard(from_state, "STOP")
    trace.transition(
        trace_id, turn_index, round_no,
        from_state=from_state, event="STOP", to_state=to_state,
        allowed=True, final_ref=ctx.get("final_ref"),
        session_id=session_id, user_id=user_id,
    )
    ctx["state"] = to_state
