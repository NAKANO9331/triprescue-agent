"""模型閘道：任何 LangChain 支援的模型都從這裡呼叫，統一處理限流、重試、熔斷與追蹤。

換模型只改 LLM_MODEL，例如 openai:<模型名稱>、google_genai:<模型名稱>、ollama:<模型名稱>。
"""
from __future__ import annotations

import asyncio
import json
import random
import time
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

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


class SimulatedChat(BaseChatModel):
    """不花錢的模擬模型：介面與真實模型相同，策略是固定規則。

    只用來測系統行為與壓測，不能用它的結果宣稱模型品質。
    """
    latency_ms: int = 300
    fail_rate: float = 0
    bound: tuple[str, ...] = ()

    @property
    def _llm_type(self) -> str:
        return "simulated"

    def bind_tools(self, tools, **_: Any):
        return self.model_copy(update={"bound": tuple(t.name for t in tools)})

    def _generate(self, *a, **k) -> ChatResult:
        raise NotImplementedError("只支援非同步呼叫")

    async def _agenerate(self, messages: list[BaseMessage], stop=None, run_manager=None, **_: Any) -> ChatResult:
        await asyncio.sleep(self.latency_ms / 1000 * random.uniform(.6, 1.6))
        if random.random() < self.fail_rate:
            raise LLMError("模擬故障")
        calls = [{"name": n, "args": a, "id": f"call_{len(messages)}_{i}"} for i, (n, a) in enumerate(self._decide(messages))]
        m = AIMessage(content="", tool_calls=calls, usage_metadata={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0})
        return ChatResult(generations=[ChatGeneration(message=m)])

    def _decide(self, messages: list[BaseMessage]) -> list[tuple[str, dict]]:
        if "save_bookings" in self.bound:
            from .importer import rule_parse
            return [("save_bookings", {"bookings": rule_parse(messages[-1].content)})]
        seen = [json.loads(m.content) for m in messages if isinstance(m, ToolMessage) and m.status != "error"]
        flights = next((s["flights"] for s in seen if "flights" in s), None)
        sims = [s for s in seen if "feasible" in s]
        if flights is None:
            return [("search_flights", {})]
        if not sims:
            return [("simulate_plan", {"flight_id": f["flight_id"]}) for f in flights]
        good = sorted((s for s in sims if s["feasible"]), key=lambda s: s["score"])[:3]
        reason = lambda s: "主要行程幾乎都保得住，只需要調整幾個時間" if s["dropped_count"] <= 1 else "會放棄部分活動，換取較低的額外花費"
        return [("submit_options", {"options": [{"flight_id": s["flight_id"], "reason": reason(s)} for s in good]})]


def simulated(bus: Bus | None = None, latency_ms: int | None = None, fail_rate: float | None = None) -> LLM:
    return LLM(SimulatedChat(latency_ms=config.MOCK_LATENCY_MS if latency_ms is None else latency_ms,
                             fail_rate=config.MOCK_FAIL_RATE if fail_rate is None else fail_rate), "mock", bus)


def make_llm(bus: Bus) -> LLM:
    if config.LLM_MODEL == "mock":
        return simulated(bus)
    from langchain.chat_models import init_chat_model
    extra = {"base_url": config.LLM_BASE_URL} if config.LLM_BASE_URL else {}
    return LLM(init_chat_model(config.LLM_MODEL, max_retries=0, timeout=config.LLM_TIMEOUT_S, **extra), config.LLM_MODEL, bus)
