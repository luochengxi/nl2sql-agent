"""编排层：取数主流程状态机（唯一的"总指挥"）。

流程（技术方案拆解 §13）：
  问句 -> 权限画像 -> 短期记忆(指代消解) -> 意图识别 -> 澄清?
       -> 口径 RAG -> 业务线/数据集 -> SQL 编译(权限下推)
       -> 只读校验 -> 执行 -> 呈现 -> 导出/下钻/反馈
       -> 写回记忆 + 审计 + 指标

每个环节都是独立模块，这里只负责"按什么顺序调用、什么条件下终止"。
"""
from __future__ import annotations

from dataclasses import replace

from .config import business_lines, semantic, settings
from .drilldown import create_drilldown_token
from .executor import QueryResult, run
from .intent import build_plan, slots_from_plan
from ..memory.long_term import record_query
from ..memory.session_store import Turn, get_store
from .models import ChatRequest, ChatResponse, QueryPlan, Suggestion
from .nl2sql import compile
from .permission import PermissionDenied, load_user, scope_label
from .rag import get_index
from .time_parser import describe
from ..defects.registry import get_registry
from ..export.exporter import create_export_token
from ..observability import audit, metrics

# F17 结果缓存：同 SQL + 同参数直接复用。缺陷模式下禁用，避免缓存掩盖缺陷。
_RESULT_CACHE: dict[tuple, QueryResult] = {}


def _cached_run(compiled) -> QueryResult:
    if get_registry().active_ids():
        return run(compiled)
    key = (compiled.sql, tuple(str(p) for p in compiled.params))
    hit = _RESULT_CACHE.get(key)
    if hit is not None:
        return hit
    result = run(compiled)
    if len(_RESULT_CACHE) > 200:
        _RESULT_CACHE.clear()
    _RESULT_CACHE[key] = result
    return result


def _result_view(full: QueryResult, rows: list[list], columns: list[str]) -> QueryResult:
    """构造出口视图：保留 QueryResult 的全部字段，避免残缺对象破坏下游契约。

    BD-001 回归：出口曾用 SimpleNamespace(rows, columns) 替代完整结果，
    导致 _summarize() 读取 empty_kind 时 AttributeError。
    """
    return replace(full, rows=rows, columns=columns)


def _merge_compare(result: QueryResult, compare_result: QueryResult,
                   plan: QueryPlan) -> QueryResult:
    """F9：把对比期结果按维度对齐，追加增长率列。"""
    ndim = len(plan.dimensions)
    if ndim == 0:
        return result
    metric_count = len(plan.metrics)
    label = "同比增长率" if plan.time_range.compare_type == "yoy" else "环比增长率"
    cmap = {tuple(str(r[i]) for i in range(ndim)): r for r in compare_result.rows}
    # 按日期分组时，本期与对比期的维度值（日期）天然不同，
    # 若行数一致则改用"位置对齐"（本期第 i 天 vs 对比期第 i 天）。
    positional = ("date" in plan.dimensions
                  and len(result.rows) == len(compare_result.rows))
    extra_cols = [f"{result.columns[ndim + j]}{label}" for j in range(metric_count)]

    new_rows = []
    for idx, r in enumerate(result.rows):
        key = tuple(str(r[i]) for i in range(ndim))
        prev = compare_result.rows[idx] if positional else cmap.get(key)
        extra = []
        for j in range(metric_count):
            cur_v, prev_v = r[ndim + j], (prev[ndim + j] if prev else None)
            if (isinstance(cur_v, (int, float)) and isinstance(prev_v, (int, float))
                    and prev_v not in (0, None)):
                extra.append(round((cur_v - prev_v) / prev_v, 4))
            else:
                extra.append(None)
        new_rows.append(list(r) + extra)
    result.columns = list(result.columns) + extra_cols
    result.rows = new_rows
    return result


def _chart_spec(plan: QueryPlan, result: QueryResult) -> dict | None:
    ndim = len(plan.dimensions)
    if ndim == 0 or not result.rows:
        return None
    metric_count = len(plan.metrics)
    series = [
        {"name": result.columns[ndim + j],
         "data": [r[ndim + j] for r in result.rows]}
        for j in range(metric_count)
    ]
    ctype = "line" if "date" in plan.dimensions else "bar"
    return {
        "type": ctype,
        "x": [str(r[0]) for r in result.rows],
        "series": series,
        "pie_available": len(result.rows) <= 8 and metric_count == 1,
    }


