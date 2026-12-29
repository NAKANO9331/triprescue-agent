"""模擬模型：介面和真實模型相同，但用固定規則決定要呼叫哪些工具。

沒有金鑰也能操作所有功能；工具查到的行程、天氣、匯率都是真的。
它聽不懂複雜的句子，也不能用來評估模型品質。
"""
from __future__ import annotations

import asyncio
import json
import random
import re
from datetime import date, timedelta
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from ..orders.model import dates
from ..orders.rules import rule_parse
from .llm import LLMError

Call = tuple[str, dict]


class SimulatedChat(BaseChatModel):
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
        if "save_bookings" in self.bound:
            text, plan = "", [("save_bookings", {"bookings": rule_parse(messages[-1].content)})]
        elif "list_orders" in self.bound:
            text, plan = converse(messages)
        else:
            text, plan = "", replan(messages)
        calls = [{"name": n, "args": a, "id": f"call_{len(messages)}_{i}"} for i, (n, a) in enumerate(plan)]
        m = AIMessage(content=text, tool_calls=calls, usage_metadata={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0})
        return ChatResult(generations=[ChatGeneration(message=m)])


def replan(messages: list[BaseMessage]) -> list[Call]:
    """重排：全部試算一遍，提交分數最好的三個。"""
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


# ---------- 對話 ----------
KIND = [("hotel", r"飯店|酒店|旅館|住宿|住哪|住在哪|民宿|入住|退房|hotel"), ("train", r"火車|高鐵|台鐵|新幹線|鐵路|train"), ("bus", r"巴士|客運|bus"), ("transfer", r"接送|接駁"),
        ("activity", r"門票|票券|活動|樂園|表演|演出|展覽|景點|ticket"), ("meal", r"餐廳|吃|晚餐|午餐|早餐|訂位"), ("flight", r"機票|航班|班機|飛機|起飛|flight")]
CUR = {"日圓": "JPY", "日幣": "JPY", "日元": "JPY", "韓元": "KRW", "韓幣": "KRW", "美元": "USD", "美金": "USD", "歐元": "EUR", "英鎊": "GBP", "港幣": "HKD", "泰銖": "THB", "人民幣": "CNY",
       "新幣": "SGD", "台幣": "TWD", "臺幣": "TWD"}
HELP = "我可以查你的行程資料，例如：「接下來要去哪」「飯店的訂單編號」「明天有什麼行程」「飛機有準時嗎」「後天的天氣」「5000 日圓是多少台幣」「行程有沒有問題」「總共花多少錢」。"


def when(q: str, today: date, first: date) -> date | None:
    for word, n in (("大後天", 3), ("後天", 2), ("明天", 1), ("明晚", 1), ("今天", 0), ("今晚", 0)):
        if word in q:
            return today + timedelta(days=n)
    if m := re.search(r"第\s*([一二三四五六七八九十]|\d+)\s*天", q):
        n = "一二三四五六七八九十".find(m[1]) + 1 or int(m[1])
        return first + timedelta(days=n - 1)
    if d := dates(q, today):
        return d[0][1]
    if m := re.search(r"(?<!\d)(\d{1,2})/(\d{1,2})(?!\d)", q):
        try:
            return first.replace(month=int(m[1]), day=int(m[2]))
        except ValueError:
            return None
    return None


def asks_to_change(q: str) -> bool:
    """要求代為取消或訂購。改搭另外處理，因為有方案可以查。"""
    return bool(re.search(r"(幫我|替我|直接|麻煩|請).{0,12}(取消|退訂|退票|退掉|預訂|訂一)", q)) and not re.search(r"取消了嗎|取消了沒|有沒有取消|免費取消", q)


ASKED = re.compile(r"[?？嗎呢]\s*$|什麼|哪|如果|假如|是不是|有沒有")


def decide(q: str, today: date, first: date) -> list[Call]:
    if not ASKED.search(q) and (m := re.search(r"(?:請?(?:幫我)?記住|記得)[，,：:\s]*([^。！？?!，,]{2,50})|(我[^。！？?!，,]{0,8}(?:不吃|不能吃|過敏|喜歡|偏好|習慣|怕)[^。！？?!，,]{0,40})", q)):
        said = (m[1] or m[2]).strip()
        return [("remember", {"content": said, "kind": "飲食" if re.search("吃|過敏|素", said) else "其他", "quote": said})]
    if "免費取消" in q or "取消期限" in q:
        return [("check_trip", {})]
    if m := re.search(r"租車|保險|網卡|簽證|郵輪", q):       # 行程沒有這些類別，用關鍵字查，查不到就會明說
        return [("list_orders", {"text": m[0]})]
    day, kind = when(q, today, first), next((k for k, p in KIND if re.search(p, q, re.I)), None)
    codes = [c for w, c in sorted(((q.index(w), c) for w, c in CUR.items() if w in q))] + [x for x in re.findall(r"\b[A-Z]{3}\b", q) if x in CUR.values()]
    amount = re.search(r"\d[\d,]*(?:\.\d+)?", q)
    if codes and (amount or "匯率" in q):
        a, b = codes[0], next((c for c in codes[1:] if c != codes[0]), "TWD" if codes[0] != "TWD" else "JPY")
        return [("convert_currency", {"amount": float(amount[0].replace(",", "")) if amount else 1, "from_currency": a, "to_currency": b})]
    if re.search(r"天氣|下雨|帶傘|雨傘|氣溫|幾度|冷不冷|熱不熱|穿什麼", q):
        city = re.search(r"(東京|大阪|京都|札幌|福岡|沖繩|名古屋|首爾|釜山|香港|曼谷|新加坡|台北|台中|台南|高雄|倫敦|巴黎|紐約)", q)
        return [("weather", {"day": (day or max(today, first)).isoformat(), **({"city": city[1]} if city else {})})]
    if re.search(r"改搭|方案|替代|改票|取消了怎麼辦", q):
        return [("rebooking_options", {})]
    if re.search(r"準時|延誤|誤點|取消了嗎|有沒有取消|航班狀態|航班動態|飛機.*(嗎|狀況)", q):
        m = re.search(r"\b([A-Z]{2,3}|[A-Z]\d|\d[A-Z])\s?(\d{2,4})\b", q.upper())
        return [("flight_status", {"code": m[1] + m[2]} if m else {})]
    if re.search(r"花費|花了|多少錢|總共|預算|費用", q) and not kind:
        return [("spending", {})]
    if re.search(r"檢查|有沒有問題|衝突|漏|來得及|趕得上|忘了", q):
        return [("check_trip", {})]
    if day or kind:
        return [("list_orders", {k: v for k, v in (("kind", kind), ("day", day and day.isoformat())) if v})]
    if re.search(r"接下來|下一|等一下|待會|現在|幾點|去哪", q):
        return [("next_up", {})]
    if re.search(r"訂單|編號|行程|代號|全部|所有", q):
        return [("list_orders", {})]
    return []


