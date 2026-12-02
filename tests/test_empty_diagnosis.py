"""空结果诊断单测：覆盖 mock 数仓无法真实构造的三类空。

BD-001 用真实数据测 partition_missing（未来日期超出数仓边界）；
filter_exhausted / metric_null / no_data_in_window 在这个 mock 数仓里
没有对应数据（日期无缺口、每城每天有单、指标无 NULL），所以用纯函数级
单测覆盖诊断逻辑本身——不造假 golden 数据去"凑"通过。
"""
import pytest

from src.core import empty_diagnosis as ed
from src.core.executor import (
    EMPTY_NONE, EMPTY_PARTITION_MISSING, EMPTY_FILTER_EXHAUSTED,
    EMPTY_METRIC_NULL, EMPTY_NO_DATA, QueryResult,
)
from src.core.models import QueryPlan, TimeRange
from src.core.permission import load_user


def plan(start="2026-11-01", end="2026-11-02", filters=None, dims=None):
    return QueryPlan(
        business_line="retail", metrics=["valid_order_cnt"],
        dimensions=dims or ["region"],
        time_range=TimeRange(start=start, end=end), filters=filters or [],
    )


def test_no_empty_for_rows():
    """有数据不分类，指标非 NULL 时返回 EMPTY_NONE。"""
    r = QueryResult(columns=["区域", "有效订单量"], rows=[["华东", 310]])
    d = ed.diagnose(plan(), r, load_user("U001"))
    assert d.kind == EMPTY_NONE and d.code == ""


def test_metric_null():
    """有行但指标列全 NULL → DQ_METRIC_NULL（不是空集，是数据质量）。"""
    r = QueryResult(columns=["区域", "有效订单量"], rows=[["华东", None], ["华北", None]])
    d = ed.diagnose(plan(), r, load_user("U001"))
    assert d.kind == EMPTY_METRIC_NULL and d.code == ed.CODE_METRIC_NULL
    assert d.detail["null_metric_columns"] == ["有效订单量"]


def test_partition_missing_future_window():
    """日期窗整体落在数仓数据边界之外 → 分区未产出（BD-001 场景）。"""
    r = QueryResult(columns=["区域", "有效订单量"], rows=[])
    d = ed.diagnose(plan("2026-12-01", "2026-12-07"), r, load_user("U001"))
    assert d.kind == EMPTY_PARTITION_MISSING and d.code == ed.CODE_PARTITION
    assert d.detail["data_min"] == "2026-07-06"
    assert d.detail["data_max"] == "2026-11-02"
    assert d.detail["reason"] == "时间窗在数据边界之外"


def test_partition_missing_before_min():
    """早于数仓最早一天同样判分区未产出。"""
    r = QueryResult(columns=["区域", "有效订单量"], rows=[])
    d = ed.diagnose(plan("2026-01-01", "2026-01-07"), r, load_user("U001"))
    assert d.kind == EMPTY_PARTITION_MISSING


def test_no_data_in_window():
    """日期窗在范围内、无过滤、无数据 → 真实空集（探查场景中 data_min/max 存在）。
    探针会去查同窗全量；mock 数仓同窗有数据，故这里直接用 monkeypatch 模拟空窗结果。
    """
    from src.core import empty_diagnosis
    r = QueryResult(columns=["区域", "有效订单量"], rows=[])
    monkeypatch_bounds = lambda view, col: ("2026-07-06", "2026-11-02")  # noqa: E731
    monkeypatch_probe = lambda p, u: 0  # noqa: E731
    orig_bounds, orig_probe = empty_diagnosis._data_bounds, empty_diagnosis._probe_without_filters
    empty_diagnosis._data_bounds = monkeypatch_bounds
    empty_diagnosis._probe_without_filters = monkeypatch_probe
    try:
        d = empty_diagnosis.diagnose(plan(), r, load_user("U001"))
        assert d.kind == EMPTY_NO_DATA and d.code == ed.CODE_NO_DATA
    finally:
        empty_diagnosis._data_bounds, empty_diagnosis._probe_without_filters = orig_bounds, orig_probe


def test_filter_exhausted():
    """日期窗内有数据，加上业务过滤后为空 → 过滤耗尽。"""
    from src.core import empty_diagnosis
    from src.core.models import Filter
    r = QueryResult(columns=["区域", "有效订单量"], rows=[])
    orig_bounds, orig_probe = empty_diagnosis._data_bounds, empty_diagnosis._probe_without_filters
    empty_diagnosis._data_bounds = lambda view, col: ("2026-07-06", "2026-11-02")
    empty_diagnosis._probe_without_filters = lambda p, u: 12
    try:
        d = empty_diagnosis.diagnose(
            plan(filters=[Filter(column="city_name", value="火星")]), r, load_user("U001"))
        assert d.kind == EMPTY_FILTER_EXHAUSTED and d.code == ed.CODE_FILTER
        assert d.detail["probe_rows_without_filters"] == 12
    finally:
        empty_diagnosis._data_bounds, empty_diagnosis._probe_without_filters = orig_bounds, orig_probe


def test_probe_failure_degrades_to_no_data():
    """探测查询失败不能拖垮主路径——降级为 no_data 并返回证据。"""
    from src.core import empty_diagnosis
    r = QueryResult(columns=["区域", "有效订单量"], rows=[])
    orig_bounds, orig_probe = empty_diagnosis._data_bounds, empty_diagnosis._probe_without_filters
    empty_diagnosis._data_bounds = lambda view, col: (_ for _ in ()).throw(RuntimeError("db down"))
    empty_diagnosis._probe_without_filters = lambda p, u: -1
    try:
        d = empty_diagnosis.diagnose(plan(), r, load_user("U001"))
        assert d.kind == EMPTY_NO_DATA
        assert "bounds_error" in d.detail
    finally:
        empty_diagnosis._data_bounds, empty_diagnosis._probe_without_filters = orig_bounds, orig_probe


@pytest.mark.parametrize("kind,first", [
    ("partition_missing", "改日期"),
    ("filter_exhausted", "放宽条件"),
    ("metric_null", "看趋势"),
    ("no_data_in_window", "改日期"),
])
def test_suggestions_head_by_kind(kind, first):
    """四类空的引导首选项必须对症，且四项齐全、结束为 stop。"""
    from src.core.orchestrator import _suggestions
    s = _suggestions(plan(), empty_kind=kind)
    assert {x.label for x in s} == {"改日期", "放宽条件", "看趋势", "结束"}
    assert s[0].label == first          # 对症项排第一，其余保持顺序
    assert s[-1].label == "结束"
    stop = next(x for x in s if x.label == "结束")
    assert stop.kind == "stop" and stop.action == {"op": "end"}
    assert all(x.action.get("op") == "query" for x in s if x.kind == "requery")


def test_result_view_keeps_empty_diagnosis_fields():
    """BD-001 回归：出口视图必须保留 QueryResult 契约，不能退化为残缺对象。"""
    from src.core.orchestrator import _result_view, _summarize

    full = QueryResult(
        columns=["区域", "有效订单量"],
        rows=[],
        empty_kind=EMPTY_PARTITION_MISSING,
        diagnosis_code=ed.CODE_PARTITION,
        diagnosis_detail={"data_min": "2026-07-06", "data_max": "2026-11-02"},
    )
    view = _result_view(full, [], full.columns)

    assert isinstance(view, QueryResult)
    assert view.empty_kind == EMPTY_PARTITION_MISSING
    assert view.diagnosis_code == ed.CODE_PARTITION
    assert "数仓还没有产出数据" in _summarize(
        plan("2026-12-01", "2026-12-07"), view, [], load_user("U001")
    )
