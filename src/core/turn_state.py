"""Turn 级状态机：把「本轮主结果是什么」的决定权从模型调用顺序收回到编排器。

状态存放在 turn ctx（dispatcher._TURN_CTX[trace_id][turn_index]）里：
- 一个 turn 一个状态实例，新一轮从 INIT 重来——这是多轮会话不受影响的根本原因；
- trace_id 跨轮共享只用于链路聚合，状态不跨轮共享；
- QUERYED → QUERY 被拒绝，掐断 HP-037 那种「为下钻重新查一遍覆盖主结果」的调用。

拒绝不抛异常，而是返回带下一步指引的结构化 error——保持 dispatcher 的约定：
错误要变成可断言的 span，而不是被异常吞掉或让 runner 崩掉。
"""
from __future__ import annotations

INIT = "INIT"
QUERYED = "QUERYED"
ENRICHED = "ENRICHED"
DONE = "DONE"
FAILED = "FAILED"

# 工具名 -> 事件。未知工具默认 CONSULT，参数校验会先把它判成 unknown_tool。
EVENT_BY_TOOL = {
    "query_metrics": "QUERY",
    "compare_period": "ENRICH",
    "export_result": "ENRICH",
    "drilldown_detail": "ENRICH",
    "search_caliber": "CONSULT",
    "get_data_dictionary": "CONSULT",
    "query_history": "CONSULT",
}

_PRIMARY_LOCKED = "主结果已锁定 {ref}，不能再查一次；下钻/导出/对比请直接用该 result_ref 调用消费工具。"

# (当前状态, 事件) -> (是否允许, 目标状态, 拒绝原因)
# QUERY 后置会根据是否为空修正状态（空结果不锁 final_ref，仍回 INIT）。
_TRANSITIONS: dict[tuple[str, str], tuple[bool, str, str]] = {
    (INIT, "QUERY"): (True, QUERYED, ""),
    (INIT, "ENRICH"): (False, INIT, "还没有主结果，请先调用 query_metrics 拿到 result_ref。"),
    (QUERYED, "QUERY"): (False, QUERYED, _PRIMARY_LOCKED),
    (QUERYED, "ENRICH"): (True, ENRICHED, ""),
    (ENRICHED, "QUERY"): (False, ENRICHED, _PRIMARY_LOCKED),
    (ENRICHED, "ENRICH"): (True, ENRICHED, ""),   # 多个/重复 enrichment 幂等
    # 出错后允许重新取数恢复；FAILED 不是不可恢复的死状态。
    (FAILED, "QUERY"): (True, QUERYED, ""),
    (FAILED, "ENRICH"): (False, FAILED, "上次取数失败，请先重新调用 query_metrics。"),
}


def event_of(tool_name: str | None) -> str:
    return EVENT_BY_TOOL.get(tool_name or "", "CONSULT")


def guard(state: str, event: str) -> tuple[bool, str, str]:
    """判定转移是否合法。返回 (allowed, to_state, reason)。

    CONSULT 是只读咨询，任何状态都允许且不改变状态。
    STOP 是模型本轮不再调工具，转移到 DONE。
    """
    if event == "CONSULT":
        return True, state, ""
    if event == "STOP":
        return True, DONE, ""
    rule = _TRANSITIONS.get((state, event))
    if rule is not None:
        return rule
    return False, state, f"当前状态 {state} 不允许事件 {event}"


def reject_error(event: str, state: str, reason: str, final_ref: str | None) -> str:
    """给模型的拒绝消息：说清被拒原因和下一步该调什么，便于自我纠正。"""
    ref = final_ref or "（无）"
    if "{ref}" in reason:
        reason = reason.format(ref=ref)
    return (f"invalid_transition: {state} 状态下不接受 {event}。{reason}"
            " 不要重复调用 query_metrics；继续决策请调用消费工具或直接给出回答。")