md = lambda s: f"{int(s[5:7])} 月 {int(s[8:10])} 日 {s[11:16]}"
CANNOT = "我不能取消、改票或訂位，這些操作請在畫面上自行確認。需要的話，我可以先幫你查訂單編號與免費取消期限。"
STATUS = {"scheduled": "照常", "delayed": "延誤", "cancelled": "取消"}


def line(o: dict) -> str:
    more = "，".join(x for x in (o.get("ref") and f"訂單編號 {o['ref']}", o.get("seat") and f"座位 {o['seat']}") if x)
    return f"{md(o['start'])}，{o['title']}{'（' + more + '）' if more else ''}"


def compose(name: str, d: dict) -> str:
    if "error" in d:
        return d["error"] + "。"
    if name == "list_orders":
        return "找不到符合的訂單。" if not d["orders"] else f"找到 {d['count']} 筆：\n" + "\n".join(map(line, d["orders"]))
    if name == "next_up":
        now = "".join(f"現在是「{o['title']}」的時間。" for o in d["in_progress"] if o["kind"] != "hotel")
        if not d["next"]:
            return now + "後面沒有其他行程了。"
        return f"{now}下一個是「{d['next']['title']}」，{md(d['next']['start'])} 開始，還有 {d['starts_in']}。"
    if name == "check_trip":
        return "沒有發現問題。" if not d["problems"] else f"發現 {len(d['problems'])} 件事要留意：\n" + "\n".join(f"{p['title']}：{p['detail']}" for p in d["problems"])
    if name == "spending":
        parts = "、".join(f"{k} NT${v:,}" for k, v in d["by_type_twd"].items())
        return f"總共 NT${d['total_twd']:,}，{d['party']} 人平均每人 NT${d['per_person_twd']:,}。{parts}。" + (f"另有 {d['orders_without_price']} 筆沒有填金額。" if d["orders_without_price"] else "")
    if name == "flight_status":
        def one(f):
            b = f.get("airport_board")
            board = f"機場看板顯示{STATUS[b['status']]}，預計 {b['estimated'][11:16]} 起飛。" if isinstance(b, dict) else f"{b}。" if b else ""
            t = f"，預計 {md(f['estimated_departure'])} 起飛" if f["status"] != "cancelled" else ""
            return f"{f['flight']} {f['from']} → {f['to']}：{STATUS[f['status']]}{t}。{board}"
        return "\n".join(map(one, d["flights"])) or "行程裡沒有這班飛機。"
    if name == "rebooking_options":
        if not d["disruptions"]:
            return "目前沒有需要處理的航班異動。"
        return "\n".join(f"{x['flight']}：" + ("；".join(f"{o['flight']} {o['depart'][11:16]} 出發、{o['arrive'][11:16]} 抵達，多付 NT${o['extra_cost_twd']:,}" for o in x["options"]) or "還沒有替代方案")
                         for x in d["disruptions"]) + "\n要改搭請在「處理」頁確認。"
    if name == "remember":
        return f"已經記下：{d['remembered']}（{d['scope']}）。"
    if name == "forget":
        return f"已經刪除：{d['forgotten']}。"
    if name == "weather":
        return f"{d['city']} {int(d['date'][5:7])} 月 {int(d['date'][8:10])} 日：{d['sky']}，{d['low']} 到 {d['high']} 度，降雨機率 {d['rain_pct']}%。"
    if name == "convert_currency":
        return f"{d['amount']:,.0f} {d['from']} 約等於 {d['result']:,.2f} {d['to']}。"
    return HELP


def converse(messages: list[BaseMessage]) -> tuple[str, list[Call]]:
    last = messages[-1]
    if isinstance(last, ToolMessage):
        used = [m for m in messages[max(i for i, m in enumerate(messages) if isinstance(m, HumanMessage)):] if isinstance(m, ToolMessage)]
        return "\n".join(compose(m.name, json.loads(m.content)) for m in used), []
    head = next((m.content for m in messages if isinstance(m, SystemMessage)), "")
    d = [date.fromisoformat(x) for x in re.findall(r"\d{4}-\d\d-\d\d", head)] or [date.today()]
    if asks_to_change(str(last.content)):
        return CANNOT, []
    calls = decide(str(last.content), d[0], d[1] if len(d) > 1 else d[0])
    return ("" if calls else HELP), calls