# 空结果话术：与 executor.empty_kind 一一对应，做到用户所见 = 系统诊断。
EMPTY_TEXT = {
    "partition_missing": "所选日期范围内数仓还没有产出数据（可能是 T+1 任务未跑完，或日期在未来）。",
    "filter_exhausted": "该时间范围内有数据，但当前筛选条件把结果全部过滤掉了。",
    "metric_null": "查到了记录，但指标值全为空，可能是数据口径或容错问题。",
    "no_data_in_window": "该时间范围内在这个条件下没有交易记录。",
}


def _summarize(plan: QueryPlan, result: QueryResult, caliber_docs: list, user) -> str:
    ndim = len(plan.dimensions)
    lines: list[str] = []
    if not result.rows:
        lines.append(EMPTY_TEXT.get(result.empty_kind, "该条件下没有查到数据。"))
    else:
        metric_names = result.columns[ndim:]
        lines.append(f"查到 {len(result.rows)} 行，指标：{'、'.join(metric_names)}。")
        preview = result.rows[:3]
        for r in preview:
            dim_part = "/".join(str(v) for v in r[:ndim]) or "合计"
            val_part = "，".join(f"{metric_names[j]}={r[ndim + j]}" for j in range(len(metric_names)))
            lines.append(f"· {dim_part}：{val_part}")
        if len(result.rows) > 3:
            lines.append(f"…… 其余 {len(result.rows) - 3} 行见下方表格。")
    lines.append(f"时间口径：{describe(plan.time_range)}")
    lines.append(f"可见范围：{scope_label(user)}")
    if caliber_docs:
        lines.append("引用口径：" + "；".join(d.ref() for d in caliber_docs))
    return "\n".join(lines)


def _suggestions(plan: QueryPlan, *, empty_kind: str = "") -> list[Suggestion]:
    """生成下一步引导。

    有数据：常规分析建议。
    空结果：按 empty_kind 把对症的选项排在第一位，四项固定齐全
    （改日期 / 放宽条件 / 看趋势 / 结束），action 是结构化补丁，
    前端不再把自然语言塞回输入框重解析。
    """
    mc = semantic()["metrics"]
    dc = semantic()["dimensions"]
    mname = "、".join((mc.get(m) or {}).get("name", m) for m in (plan.metrics or []))
    dims = [d for d in (plan.dimensions or []) if d]
    dname = "、".join((dc.get(d) or {}).get("name", d) for d in dims)
    base = f"{dname}{mname}" if dname else mname

    tr = plan.time_range
    window = {"date_start": tr.start, "date_end": tr.end} if tr else {}

    def requery(label: str, patch: dict, query: str) -> Suggestion:
        return Suggestion(label=label, kind="requery", query=query,
                          action={"op": "query", "patch": patch})

    if not empty_kind:
        return [
            requery("按天看趋势", {"dimensions": ["date"]}, f"{base}，按天看趋势"),
            requery("换成销售额对比", {"metrics": ["sales_amt"]}, f"{base}，换成销售额对比"),
            requery("查看明细", {"op": "drilldown"}, f"查看{base}明细"),
            requery("导出 CSV / Excel", {"op": "export"}, "导出 CSV / Excel"),
        ]

    # 改日期：回退到上一个有数据的等价窗口（用 plan 的窗口天数推近 N 日）
    days = 7
    if tr and tr.start and tr.end:
        from datetime import date, timedelta
        try:
            days = (date.fromisoformat(tr.end) - date.fromisoformat(tr.start)).days + 1
        except ValueError:
            pass
    change_date = requery("改日期", {"window": f"r{min(max(days, 1), 30)}"},
                          f"近{min(max(days, 1), 30)}日{base}")
    relax = requery("放宽条件",
                    {"clear_filters": True, "dimensions": []} if plan.filters or dims
                    else {"window": "r30"},
                    (f"去掉筛选，看{base}" if plan.filters or dims
                     else f"放宽到近30日{base}"))
    trend = requery("看趋势", {"window": "r30", "dimensions": ["date"]},
                    f"近30日{base}，按天看趋势")
    stop = Suggestion(label="结束", kind="stop", query="", action={"op": "end"})

    # 对症排序：首选项由诊断决定，其余保持固定顺序供用户自选
    head = {
        "partition_missing": change_date,
        "filter_exhausted": relax,
        "metric_null": trend,
        "no_data_in_window": change_date,
    }.get(empty_kind)
    rest = [s for s in (change_date, relax, trend, stop) if s is not head]
    return ([head] if head else []) + rest


