"""Agent 的工具。全是唯讀或「提交建議」，沒有訂位能力。

就算行程備註裡藏了惡意指令，最壞也只是推薦順序不理想，不會花使用者的錢。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from langchain_core.tools import tool
from langgraph.prebuilt import ToolRuntime
from pydantic import BaseModel, Field

from ..planning.domain import Itinerary, Plan, Trip
from ..planning.planner import repair


class ToolError(Exception):
    """訊息會原樣回給模型，讓它自己修正。"""


@dataclass
class Session:
    """一次重排的工作區。模型看不到它，只能透過工具影響它。"""
    trip: Trip
    broken_id: str
    flights: dict[str, Itinerary]
    plans: dict[str, Plan] = field(default_factory=dict)
    final: list[tuple[Plan, str]] | None = None

    def search(self) -> dict:
        return {"flights": [{"flight_id": f.id, "code": f.code, "dep": f.dep.isoformat(), "arr": f.arr.isoformat(),
                             "from": f.origin, "to": f.dest, "stops": len(f.legs) - 1, "fare_diff_per_person": f.fare_diff,
                             "checked_bag_included": None if f.bag_kg is None else f.bag_kg > 0, "is_current_booking": f.own}
                            for f in self.flights.values()]}

    def simulate(self, flight_id: str) -> dict:
        f = self.flights.get(flight_id)
        if not f:
            raise ToolError("沒有這個航班，請使用 search_flights 回傳的 flight_id")
        p = repair(self.trip, self.broken_id, f)
        if p is None:
            return {"flight_id": f.id, "feasible": False}
        self.plans[f.id] = p
        pick = lambda a: [c.title for c in p.changes if c.action == a]
        return {"flight_id": f.id, "feasible": True, "arrive": f.arr.isoformat(), "extra_cost": p.extra_cost,
                "lost_value": p.lost_value, "dropped_count": p.dropped, "dropped": pick("drop"),
                "shifted": pick("shift"), "warnings": p.warnings, "score": p.score}

    def submit(self, options: list[Option]) -> dict:
        final, seen = [], set()
        for o in options:
            reason = o.reason.strip()
            if o.flight_id not in self.plans:
                raise ToolError(f"{o.flight_id} 尚未試算為可行，不能提交")
            if o.flight_id in seen:
                raise ToolError("方案重複")
            if not reason or len(reason) > 120 or re.search(r"\d", reason):
                raise ToolError("reason 必須是一百二十字以內、不含數字的一句話")
            seen.add(o.flight_id)
            final.append((self.plans[o.flight_id], reason))
        self.final = final
        return {"ok": True}


class Option(BaseModel):
    flight_id: str
    reason: str = Field(description="一句繁體中文，說明取捨，不含數字")


dump = lambda x: json.dumps(x, ensure_ascii=False)


@tool
async def search_flights(runtime: ToolRuntime[Session]) -> str:
    """列出仍可搭乘的替代航程，包含鄰近機場與一次轉機。"""
    return dump(runtime.context.search())


@tool
async def simulate_plan(flight_id: str, runtime: ToolRuntime[Session]) -> str:
    """試算改搭某航班後，後續每個預訂要保留、延後或放棄，以及花費。"""
    return dump(runtime.context.simulate(flight_id))


class Submit(BaseModel):
    options: list[Option] = Field(min_length=1, max_length=3)


@tool(args_schema=Submit)
async def submit_options(options: list[Option], runtime: ToolRuntime[Session]) -> str:
    """提交一到三個最終方案，提交後任務結束。"""
    return dump(runtime.context.submit(options))


TOOLS = [search_flights, simulate_plan, submit_options]
