"""LLM 可插拔层。

为什么要 Mock + 真实双通道（见技术方案拆解 §11）:
1. 作品集可演示：别人 clone 下来没有 API Key 也能跑通全流程。
2. 测试可复现：Mock 输出确定，断言才稳定；真实模型有随机性。
3. 成本：开发调试不烧 token。

重要边界：LLM 只负责"从问句里抽取指标/维度/业务线"，
时间、权限范围、SQL 编译一律由确定性代码负责（见 intent.py / nl2sql.py）。
即使 LLM 返回乱码或超时，系统仍能降级到规则解析并给出正确结果。
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any

from .config import settings


class LLMProvider:
    name = "base"
    def complete_json(self, system: str, user: str): raise NotImplementedError
    def complete_with_tools(self, messages: list[dict], tools: list[dict],
                            tool_choice: str = "auto") -> dict | None:
        raise NotImplementedError
    @property
    def supports_tools(self) -> bool:
        return False
    @property
    def available(self) -> bool:
        return True

class MockProvider(LLMProvider):
    name = "mock"
    def __init__(self) -> None:
        self.scripted: list[dict] = []      # 测试注入预设 tool_calls

    def complete_json(self, system, user): return None
    def complete_with_tools(self, messages, tools, tool_choice="auto"):
        return {"content": "", "tool_calls": list(self.scripted),
                "finish_reason": "stop"}
    @property
    def available(self): return False

class OpenAILikeProvider(LLMProvider):
    name = "openai_like"

    def __init__(self) -> None:
        cfg = settings().get("llm", {})
        self.base_url = str(cfg.get("openai_base_url", "https://ws-8hbix6p5babbj3uf.cn-beijing.maas.aliyuncs.com/compatible-mode/v1")).rstrip("/")
        # self.base_url = str(cfg.get("openai_base_url", "https://api.openai.com/v1")).rstrip("/")
        self.model = str(cfg.get("openai_model", "qwen4-max"))
        # self.model = str(cfg.get("openai_model", "gpt-4o-mini"))
        self.api_key = os.environ.get(str(cfg.get("openai_api_key_env", "OPENAI_API_KEY")), "")
        self.temperature = float(cfg.get("temperature", 0))
        self.max_retries = int(cfg.get("max_retries", 2))
        self.timeout = float(cfg.get("timeout", 30))

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def _chat_completion(self, payload: dict, timeout: float) -> dict | None:
        """底层调用：重试/退避 + token 埋点。返回响应体 dict，失败返回 None。

        可重试：连接失败 / 超时 / 5xx / JSON 解析失败（指数退避 1s、2s）。
        不重试：4xx（参数错误等客户端问题，重试无意义）。
        """
        from ..observability import metrics

        url = f"{self.base_url}/chat/completions"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json",
                   "Authorization": f"Bearer {self.api_key}"}
        for attempt in range(self.max_retries + 1):
            t0 = time.perf_counter()
            try:
                req = urllib.request.Request(url, data=body, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code < 500:            # 4xx 客户端错误不重试
                    return None
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
                pass
            else:
                usage = data.get("usage") or {}
                metrics.observe_llm(
                    (time.perf_counter() - t0) * 1000,
                    prompt_tokens=int(usage.get("prompt_tokens") or 0),
                    completion_tokens=int(usage.get("completion_tokens") or 0),
                    retried=attempt > 0,
                )
                return data
            if attempt < self.max_retries:
                time.sleep(2 ** attempt)    # 1s、2s 退避
        return None

    def complete_json(self, system: str, user: str) -> dict[str, Any] | None:
        if not self.available:
            return None
        payload = {
            "model": self.model,
            "temperature": self.temperature,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        data = self._chat_completion(payload, self.timeout)
        if data is None:
            return None
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError):
            return None
        return _extract_json(content)


    @property
    def supports_tools(self) -> bool:
        return self.available


    def complete_with_tools(self, messages: list[dict], tools: list[dict],
                            tool_choice: str = "auto") -> dict | None:
        if not self.available:
            return None
        payload = {
            "model": self.model,
            "temperature": self.temperature,  # 保持 0，降低随机性
            "tools": tools,
            "tool_choice": tool_choice,
            "messages": messages,
        }
        data = self._chat_completion(payload, self.timeout)
        if data is None:
            return None
        try:
            ch = data["choices"][0]
            msg = ch["message"]
        except (KeyError, IndexError):
            return None
        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function", {})
            raw = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw)
            except json.JSONDecodeError:
                args = {"_parse_error": raw}
            calls.append({"id": tc.get("id"), "name": fn.get("name"),
                          "arguments": args})
        return {"content": msg.get("content") or "", "tool_calls": calls,
                "finish_reason": ch.get("finish_reason")}

def _extract_json(text: str) -> dict[str, Any] | None:
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


_provider: LLMProvider | None = None


def get_provider() -> LLMProvider:
    global _provider
    if _provider is None:
        name = settings().get("llm", {}).get("provider", "mock")
        _provider = OpenAILikeProvider() if name == "openai_like" else MockProvider()
    return _provider