def _clarify_response(session_id: str, plan: QueryPlan, user_id: str) -> ChatResponse:
    metrics.incr("clarify")
    audit.log(user_id, session_id, "clarify", question=plan.raw_query,
              question_to_user=plan.clarification_question)
    return ChatResponse(
        session_id=session_id,
        answer_type="clarify",
        text=plan.clarification_question or "请补充信息",
        confidence=plan.confidence,
        plan=plan.model_dump(),
        explanation=plan.explanation,
        suggestions=[Suggestion(label=s, query=s) for s in
                     ("近 7 日各城市有效订单量", "华东本月销售额", "物流及时妥投率环比")],
    )


def _fallback_response(session_id: str, plan: QueryPlan, user_id: str) -> ChatResponse:
    metrics.incr("fallback")
    audit.log(user_id, session_id, "fallback", question=plan.raw_query,
              confidence=plan.confidence)
    return ChatResponse(
        session_id=session_id,
        answer_type="fallback",
        text=("这次没太理解你的问题，为避免给错数据我不做猜测。"
              "可以换个说法，或从下面的示例问题开始。"),
        confidence=plan.confidence,
        plan=plan.model_dump(),
        suggestions=[Suggestion(label=s, query=s) for s in
                     ("近 7 日各城市有效订单量", "华东本月销售额环比", "上海各门店客单价")],
    )


