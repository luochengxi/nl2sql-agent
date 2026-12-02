"""全项目共享的数据结构。

QueryPlan 是本项目的"枢纽契约"（见技术方案拆解 §4）：
理解侧（LLM/Mock）只负责产出它，执行侧（编译器/权限/校验）只消费它。
两侧可以独立演进、独立测试。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field


SCHEMA_VERSION = "1.3"   # 1.3: 空结果诊断 + 结构化引导（suggestions 从 str 升级为对象）


class Suggestion(BaseModel):
    """可执行的下一步引导。

    kind=requery：action 是结构化补丁，前端据此构造下一轮请求，
                  不再把自然语言塞回输入框让 LLM 重解析（避免 NL round-trip）。
    kind=stop：仅结束本轮，前端不发送任何 query；服务端记 STOP span + audit。
    """
    label: str
    kind: Literal["requery", "stop"] = "requery"
    query: str = ""                 # 展示/兜底用的自然语言问句
    action: dict[str, Any] = Field(default_factory=dict)  # {"op":"query","patch":{...}}


class Filter(BaseModel):
    column: str
    op: Literal["=", "IN", "LIKE"] = "="
    value: str


class TimeRange(BaseModel):
    start: str
    end: str
    preset: str | None = None
    compare_type: str | None = None          # mom | wow | dod | yoy
    compare_start: str | None = None
    compare_end: str | None = None


class QueryPlan(BaseModel):
    raw_query: str = ""
    business_line: str | None = None
    metrics: list[str] = Field(default_factory=list)       # 语义层 metric id
    dimensions: list[str] = Field(default_factory=list)    # 语义层 dimension id
    time_range: TimeRange | None = None
    filters: list[Filter] = Field(default_factory=list)
    metric_candidates: list[str] = Field(default_factory=list)  # 歧义候选 -> 触发澄清
    confidence: float = 0.90
    missing: list[str] = Field(default_factory=list)
    caliber_refs: list[str] = Field(default_factory=list)
    explanation: str = ""                  # "问题 -> SQL" 的映射说明
    inherited: bool = False                # 槽位是否来自上轮记忆
    clarification_question: str | None = None


@dataclass
class ResultSnapshot:
    """一次成功取数的不可变快照。

    结果版本化的核心：每次 query_metrics 成功都生成独立 ref，
    出口只认 final_ref 指向的那一份，后写不会覆盖先写（HP-037 病根）。
    """
    ref: str
    plan: QueryPlan
    result: Any                       # executor.QueryResult（避免循环 import）
    sql: str
    meta: dict = field(default_factory=dict)
    round: int = 0
    ts: str = ""


class UserContext(BaseModel):
    """权限画像：一次请求只解析一次，后续所有模块只读它。"""
    user_id: str
    name: str
    role: str
    role_label: str
    scope: str                              # all | region | city | store
    scope_values: dict[str, str] = Field(default_factory=dict)
    column_policy: dict[str, Any] = Field(default_factory=dict)


class ChatRequest(BaseModel):
    user_id: str
    query: str
    session_id: str | None = None
    business_line: str | None = None   # F11：显式指定/切换业务线
    # 企业级链路：调用方可透传 trace_id 让多轮落到同一条链路，
    # turn_index 标识事务内第几轮。不传则由服务端新建 trace / 视为第 1 轮。
    trace_id: str | None = None
    turn_index: int = 1
    # 结构化引导补丁：前端点了"改日期/放宽条件/看趋势"后带回来，
    # 服务端直接改 plan，不再靠自然语言重解析（企业级：动作可执行）。
    date_start: str | None = None
    date_end: str | None = None
    dimensions: list[str] | None = None
    clear_filters: bool = False
    op: str | None = None          # drilldown | export | end | query


class ChatResponse(BaseModel):
    session_id: str
    answer_type: Literal["result", "clarify", "fallback", "error"] = "result"
    text: str = ""
    sql: str | None = None
    columns: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    row_count: int = 0
    chart: dict[str, Any] | None = None
    compare: dict[str, Any] | None = None  # 同比/环比：当前值/对比值/差值/增长率
    confidence: float = 0.0
    plan: dict[str, Any] | None = None
    caliber_refs: list[str] = Field(default_factory=list)
    explanation: str = ""
    export_token: str | None = None
    drilldown_token: str | None = None
    dim_columns: list[str] = Field(default_factory=list)  # 前端表格下钻用的物理列名
    suggestions: list[Suggestion] = Field(default_factory=list)
    trace_id: str = ""
    result_ref: str = ""              # 本轮交付的结果快照 ref（result_001…），可追溯
    empty_kind: str = ""              # 空结果分类，见 executor.EMPTY_*；非空为 ""
    diagnosis_code: str = ""          # 稳定诊断码，如 EMPTY_PARTITION_NOT_READY
    diagnosis_detail: dict[str, Any] = Field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION  # 响应契约版本，供前端/评测做兼容判定


class AuditEvent(BaseModel):
    ts: str
    user_id: str
    session_id: str
    action: str
    detail: dict[str, Any] = Field(default_factory=dict)
