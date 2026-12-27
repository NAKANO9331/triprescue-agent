"""地面資料：同城機場群與機場接送。以下班次與價格為模擬資料，正式使用要換成真實時刻表。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta, timezone

METRO = {"TPE": "TPE", "TSA": "TPE", "NRT": "TYO", "HND": "TYO", "KIX": "OSA", "ITM": "OSA"}
NAMES = {"TPE": "桃園", "TSA": "松山", "NRT": "成田", "HND": "羽田", "KIX": "關西", "ITM": "伊丹",
         "KHH": "高雄", "FUK": "福岡", "OKA": "那霸", "CTS": "札幌", "ICN": "仁川", "HKG": "香港"}
UTC = {**dict.fromkeys(["TPE", "TSA", "KHH", "HKG"], 8),
       **dict.fromkeys(["NRT", "HND", "KIX", "ITM", "FUK", "OKA", "CTS", "ICN"], 9)}   # 皆無日光節約


@dataclass(frozen=True)
class Link:
    title: str
    minutes: int
    cost: int                       # 每人
    hours: list[tuple[str, str]]


LINKS = {("NRT", "淺草"): Link("成田機場巴士", 90, 175, [("06:00", "23:00")]),
         ("HND", "淺草"): Link("羽田機場快線", 50, 130, [("05:30", "23:30")])}


def group(airport: str) -> list[str]:
    m = METRO.get(airport)
    return [a for a, x in METRO.items() if x == m] if m else [airport]


def tz(airport: str) -> timezone:
    return timezone(timedelta(hours=UTC[airport]))
