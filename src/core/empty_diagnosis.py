"""空结果诊断：区分「合法空集」的四种成因，给出稳定诊断码与证据。

为什么单独成模块：
  空结果不是失败，但四种成因的下一步引导完全不同——
  分区未产出要改日期、过滤过窄要放宽条件、指标全 NULL 是数据质量、
  真实空集只需告知。把分类逻辑放这里，执行器/编排层/评测共用同一套语义。

边界：
  - 只在 result.rows 为空时做分类；有数据直接返回 EMPTY_NONE。
  - 探测查询全部走 executor.run（只读 + validator），不会写库。
  - 探测失败（如表结构异常）不抛给上层，降级为 no_data_in_window 并记证据，
    保证"空结果仍能出 result"这条主路径不被诊断逻辑拖垮。
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import business_lines
from .executor import (
    EMPTY_NONE, EMPTY_PARTITION_MISSING, EMPTY_FILTER_EXHAUSTED,
    EMPTY_METRIC_NULL, EMPTY_NO_DATA, QueryResult,
)
from .models import QueryPlan

# 稳定诊断码：前端/告警/评测按 code 分支，不按中文文案匹配
CODE_PARTITION = "EMPTY_PARTITION_NOT_READY"
CODE_FILTER = "EMPTY_FILTER_EXHAUSTED"
CODE_METRIC_NULL = "DQ_METRIC_NULL"
CODE_NO_DATA = "EMPTY_NO_TRANSACTION"
CODE_UNKNOWN = "EMPTY_DIAGNOSIS_UNAVAILABLE"


@dataclass
class Diagnosis:
    kind: str = EMPTY_NONE
    code: str = ""
    detail: dict | None = None

    def as_dict(self) -> dict:
        return {"empty_kind": self.kind, "diagnosis_code": self.code,
                "diagnosis_detail": self.detail or {}}


def _data_bounds(view: str, date_col: str) -> tuple[str | None, str | None]:
    """取数仓该视图的数据边界（最早/最晚日期）。"""
    from .executor import run_raw
    r = run_raw(f'SELECT MIN("{date_col}"), MAX("{date_col}") FROM {view}')
    if not r.rows:
        return None, None
    lo, hi = r.rows[0]
    return (str(lo) if lo is not None else None,
            str(hi) if hi is not None else None)


def _probe_without_filters(plan: QueryPlan, user) -> int:
    """去掉业务过滤条件、保留时间窗和权限，重查一次看是否有数。"""
    from .executor import run
    from .nl2sql import compile
    probe = plan.model_copy(deep=True)
    probe.filters = []
    try:
        return len(run(compile(probe, user)).rows)
    except Exception:
        return -1          # -1 = 探测失败，与"0 行"区分


def diagnose(plan: QueryPlan, result: QueryResult, user) -> Diagnosis:
    """对一次取数结果做空分类。有数据直接返回 EMPTY_NONE。"""
    if result.rows:
        # 有行但指标列全 NULL：口径/容错问题，不是空集
        ndim = len([d for d in plan.dimensions if d])
        metric_idx = list(range(ndim, len(result.columns)))
        if metric_idx and all(
            row[i] is None for row in result.rows for i in metric_idx
            if i < len(row)
        ):
            return Diagnosis(EMPTY_METRIC_NULL, CODE_METRIC_NULL,
                             {"row_count": len(result.rows),
                              "null_metric_columns": [result.columns[i] for i in metric_idx]})
        return Diagnosis()

    detail: dict = {"row_count": 0}
    bl = business_lines()["business_lines"].get(plan.business_line or "")
    if bl is None or plan.time_range is None:
        return Diagnosis(EMPTY_NO_DATA, CODE_UNKNOWN, detail)

    view, date_col = bl["view"], bl["date_column"]
    try:
        lo, hi = _data_bounds(view, date_col)
    except Exception as e:
        detail["bounds_error"] = f"{type(e).__name__}: {e}"
        lo = hi = None
    detail["data_min"] = lo
    detail["data_max"] = hi
    start, end = plan.time_range.start, plan.time_range.end

    # ① 日期窗完全落在数仓数据范围外 → 分区未产出（未来日期 / T+1 未跑完）
    if (lo and end and end < lo) or (hi and start and start > hi):
        detail["reason"] = "时间窗在数据边界之外"
        return Diagnosis(EMPTY_PARTITION_MISSING, CODE_PARTITION, detail)

    # ② 业务过滤把行全过滤掉：放宽 filters 后能查到数
    if plan.filters:
        n = _probe_without_filters(plan, user)
        detail["probe_rows_without_filters"] = n
        if n > 0:
            detail["reason"] = "去掉业务过滤后有数据"
            return Diagnosis(EMPTY_FILTER_EXHAUSTED, CODE_FILTER, detail)

    # ③ 无过滤（或放宽后仍为空）、日期窗在范围内 → 真实空集
    detail["reason"] = "时间窗内该条件无交易"
    return Diagnosis(EMPTY_NO_DATA, CODE_NO_DATA, detail)
