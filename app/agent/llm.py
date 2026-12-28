"""模型閘道：任何 LangChain 支援的模型都從這裡呼叫，統一處理限流、重試、熔斷與追蹤。

換模型只改 LLM_MODEL，例如 openai:gpt-6-luna、google_genai:<模型名稱>、ollama:<模型名稱>。
"""
from __future__ import annotations

import asyncio
import random
import re
import time

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage

from .. import config
from ..infra import telemetry
from ..infra.bus import Bus


class LLMError(Exception):
    pass


class Breaker:
    """連續失敗就暫停呼叫，讓案件立刻走備援規劃器，不必每件都等到逾時。"""
    def __init__(self, threshold: int = 5, cooldown_s: float = 20):
        self.threshold, self.cooldown_s, self.fails, self.open_until = threshold, cooldown_s, 0, 0.0

    def check(self) -> None:
        if time.monotonic() < self.open_until:
            raise LLMError("熔斷中")

    def ok(self) -> None:
        self.fails = 0

    def fail(self) -> None:
        self.fails += 1
        if self.fails >= self.threshold:
            self.open_until, self.fails = time.monotonic() + self.cooldown_s, 0


def http_status(e: Exception) -> int | None:
    """各家 SDK 的例外格式不同，但幾乎都帶著 HTTP 狀態碼。"""
    for x in (getattr(e, "status_code", None), getattr(getattr(e, "response", None), "status_code", None), getattr(e, "code", None)):
        if isinstance(x, int):
            return x
    return None


class LLM:
    """重試由這裡負責，不用 SDK 內建的：每次重試都要重新排隊拿額度，否則會超過全域上限。"""

    def __init__(self, model: BaseChatModel, name: str, bus: Bus | None = None):
        self.model, self.name, self.bus = model, name, bus
        self.breaker, self.calls, self._bound = Breaker(), 0, {}

    def _with(self, tools: tuple, force: str | None):
        if not tools:
            return self.model
        key = (tuple(t.name for t in tools), force)
        if key not in self._bound:                           # 工具結構只轉換一次
            self._bound[key] = self.model.bind_tools(list(tools), **({"tool_choice": force} if force else {}))
        return self._bound[key]

    async def invoke(self, messages: list[BaseMessage], tools=(), force: str | None = None) -> AIMessage:
        self.breaker.check()
        model, err = self._with(tuple(tools), force), "未知錯誤"
        for attempt in range(3):
            if self.bus:
                await self.bus.throttle("llm", config.LLM_RPM)
            delay = 2 ** attempt * random.uniform(.5, 1)
            self.calls += 1
            try:
                # 屬性名稱採用 OpenTelemetry 的 GenAI 語意慣例，支援它的後台能直接畫出用量與延遲
                with telemetry.span(f"chat {self.name}", **{"gen_ai.operation.name": "chat", "gen_ai.request.model": self.name,
                                                            "triprescue.attempt": attempt + 1}) as s:
                    t = time.monotonic()
                    async with asyncio.timeout(config.LLM_TIMEOUT_S):
                        r = await model.ainvoke(messages)
                    r.response_metadata["ms"] = int((time.monotonic() - t) * 1000)
                    for k in ("input_tokens", "output_tokens"):
                        s.set_attribute(f"gen_ai.usage.{k}", (r.usage_metadata or {}).get(k, 0))
                self.breaker.ok()
                if "length" in (meta := r.response_metadata).values() or meta.get("status") == "incomplete" or meta.get("stop_reason") == "max_tokens":
                    raise LLMError("回覆超過輸出上限，內容不完整")      # 半份工具參數或半句答案都不能用
                return r
            except LLMError:
                raise
            except Exception as e:
                code = http_status(e)
                err = f"HTTP {code}" if code else type(e).__name__
                if code and code not in (408, 409, 429) and code < 500:
                    raise LLMError(f"{err}: {str(e)[:200]}") from e        # 請求本身有錯，重試沒用
                try:
                    delay = max(delay, min(float(e.response.headers.get("retry-after", 0)), 20))
                except (AttributeError, TypeError, ValueError):
                    pass
            if attempt < 2:
                await asyncio.sleep(delay)
        self.breaker.fail()
        raise LLMError(err)


def simulated(bus: Bus | None = None, latency_ms: int | None = None, fail_rate: float | None = None) -> LLM:
    from .simulated import SimulatedChat
    return LLM(SimulatedChat(latency_ms=config.MOCK_LATENCY_MS if latency_ms is None else latency_ms,
                             fail_rate=config.MOCK_FAIL_RATE if fail_rate is None else fail_rate), "mock", bus)


def make_llm(bus: Bus) -> LLM:
    if config.LLM_MODEL == "mock":
        return simulated(bus)
    from langchain.chat_models import init_chat_model
    extra = {"base_url": config.LLM_BASE_URL} if config.LLM_BASE_URL else {}
    if not config.LLM_BASE_URL and re.match(r"openai:(gpt-[5-9]|o\d)", config.LLM_MODEL):
        extra = {"use_responses_api": True, "reasoning": {"effort": config.LLM_REASONING}}    # 推理機型的工具呼叫只能走 Responses API
    return LLM(init_chat_model(config.LLM_MODEL, max_retries=0, timeout=config.LLM_TIMEOUT_S, **extra), config.LLM_MODEL, bus)
