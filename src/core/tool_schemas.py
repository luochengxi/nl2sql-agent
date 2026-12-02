"""给 LLM 的工具定义（OpenAI function calling 格式）+ Pydantic 入参校验。

工具 Schema 与校验共用一个 Pydantic 模型作为单一事实源：
- 结构 / required / pattern / extra 由模型声明式定义（不再手写五种检查）；
- 动态 enum（业务线 / 指标 / 维度 / 过滤列）由 field_validator 运行时校验；
- tools_schema() 从模型生成 JSON Schema、展开 $defs、注入动态 enum 后交给 LLM；
- validate_call() 用 model_validate 校验，把 ValidationError 归一成错误原因字符串。
"""
from __future__ import annotations

from typing import Callable

from pydantic import (BaseModel, ConfigDict, Field, ValidationError,
                      field_validator)

from .config import business_lines, semantic


# ---------------- 动态枚举（来自配置，运行时求值） ----------------

def _bl_values() -> list[str]:
    return list(business_lines()["business_lines"])


def _metric_values() -> list[str]:
    return list(semantic()["metrics"])


def _dim_values() -> list[str]:
    return list(semantic()["dimensions"])


def _filter_cols() -> list[str]:
    return [str(d["column"]) for d in semantic()["dimensions"].values() if d.get("column")]


# ---------------- 工具入参模型（校验的单一事实源） ----------------

class _Filter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    column: str
    value: str

    @field_validator("column")
    @classmethod
    def _col(cls, v: str) -> str:
        if v not in _filter_cols():
            raise ValueError(f"不支持的过滤列: {v}")
        return v


class QueryMetricsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    business_line: str
    metrics: list[str]
    dimensions: list[str] = []
    date_start: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    date_end: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    filters: list[_Filter] = Field(
        default_factory=list,
        description="范围收窄条件。用户说华东/上海等限定某区域或城市时填这里，不要塞进 dimensions。",
    )

    @field_validator("business_line")
    @classmethod
    def _bl(cls, v: str) -> str:
        if v not in _bl_values():
            raise ValueError(f"未知业务线: {v}")
        return v

    @field_validator("metrics")
    @classmethod
    def _m(cls, v: list[str]) -> list[str]:
        bad = [m for m in v if m not in _metric_values()]
        if bad:
            raise ValueError(f"未知指标: {bad}")
        return v

    @field_validator("dimensions")
    @classmethod
    def _d(cls, v: list[str]) -> list[str]:
        bad = [d for d in v if d not in _dim_values()]
        if bad:
            raise ValueError(f"未知维度: {bad}")
        return v


class SearchCaliberArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str
    business_line: str | None = None

    @field_validator("business_line")
    @classmethod
    def _bl(cls, v: str | None) -> str | None:
        if v is not None and v not in _bl_values() + ["all"]:
            raise ValueError(f"未知业务线: {v}")
        return v


class ComparePeriodArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    business_line: str
    compare_type: str
    result_ref: str | None = Field(
        default=None,
        description="本期结果的 ref（query_metrics 返回）。可选：不传则用本轮已锁定的主结果。传错会报错。",
    )

    @field_validator("business_line")
    @classmethod
    def _bl(cls, v: str) -> str:
        if v not in _bl_values():
            raise ValueError(f"未知业务线: {v}")
        return v

    @field_validator("compare_type")
    @classmethod
    def _ct(cls, v: str) -> str:
        if v not in ("mom", "yoy", "dod"):
            raise ValueError(f"未知对比类型: {v}")
        return v


class GetDataDictionaryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    business_line: str | None = None

    @field_validator("business_line")
    @classmethod
    def _bl(cls, v: str | None) -> str | None:
        if v is not None and v not in _bl_values() + ["all"]:
            raise ValueError(f"未知业务线: {v}")
        return v


class ExportResultArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fmt: str
    result_ref: str | None = Field(
        default=None,
        description="要导出的结果 ref（query_metrics 返回）。可选：不传则用本轮已锁定的主结果。",
    )

    @field_validator("fmt")
    @classmethod
    def _fmt(cls, v: str) -> str:
        if v not in ("csv", "xlsx"):
            raise ValueError(f"未知导出格式: {v}")
        return v


class DrilldownDetailArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = None
    result_ref: str | None = Field(
        default=None,
        description="要下钻的结果 ref（query_metrics 返回）。可选：不传则用本轮已锁定的主结果。",
    )


class QueryHistoryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limit: int | None = None


# ---------------- 工具注册（name -> 模型 + 描述 + enum 注入） ----------------