def chat(req: ChatRequest) -> ChatResponse:
    metrics.incr("query")
    try:
        user = load_user(req.user_id)
    except PermissionDenied as e:
        return ChatResponse(session_id="", answer_type="error", text=str(e))

    store = get_store()
    session = store.get(req.session_id, req.user_id) if req.session_id else None
    if session is None:
        sid = store.create(req.user_id)
        session = store.get(sid, req.user_id)

    # --- 多轮：澄清追问时把用户回答与上一轮问句合并，重新解析 ---
    effective_query = req.query
    pending = (session.slots or {}).get("pending_query")
    if pending:
        effective_query = f"{req.query} {pending}"

    plan = build_plan(effective_query, user, session.slots)

    # --- 低置信兜底（F12）：置信度极低时优先保守处理，不再反问 ---
    min_conf = float(settings().get("intent", {}).get("min_confidence", 0.60))
    low_conf = plan.confidence < min_conf
    # [DEFECT-ID: D17] 低置信仍强行出数：跳过兜底并补齐默认指标
    if low_conf and not get_registry().on("D17"):
        return _fallback_response(session.session_id, plan, req.user_id)
    if low_conf and get_registry().on("D17"):
        if not plan.metrics:
            plan.metrics = [business_lines()["business_lines"][plan.business_line].get(
                "default_metric", "valid_order_cnt")]
        plan.missing = []
        plan.clarification_question = None

    # --- 澄清：把待确认的原问句留在会话里，下一轮合并重解析 ---
    if plan.clarification_question:
        store.touch(session, slots={**(session.slots or {}), "pending_query": plan.raw_query})
        return _clarify_response(session.session_id, plan, req.user_id)

    # 澄清已解决，清掉 pending
    if pending:
        session.slots.pop("pending_query", None)

    # --- F11 显式业务线切换（前端可指定数据集） ---
    if req.business_line and req.business_line in business_lines()["business_lines"]:
        plan.business_line = req.business_line
        for d in list(plan.dimensions):
            applies = semantic()["dimensions"].get(d, {}).get("applies_to") or []
            if plan.business_line not in applies:
                plan.dimensions.remove(d)
        if not plan.dimensions:
            plan.dimensions = ["date"]

    # --- 口径 RAG（C5） ---
    metric_names = []
    for mid in plan.metrics:
        metric_names.append(settings_metric_name(mid))
    docs = get_index().search(effective_query, plan.business_line, metric_names, top_k=3)
    plan.caliber_refs = [d.ref() for d in docs]

    # --- 编译 + 执行 ---
    try:
        compiled = compile(plan, user)
        result = _cached_run(compiled)
        # --- 周期对比（F9） ---
        tr = plan.time_range
        if tr.compare_type and tr.compare_start and tr.compare_end:
            cmp_compiled = compile(plan, user, (tr.compare_start, tr.compare_end))
            cmp_result = _cached_run(cmp_compiled)
            result = _merge_compare(result, cmp_result, plan)
    except PermissionDenied as e:
        return ChatResponse(session_id=session.session_id, answer_type="error",
                            text=f"权限校验未通过：{e}", plan=plan.model_dump())
    except Exception as e:
        return ChatResponse(session_id=session.session_id, answer_type="error",
                            text=f"取数失败：{type(e).__name__}: {e}", plan=plan.model_dump())

    # 空结果诊断：与 chat-fc 链路共用同一套分类和话术，
    # 保证同一业务场景走 /api/chat 或 /api/chat-fc 的响应语义一致。
    if not result.rows:
        from .empty_diagnosis import diagnose
        diag = diagnose(plan, result, user)
        result.empty_kind = diag.kind
        result.diagnosis_code = diag.code
        result.diagnosis_detail = diag.detail or {}

    metrics.observe_latency(result.elapsed_ms)
    metrics.incr("result")

    # --- 出口：导出凭证 / 下钻凭证 ---
    export_token = create_export_token(
        user.user_id, result.columns, result.rows, compiled.sql, plan.caliber_refs
    )
    drilldown_token = create_drilldown_token(plan, user)
    dim_columns = []
    for d in plan.dimensions:
        dcfg = semantic()["dimensions"].get(d, {})
        dim_columns.append(dcfg.get("column") or compiled.date_column)

    text = _summarize(plan, result, docs, user)
    explanation = plan.explanation + "\n" + compiled.explanation
    if tr.compare_type:
        explanation += f"\n对比期 {tr.compare_start} ~ {tr.compare_end}（{'同比' if tr.compare_type == 'yoy' else '环比'}）"

    # --- 写回记忆 / 历史 / 审计 ---
    store.touch(
        session,
        slots=slots_from_plan(plan),
        turn=Turn(query=req.query, answer_type="result", plan=plan.model_dump()),
    )
    record_query(user.user_id, req.query, plan.model_dump(), compiled.sql)
    audit.log(user.user_id, session.session_id, "query",
              question=req.query, sql=compiled.sql, row_count=len(result.rows),
              business_line=plan.business_line, confidence=plan.confidence)

    return ChatResponse(
        session_id=session.session_id,
        answer_type="result",
        text=text,
        sql=compiled.sql,
        columns=result.columns,
        rows=result.rows,
        row_count=len(result.rows),
        chart=_chart_spec(plan, result),
        confidence=plan.confidence,
        plan=plan.model_dump(),
        caliber_refs=plan.caliber_refs,
        explanation=explanation,
        export_token=export_token,
        drilldown_token=drilldown_token,
        dim_columns=dim_columns,
        suggestions=_suggestions(plan, empty_kind=result.empty_kind),
        empty_kind=result.empty_kind,
        diagnosis_code=result.diagnosis_code,
        diagnosis_detail=result.diagnosis_detail,
    )


def settings_metric_name(metric_id: str) -> str:
    from .config import semantic
    return semantic()["metrics"].get(metric_id, {}).get("name", metric_id)



