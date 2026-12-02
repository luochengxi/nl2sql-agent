"""出口校验：把结果结构一致性检查从测试左移到运行时。

边界：只做「意图投影 vs 结果结构」的结构校验，不做语义正确性判断
（「各区域是否真有 4 行」由 golden 断言负责）。两者职责分离，
避免 guard 变成不可靠的 NLP 判定，也避免误杀合法结果。
"""
from __future__ import annotations

from .config import semantic
from .models import QueryPlan, ResultSnapshot


def validate(snap: ResultSnapshot, plan: QueryPlan) -> list[str]:
    """返回失败原因列表，空列表=通过。"""
    if snap is None or plan is None:
        return ["没有可校验的结果快照"]
    fails: list[str] = []
    rows = snap.result.rows
    # 空结果也是合法交付：guard 只查结构，行数由 golden 的 row_count 断言负责。
    # 空集必须有列定义和 SQL（证明查询真的执行过，而不是响应拼错）。
    if not rows:
        if not (snap.result.columns or []):
            fails.append("空结果缺少列定义，无法证明查询已执行")
        if not (snap.sql or "").strip():
            fails.append("空结果缺少 SQL，无法证明查询已执行")
        # 仍然做下面的维度列/SQL 同源校验，然后返回
        rows = []

    # 列数与 plan 声明一致：维度列 + 指标列（单指标为主，多指标按个数累加）
    # 空维度串（[""]）表示"无维度累计"，与 [] 等价，不计入列数。
    dims = [d for d in (plan.dimensions or []) if d]
    ndim, nmetric = len(dims), len(plan.metrics)
    width_ok = all(isinstance(r, (list, tuple)) and len(r) == ndim + nmetric for r in rows)
    if not width_ok:
        fails.append(f"结果列数不符：期望 {ndim + nmetric}（{ndim}维+{nmetric}指标），"
                     f"实得首行 {rows[0] if rows else None}")

    # 维度列存在性：语义层声明的维度列应出现在 SQL 或结果列里
    cfg = semantic()["dimensions"]
    sql = snap.sql or ""
    for d in dims:
        col = (cfg.get(d) or {}).get("column")
        if col and col not in sql and col not in (snap.result.columns or []):
            fails.append(f"维度 {d} 的列 {col} 在 SQL/结果中缺失")

    # SQL 与结果快照同源：meta 里的 sql 与快照 sql 必须一致
    meta_sql = (snap.meta or {}).get("sql")
    if meta_sql and meta_sql != snap.sql:
        fails.append("SQL 与结果快照不一致")

    return fails