_TOOL_SPECS: list[tuple[str, type[BaseModel], str]] = [
    ("query_metrics", QueryMetricsArgs,
     "按业务线和指标取聚合数据，是所有取数请求的主入口。业务线路由：零售销售用 retail，物流时效用 logistics，绩效用 performance，查错业务线会取到错误的表。日期换算：用户说'近N日'指含昨日在内最近N天，以系统提示给出的今天为 T，date_start=T-N、date_end=T-1，必须换算成 YYYY-MM-DD 再调用。指标 id 只能用 parameters 里枚举的值，不要编造。dimensions 默认留空取累计；仅当用户明确说按天/每日/各天时填 ['date']，地域/门店/品类/产品/卖家维度按用户原话填对应值，不要默认加 date。同一轮只调用本工具一次，它会返回 result_ref；下钻/导出/对比必须使用该 ref，不要重复取数（同轮重复调用会被状态机拒绝）。"),
    ("search_caliber", SearchCaliberArgs,
     "检索指标口径文档。遇到指标口径不确定、用户问口径定义时调用。"),
    ("compare_period", ComparePeriodArgs,
     "同比/环比对比：自动查对比期数据，给出每个维度每个指标的当前值、对比值、差值和增长率。只有用户明确说环比、同比、和上月比、对比时才调用。必须先调用 query_metrics 拿到本期结果，否则无法对比。compare_type: mom=环比(紧邻上一等长周期)，yoy=同比(去年同期)，dod=日环比(前一日)。"),
    ("get_data_dictionary", GetDataDictionaryArgs,
     "查数据字典：有哪些指标、维度、业务线。用户问'能查什么'时调用。"),
    ("export_result", ExportResultArgs,
     "导出当前取数结果为 CSV 或 Excel。用户说'导出''下载''存成Excel/CSV'时调用。必须在 query_metrics 之后调用，否则没有可导出的结果。"),
    ("drilldown_detail", DrilldownDetailArgs,
     "展开当前取数结果的明细行。用户说'看明细''展开''下钻'时调用。必须在 query_metrics 之后调用。"),
    ("query_history", QueryHistoryArgs,
     "查询用户之前的取数历史。用户说'我之前查过什么''历史记录'时调用。"),
]

# 动态 enum 注入路径 -> 取值函数
_ENUM_SOURCES: dict[str, dict[str, Callable[[], list[str]]]] = {
    "query_metrics": {
        "business_line": _bl_values,
        "metrics.items": _metric_values,
        "dimensions.items": _dim_values,
        "filters.items.column": _filter_cols,
    },
    "search_caliber": {"business_line": lambda: _bl_values() + ["all"]},
    "compare_period": {
        "business_line": _bl_values,
        "compare_type": lambda: ["mom", "yoy", "dod"],
    },
    "get_data_dictionary": {"business_line": lambda: _bl_values() + ["all"]},
    "export_result": {"fmt": lambda: ["csv", "xlsx"]},
    "drilldown_detail": {},
    "query_history": {},
}


def _deref(node, defs):
    """把 Pydantic 生成的 $defs/$ref 展开成内联 schema，便于注入 enum。"""
    if isinstance(node, dict):
        if "$ref" in node:
            return _deref(defs[node["$ref"].split("/")[-1]], defs)
        return {k: _deref(v, defs) for k, v in node.items()}
    if isinstance(node, list):
        return [_deref(v, defs) for v in node]
    return node


def _inject_enum(schema: dict, dotted: str, values: list[str]) -> None:
    """按 'a.b.items.c' 路径把 enum 注入 JSON Schema。"""
    node = schema
    for p in dotted.split("."):
        if p == "items":
            node = node.setdefault("items", {})
        else:
            node = node.setdefault("properties", {}).setdefault(p, {})
    node["enum"] = list(values)


def _build_tool(name: str, model: type[BaseModel], desc: str) -> dict:
    params = model.model_json_schema()
    params = _deref(params, params.pop("$defs", {}))
    for path, src in _ENUM_SOURCES.get(name, {}).items():
        _inject_enum(params, path, src())
    return {"type": "function",
            "function": {"name": name, "description": desc, "parameters": params}}


_CACHE: list[dict] | None = None


def tools_schema() -> list[dict]:
    global _CACHE
    if _CACHE is None:
        _CACHE = [_build_tool(name, model, desc) for name, model, desc in _TOOL_SPECS]
    return _CACHE


_MODELS: dict[str, type[BaseModel]] = {n: m for n, m, _ in _TOOL_SPECS}


def validate_call(name: str, args: dict) -> str | None:
    """返回 None 表示通过，否则返回错误原因（记为无效调用）。"""
    model = _MODELS.get(name)
    if model is None:
        return f"unknown_tool:{name}"
    try:
        # strict=True：不做隐式类型转换（如 "5"→5），模型传错类型必须报错而非悄悄修正
        model.model_validate(args, strict=True)
    except ValidationError as e:
        err = e.errors()[0]
        loc = ".".join(str(x) for x in err.get("loc", []))
        typ = err.get("type", "")
        if typ == "missing":
            return f"missing:{loc}"
        if typ == "extra_forbidden":
            return f"extra_arg:{loc}"
        if typ in ("string_type", "list_type", "int_type", "dict_type", "bool_type"):
            return f"type:{loc}"
        if typ == "string_pattern_mismatch":
            return f"pattern:{loc}={err.get('input')}"
        # value_error（field_validator 抛出的 enum/取值校验）
        return str(err.get("msg", typ)).removeprefix("Value error, ")
    return None