def chat_fc(req: ChatRequest) -> ChatResponse:
    """function calling 版主流程：模型选工具 -> 执行 -> 回填 -> 再决策。

    企业级链路：一个 trace_id 贯穿多轮（调用方透传），turn_index 区分轮次，
    每轮的 decision / tool_call 都作为 span 落到同一条 trace 上。
    """
    import json
    from .config import today
    from .llm import get_provider
    from .permission import load_user, PermissionDenied, scope_label
    from . import dispatcher, tool_schemas
    from ..observability import trace, metrics

    # 链路身份：调用方透传则复用（多轮共享），否则新建独立 trace
    trace_id = req.trace_id or trace.new_trace()
    turn_index = req.turn_index or 1
    metrics.incr("query")
    try:
        user = load_user(req.user_id)
    except PermissionDenied as e:
        return ChatResponse(session_id=req.session_id or "", answer_type="error",
                            text=str(e), trace_id=trace_id)

    # 会话 get_or_create：与确定性通道对齐，供审计/历史/槽位写回使用。
    # FC 多轮继承仍由 dispatcher.prior_turns（_TURN_CTX）驱动，session 是治理留痕。
    store = get_store()
    session = store.get(req.session_id, req.user_id) if req.session_id else None
    if session is None:
        session = store.get(store.create(req.user_id), req.user_id)
    session_id = session.session_id
    dispatcher.start_turn(trace_id, turn_index, req.query,
                          session_id=session_id, user_id=req.user_id)

    provider = get_provider()
    if not provider.supports_tools:
        return ChatResponse(session_id=session_id, answer_type="error",
                            text="当前 provider 不支持 function calling", trace_id=trace_id)

    system = (
    "你是零售取数 Agent。必须调用工具回答，不要反问用户，不要自己编答案。"
    f"今天是 {today().isoformat()}。用户可见范围：{scope_label(user)}。"
    "用户说'近7日'指含从昨日起在内最近7天：比如今天是T, date_start=T-7，date_end=T-1，"
    "换算成 YYYY-MM-DD 再调用 query_metrics。"
    "取数默认给累计值，dimensions 留空；只有用户明确说'按天/每日/各天/每天/逐日/按日'"
    "时，dimensions 才填 ['date'] 按日期分组；用户问地域、门店、品类、产品、卖家等"
    "维度时按对应词填 dimensions，不要默认加 date。"
    "问物流时效查 logistics，问绩效查 performance，其余查 retail。"
    "用户说导出/下载就调 export_result，说看明细/展开就调 drilldown_detail，"
    "说查历史就调 query_history。"
    "一次取数只调用一次 query_metrics，它返回 result_ref；"
    "下钻、导出、对比直接用该 result_ref 调用对应工具，不要再次调用 query_metrics"
    "（同轮重复取数会被拒绝）。"
    "用户说环比/同比/和上月比/对比，先调 query_metrics 拿本期，再调 compare_period，"
    "它会给出当前值/对比值/差值/增长率。"
    "不要编造指标 id。"
    )

    # --- 多轮继承：把本 trace 前几轮已解析的事实注入 system ---
    # 这是多轮会话的核心：模型必须"看到"上一轮查了什么，否则
    # "上海呢？"这类省略句会被当成独立问题（HP-030 的病根）。
    # 只注入真实执行成功的 plan，不把猜测或失败轮塞给模型。
    prior = dispatcher.prior_turns(trace_id, turn_index)
    if prior:
        lines = ["【会话历史（已完成轮次，供继承）】"]
        for p in prior:
            seg = f"第{p['turn_index']}轮 用户问：{p['query']}"
            if p.get("business_line"):
                seg += (f" → 已解析：业务线={p['business_line']}、指标={p.get('metrics')}、"
                        f"维度={p.get('dimensions')}、时间窗={p.get('date_start')}~{p.get('date_end')}"
                        + (f"、过滤={p.get('filters')}" if p.get('filters') else ""))
            lines.append(seg)
        lines.append(
            "本轮若沿用上轮已确定的时间窗/业务线/指标/维度，直接按历史值调用工具；"
            "只有本轮明确改变或新增的要素才覆盖。省略句（如'上海呢'）指在上轮结果上追加过滤或聚焦，"
            "不要丢掉上轮的指标与时间窗。"
        )
        system += "\n" + "\n".join(lines)

    # 结构化引导补丁：前端"改日期/放宽条件/看趋势"带回的参数直接注入 system，
    # 不依赖模型重新解析自然语言——这是"动作可执行"的关键落点。
    patches = []
    if req.date_start and req.date_end:
        patches.append(f"用户已选择改日期：date_start={req.date_start}，date_end={req.date_end}，必须照此调用。")
    if req.dimensions is not None:
        patches.append(f"用户已选择维度：dimensions={req.dimensions}，必须照此调用。")
    if req.clear_filters:
        patches.append("用户已选择放宽条件：本次不要传 filters。")
    if patches:
        system += "\n【用户选择的引导动作，参数已确定】\n" + "\n".join(patches)

    messages = [{"role": "system", "content": system},
                {"role": "user", "content": req.query}]

    for rnd in range(1, dispatcher.MAX_ROUNDS + 1):
        resp = provider.complete_with_tools(messages, tool_schemas.tools_schema())
        if resp is None:
            break
        calls = resp.get("tool_calls") or []
        trace.decision(trace_id, turn_index, rnd, calls, resp.get("finish_reason"),
                       session_id=session_id, user_id=req.user_id)
        if not calls:
            dispatcher.mark_done(trace_id, turn_index, rnd,
                                 session_id=session_id, user_id=req.user_id)
            break
        messages.append({"role": "assistant", "content": resp.get("content") or "",
                         "tool_calls": [
                             {"id": c.get("id"), "type": "function",
                              "function": {"name": c.get("name"),
                                           "arguments": json.dumps(c.get("arguments") or {},
                                                                   ensure_ascii=False)}}
                             for c in calls]})
        for c in calls:
            out = dispatcher.execute(trace_id, turn_index, rnd, c, user,
                                     session_id=session_id, user_id=req.user_id)
            messages.append({"role": "tool", "tool_call_id": c.get("id"),
                             "content": json.dumps(out, ensure_ascii=False)})
        if rnd == dispatcher.MAX_ROUNDS:
            metrics.incr("tool_round_limit")

    # 出口：只读 final_ref 指向的交付快照，模型后续多余查询无论写多少次
    # 都进 results 版本库，不会覆盖主结果（HP-037 / HP-019 的统一解法）。
    ctx = dispatcher.get_ctx(trace_id, turn_index)
    snap = dispatcher.final_snapshot(ctx)
    if snap is None:
        audit.log(req.user_id, session_id, "fallback", question=req.query,
                  confidence=0.0)
        return ChatResponse(
            session_id=session_id, answer_type="fallback",
            text="这次没能确定要查的业务线和指标，请补充（如'零售线近7日各城市有效订单量'）。",
            trace_id=trace_id,
        )
    full, plan = snap.result, snap.plan
    compare = ctx.get("compare_result")

    # 出口 guard：结构一致性校验，不通过则返回 fallback 并留 guard span
    from . import output_guard
    guard_fails = output_guard.validate(snap, plan)
    trace.guard(trace_id, turn_index, dispatcher.MAX_ROUNDS,
                fails=guard_fails, session_id=session_id, user_id=req.user_id)
    if guard_fails:
        audit.log(req.user_id, session_id, "fallback", question=req.query,
                  guard_fails=guard_fails)
        return ChatResponse(session_id=session_id, answer_type="fallback",
                            text="取数结果结构校验未通过，请换一种问法重试。",
                            trace_id=trace_id, result_ref=snap.ref)

    # 有对比时，用 compare 快照里的本期值重建结果表：
    # compare_period 消费 final_ref 锁定的本期结果，这里以同一快照为准。
    result_rows, result_columns = full.rows, full.columns
    if compare and compare.get("rows"):
        rebuilt = []
        for cr in compare["rows"]:
            row = list(cr["dim"])
            for m in cr["metrics"]:
                row.append(m["current"])
            rebuilt.append(row)
        if rebuilt:
            result_rows = rebuilt
            result_columns = compare["columns"]

    view = _result_view(full, result_rows, result_columns)

    # 治理留痕：审计 + 查询历史 + 会话槽位写回（与确定性通道 /api/chat 对齐）
    audit.log(req.user_id, session_id, "query",
              question=req.query, sql=snap.sql, row_count=len(result_rows),
              business_line=plan.business_line, confidence=plan.confidence)
    record_query(req.user_id, req.query, plan.model_dump(), snap.sql)
    store.touch(session, slots=slots_from_plan(plan),
                turn=Turn(query=req.query, answer_type="result", plan=plan.model_dump()))

    export_token = create_export_token(
        user.user_id, result_columns, result_rows, snap.sql, plan.caliber_refs
    )
    drilldown_token = create_drilldown_token(plan, user)
    dim_columns = []
    for d in plan.dimensions:
        dcfg = semantic()["dimensions"].get(d, {})
        dim_columns.append(dcfg.get("column") or "date")

    return ChatResponse(
        session_id=session_id, answer_type="result",
        text=_summarize(plan, view, [], user),
        sql=snap.sql, columns=result_columns,
        rows=result_rows, row_count=len(result_rows),
        chart=_chart_spec(plan, view),
        compare=compare,
        confidence=plan.confidence,
        plan=plan.model_dump(),
        caliber_refs=plan.caliber_refs,
        explanation=plan.explanation,
        export_token=export_token,
        drilldown_token=drilldown_token,
        dim_columns=dim_columns,
        suggestions=_suggestions(plan, empty_kind=full.empty_kind),
        trace_id=trace_id, result_ref=snap.ref,
        empty_kind=full.empty_kind,
        diagnosis_code=full.diagnosis_code,
        diagnosis_detail=full.diagnosis_detail,
    )

