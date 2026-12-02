"""FC 通道健康探针：一条 query 走真实 /api/chat-fc，打印答案 + trace 摘要。

用途（资深测试工程师的"回归锚点"）：
  每改一处 FC 相关代码，先跑一次确认链路没断：
    .venv/bin/python tests/eval/probe_fc.py
  默认用例 = golden HP-001（近7日 按区域 有效订单量），期望 4 行、answer_type=result。

只读：不写任何业务状态，只发一次查询请求 + 读一次 trace。
"""
from __future__ import annotations

import sys, os
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient
from src.api.main import app
from src.core.config import settings
from src.observability import trace

ANCHOR_T = "2026-11-03"


def probe(query: str = "近7日 按区域 有效订单量", user_id: str = "U001",
          turn_index: int = 1, trace_id: str | None = None):
    settings()["time"]["today"] = ANCHOR_T
    tid = trace_id or trace.new_trace()
    client = TestClient(app)
    resp = client.post("/api/chat-fc", json={
        "user_id": user_id, "query": query,
        "trace_id": tid, "turn_index": turn_index,
    }).json()
    spans = client.get(f"/api/trace/{tid}").json()
    return resp, spans, tid


def report(resp: dict, spans: list, tid: str) -> dict:
    kinds = Counter(s.get("kind") for s in spans)
    calls = [s for s in spans if s["kind"] == "tool_call"]
    return {
        "trace_id": tid,
        "answer_type": resp.get("answer_type"),
        "row_count": resp.get("row_count"),
        "result_ref": resp.get("result_ref"),
        "sql": resp.get("sql"),
        "span_kinds": dict(kinds),
        "tool_calls": [(c.get("tool_name"), c.get("status")) for c in calls],
    }


if __name__ == "__main__":
    import json
    resp, spans, tid = probe()
    r = report(resp, spans, tid)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    # 健康判据：有 result + 至少一次成功的 query_metrics + 状态机走到 DONE
    ok = (r["answer_type"] == "result"
          and any(n == "query_metrics" and s == "ok" for n, s in r["tool_calls"])
          and any(s["kind"] == "transition" and s.get("to_state") == "DONE" for s in spans))
    print("PROBE", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)
