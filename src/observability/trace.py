"""企业级链路追踪：Trace（端到端事务）→ Turn（对话轮次）→ Span（观测单元）。

遵循 OpenTelemetry 语义：
- trace_id  : 一次完整业务事务的全局唯一标识，跨轮共享。golden 里一个 case = 一个 trace。
- span_id   : 最小观测单元（一次 LLM 决策 / 一次工具调用）的唯一标识。
- turn_index: 事务内第几轮对话（多轮会话的轮次序号）。
- round     : 单轮内 LLM 决策轮次（1..MAX_ROUNDS）。
- 每个 span 都携带 session_id / user_id 作为业务关联属性，供聚合检索。

一次 /api/chat-fc 请求 = 一个 turn，turn 内产生两类 span：
- decision ：LLM 每轮想调用哪些工具（决策证据）
- tool_call：dispatcher 实际执行了什么（执行证据）

分开记的原因：测试要同时回答两个问题——
"模型选对了没"（看 decision）和"执行对了没"（看 tool_call）。
和 audit.py 的区别：audit 记业务事实（谁问了什么、导出了什么），
trace 记过程（选了什么工具、参数对不对、调了几次），专供评测断言。
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from collections import defaultdict
from datetime import datetime

from ..core.config import ROOT, settings

_LOCK = threading.Lock()
_TRACES: dict[str, list[dict]] = defaultdict(list)   # trace_id -> spans（跨轮共享）
_RECENT: list[dict] = []
_MAX = 2000


def new_trace(trace_id: str | None = None) -> str:
    """创建或复用 trace_id。

    golden runner 为每个 case 生成一个 trace_id 并在多轮间透传，
    因此同一个会话的多轮请求会落到同一个 trace 下，用 turn_index 区分。
    普通请求不传则由服务端生成（每请求一个独立 trace）。
    """
    return trace_id or uuid.uuid4().hex[:16]


def trace_path() -> str:
    return os.path.join(
        ROOT, settings().get("audit", {}).get("trace_path", "logs/trace.jsonl")
    )


def _write(span: dict) -> None:
    """统一写入：内存索引 + 滚动缓冲 + 落盘 JSONL。"""
    with _LOCK:
        _TRACES[span["trace_id"]].append(span)
        _RECENT.append(span)
        if len(_RECENT) > _MAX:
            _RECENT.pop(0)
        path = trace_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(span, ensure_ascii=False) + "\n")


def decision(trace_id: str, turn_index: int, round_no: int,
             raw_calls: list[dict], finish_reason: str | None,
             *, session_id: str = "", user_id: str = "") -> None:
    """记录 LLM 这一轮想调什么（决策证据）。"""
    _write({
        "ts": datetime.now().isoformat(timespec="milliseconds"),
        "trace_id": trace_id,
        "span_id": uuid.uuid4().hex[:8],
        "kind": "decision",
        "session_id": session_id,
        "user_id": user_id,
        "turn_index": turn_index,
        "round": round_no,
        "selected": [c.get("name") for c in raw_calls],
        "raw": raw_calls,
        "finish_reason": finish_reason,
    })


def tool_call(trace_id: str, turn_index: int, round_no: int,
              call_id: str | None, name: str | None, args: dict,
              result: dict, status: str, latency_ms: float,
              *, session_id: str = "", user_id: str = "",
              error: str | None = None,
              result_ref: str | None = None, final_ref: str | None = None) -> None:
    """记录 dispatcher 实际执行了什么（执行证据）。

    result 只放摘要（row_count / sql / doc_count），不放全量 rows——
    否则一次取数几万行会把 trace 撑爆，测试也用不上。
    """
    _write({
        "ts": datetime.now().isoformat(timespec="milliseconds"),
        "trace_id": trace_id,
        "span_id": uuid.uuid4().hex[:8],
        "kind": "tool_call",
        "session_id": session_id,
        "user_id": user_id,
        "turn_index": turn_index,
        "round": round_no,
        "call_id": call_id,
        "tool_name": name,
        "tool_args": args,
        "tool_return": result,
        "status": status,            # ok | empty | error | rejected（状态机守卫拒绝）
        "latency_ms": round(latency_ms, 2),
        "error": error,
        "result_ref": result_ref,    # 本次调用产生的快照 ref（query_metrics 才有）
        "final_ref": final_ref,      # 当前已锁定的主结果 ref
    })


def transition(trace_id: str, turn_index: int, round_no: int, *,
               from_state: str, event: str, to_state: str, allowed: bool,
               reason: str = "", final_ref: str | None = None,
               session_id: str = "", user_id: str = "") -> None:
    """记录一次状态机转移（含被守卫拒绝的转移）。

    allowed=false 的 transition 是评测断言的关键证据：证明「守卫生效」，
    而不是靠模型学乖不多查。
    """
    _write({
        "ts": datetime.now().isoformat(timespec="milliseconds"),
        "trace_id": trace_id,
        "span_id": uuid.uuid4().hex[:8],
        "kind": "transition",
        "session_id": session_id,
        "user_id": user_id,
        "turn_index": turn_index,
        "round": round_no,
        "from_state": from_state,
        "event": event,
        "to_state": to_state,
        "allowed": allowed,
        "reason": reason,
        "final_ref": final_ref,
    })


def guard(trace_id: str, turn_index: int, round_no: int, *,
          fails: list[str], session_id: str = "", user_id: str = "") -> None:
    """记录出口 guard 的结构校验结果（测试左移到运行时的证据）。"""
    _write({
        "ts": datetime.now().isoformat(timespec="milliseconds"),
        "trace_id": trace_id,
        "span_id": uuid.uuid4().hex[:8],
        "kind": "guard",
        "session_id": session_id,
        "user_id": user_id,
        "turn_index": turn_index,
        "round": round_no,
        "passed": not fails,
        "fails": list(fails),
    })


def trace(trace_id: str, turn_index: int | None = None) -> list[dict]:
    """取一个 trace 的全部 span；传 turn_index 则只取该轮。

    这是测试主入口：多轮 case 能一次拿全链路，也能按轮切分做精确断言。
    """
    with _LOCK:
        spans = [dict(s) for s in _TRACES.get(trace_id, [])]
    if turn_index is None:
        return spans
    return [s for s in spans if s.get("turn_index") == turn_index]


def recent(n: int = 200) -> list[dict]:
    """取最近的 span，排查用。"""
    with _LOCK:
        return [dict(r) for r in _RECENT[-n:]]


def reset() -> None:
    """清空内存缓冲，测试隔离用（落盘文件不动）。"""
    with _LOCK:
        _TRACES.clear()
        _RECENT.clear()
