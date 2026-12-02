"""轻量运行指标（可观测）：查询量、澄清率、兜底率、平均耗时。

为什么值得单独记：澄清率过高说明语义层/引导没做好；
兜底率过高说明意图识别不准。它们是评测体系的核心输入。
"""
from __future__ import annotations

import threading

_LOCK = threading.Lock()
_COUNTERS: dict[str, int] = {}
_LATENCY: list[float] = []

# LLM 调用可观测：次数 / token 用量 / 耗时（重试计数复用 _COUNTERS["llm_retries"]）
_LLM_CALLS: int = 0
_LLM_PROMPT_TOKENS: int = 0
_LLM_COMPLETION_TOKENS: int = 0
_LLM_LATENCY: list[float] = []


def incr(name: str, value: int = 1) -> None:
    with _LOCK:
        _COUNTERS[name] = _COUNTERS.get(name, 0) + value


def observe_latency(ms: float) -> None:
    with _LOCK:
        _LATENCY.append(ms)
        if len(_LATENCY) > 500:
            _LATENCY.pop(0)


def observe_llm(latency_ms: float, *, prompt_tokens: int = 0,
                completion_tokens: int = 0, retried: bool = False) -> None:
    """记录一次 LLM 调用的耗时 / token 用量 / 是否发生重试。"""
    global _LLM_CALLS, _LLM_PROMPT_TOKENS, _LLM_COMPLETION_TOKENS
    with _LOCK:
        _LLM_CALLS += 1
        _LLM_PROMPT_TOKENS += prompt_tokens
        _LLM_COMPLETION_TOKENS += completion_tokens
        _LLM_LATENCY.append(latency_ms)
        if len(_LLM_LATENCY) > 500:
            _LLM_LATENCY.pop(0)
        if retried:
            _COUNTERS["llm_retries"] = _COUNTERS.get("llm_retries", 0) + 1


def snapshot() -> dict:
    with _LOCK:
        c = dict(_COUNTERS)
        lat = list(_LATENCY)
        llm_calls = _LLM_CALLS
        llm_prompt = _LLM_PROMPT_TOKENS
        llm_completion = _LLM_COMPLETION_TOKENS
        llm_lat = list(_LLM_LATENCY)
    total = c.get("query", 0)
    return {
        "counters": c,
        "total_queries": total,
        "clarify_rate": round(c.get("clarify", 0) / total, 3) if total else 0.0,
        "fallback_rate": round(c.get("fallback", 0) / total, 3) if total else 0.0,
        "avg_latency_ms": round(sum(lat) / len(lat), 1) if lat else 0.0,
        "llm_calls": llm_calls,
        "llm_prompt_tokens": llm_prompt,
        "llm_completion_tokens": llm_completion,
        "llm_retries": c.get("llm_retries", 0),
        "llm_avg_latency_ms": round(sum(llm_lat) / len(llm_lat), 1) if llm_lat else 0.0,
    }
