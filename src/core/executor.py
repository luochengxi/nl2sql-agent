"""只读执行器。

除了 validator 的应用层校验，这里再用 sqlite 的 mode=ro 从连接层
保证"物理上写不了"——即使上层校验全被绕过，也改不动库。
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field

from .config import db_path, settings
from .nl2sql import CompiledQuery
from .validator import validate


EMPTY_NONE = ""                    # 有数据，空分类不适用
EMPTY_PARTITION_MISSING = "partition_missing"   # 日期窗落在数仓数据范围外（T+1 未跑完/未来日期）
EMPTY_FILTER_EXHAUSTED = "filter_exhausted"     # 分区存在，业务条件叠加把行过滤光
EMPTY_METRIC_NULL = "metric_null"               # 有行但指标列全 NULL（数据容错/口径问题）
EMPTY_NO_DATA = "no_data_in_window"             # 分区存在、过滤合理，真实空集（节假日）
EMPTY_KINDS = (EMPTY_NONE, EMPTY_PARTITION_MISSING, EMPTY_FILTER_EXHAUSTED,
               EMPTY_METRIC_NULL, EMPTY_NO_DATA)


@dataclass
class QueryResult:
    columns: list[str] = field(default_factory=list)
    rows: list[list] = field(default_factory=list)
    elapsed_ms: float = 0.0
    truncated: bool = False
    empty_kind: str = EMPTY_NONE     # 空结果诊断分类；非空时固定 EMPTY_NONE
    diagnosis_code: str = ""         # 稳定诊断码，如 EMPTY_PARTITION_NOT_READY；非空为空串
    diagnosis_detail: dict = field(default_factory=dict)  # 探测证据（数据边界/探测行数等）


class QueryExecutionError(Exception):
    pass


def _connect() -> sqlite3.Connection:
    """只读连接：锁等待超时 + 语句级执行超时（progress handler 中断失控查询）。

    锁等待 timeout=5 秒；语句超时用 progress handler 实现——每 5000 条 VM 指令
    检查一次 wall-clock，超时返回非零即中断，sqlite3 抛 OperationalError 被上层捕获。
    """
    uri = f"file:{db_path()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)  # 锁等待 5 秒
    conn.row_factory = None
    timeout_ms = int(settings().get("query", {}).get("statement_timeout_ms", 5000))
    if timeout_ms > 0:
        deadline = time.monotonic() + timeout_ms / 1000.0

        def _deadline_handler() -> int:
            return 1 if time.monotonic() > deadline else 0

        conn.set_progress_handler(_deadline_handler, 5000)
    return conn


def run(compiled: CompiledQuery) -> QueryResult:
    validate(compiled.sql, compiled.params)
    cap = int(settings().get("query", {}).get("max_rows", 50000))
    # 行数上限 SQL 下推：LIMIT 放在 ORDER BY 之后，聚合查询同样合法兜底，
    # 不再"fetchall 全量再截断"——失控查询在数据库侧就被限制住。
    sql = compiled.sql.rstrip()
    params = list(compiled.params)
    if cap > 0:
        sql = f"{sql}\nLIMIT ?"
        params.append(cap)
    t0 = time.perf_counter()
    try:
        conn = _connect()
        try:
            cur = conn.execute(sql, params)
            rows = [list(r) for r in cur.fetchall()]
        finally:
            conn.close()
    except sqlite3.Error as e:
        raise QueryExecutionError(f"查询执行失败: {e}") from e
    elapsed = (time.perf_counter() - t0) * 1000

    # 行数触顶才标记 truncated：SQL 已 LIMIT，这里 >= cap 即"可能还有更多"
    truncated = len(rows) >= cap and cap > 0
    return QueryResult(
        columns=compiled.columns,
        rows=rows,
        elapsed_ms=round(elapsed, 1),
        truncated=truncated,
    )


def run_raw(sql: str, params: list | None = None) -> QueryResult:
    """给下钻/导出等受控场景使用，同样走 validator。"""
    validate(sql, params or [])
    t0 = time.perf_counter()
    try:
        conn = _connect()
        try:
            cur = conn.execute(sql, params or [])
            cols = [d[0] for d in cur.description] if cur.description else []
            rows = [list(r) for r in cur.fetchall()]
        finally:
            conn.close()
    except sqlite3.Error as e:
        raise QueryExecutionError(f"查询执行失败: {e}") from e
    return QueryResult(columns=cols, rows=rows,
                       elapsed_ms=round((time.perf_counter() - t0) * 1000, 1))
