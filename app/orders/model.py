"""訂單草稿的格式，以及日期、時間、金額的讀法。所有解析方式共用同一套規則。"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from ..planning.airports import valid_zone
from ..planning.domain import Kind

LABEL = {"flight": "機票", "train": "火車", "bus": "巴士", "transfer": "接送", "hotel": "住宿", "activity": "門票與活動", "meal": "餐廳"}
DEFAULT_MIN = {"train": 120, "bus": 60, "transfer": 60, "hotel": 24 * 60, "activity": 120, "meal": 90}
CURRENCY = Literal["TWD", "JPY", "USD", "EUR", "GBP", "KRW", "HKD", "CNY", "THB", "SGD", "MYR", "VND", "AUD", "CAD", "CHF"]


class Draft(BaseModel):
    kind: Kind
    title: str = Field(min_length=1, max_length=100)
    start: str                                   # 當地時間 YYYY-MM-DDTHH:MM
    end: str | None = None
    zone: str | None = None                      # 時區名稱；None 代表依行程所在地推算
    flight_code: str | None = Field(None, max_length=12)
    origin: str | None = Field(None, max_length=60)     # 機票是機場三碼，火車與巴士是站名
    dest: str | None = Field(None, max_length=60)
    ref: str | None = Field(None, max_length=40)        # 訂單編號、訂位代號
    vendor: str | None = Field(None, max_length=60)
    seat: str | None = Field(None, max_length=60)
    place: str | None = Field(None, max_length=200)
    price: float | None = Field(None, ge=0, le=100_000_000)
    currency: CURRENCY | None = None
    cost: int = Field(0, ge=0, le=10_000_000)           # 折合台幣
    cancel_by: str | None = None                        # 免費取消期限
    issues: list[str] = []

    @field_validator("start", "end", "cancel_by")
    @classmethod
    def _local(cls, v):
        return None if v is None else datetime.fromisoformat(v).replace(tzinfo=None).isoformat(timespec="minutes")

    @field_validator("zone")
    @classmethod
    def _zone(cls, v):
        if v is not None and not valid_zone(v):
            raise ValueError("不認識的時區")
        return v


class Confirmed(Draft):
    priority: int = Field(3, ge=1, le=5)
    flexible_min: int = Field(0, ge=0, le=4320)         # 使用者說可以延後多久


MON = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
_M = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
DATE = re.compile(
    rf"(?P<y1>20\d\d)\s?[-/.年]\s?(?P<m1>\d{{1,2}})\s?[-/.月]\s?(?P<d1>\d{{1,2}})(?!\d)|(?P<d2>\b\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<m2>{_M}),?\s+(?P<y2>20\d\d)"
    rf"|\b(?P<m3>{_M})\s+(?P<d3>\d{{1,2}})(?:st|nd|rd|th)?,?\s+(?P<y3>20\d\d)|(?<![\d年/-])(?P<m4>\d{{1,2}})\s?月\s?(?P<d4>\d{{1,2}})\s?日", re.I)
TIME = re.compile(r"(?P<pre>上午|早上|中午|下午|晚上|午前|午後|AM|PM)?\s?(?<![\d:.])(?P<h>[01]?\d|2[0-4])\s?(?::(?P<m>[0-5]\d)|[點时時](?P<m2>[0-5]?\d)?分?)(?::[0-5]\d)?(?![\d:])\s?(?P<post>a\.?m\.?|p\.?m\.?)?", re.I)


def dates(text: str, today: date | None = None) -> list[tuple[int, date, bool]]:
    """(位置, 日期, 原文是否寫了年份)。沒寫年份時，取最近的將來。"""
    out, today = [], today or date.today()
    for m in DATE.finditer(text):
        g = m.groupdict()
        try:
            if g["y1"]:
                d, full = date(int(g["y1"]), int(g["m1"]), int(g["d1"])), True
            elif g["y2"]:
                d, full = date(int(g["y2"]), MON[g["m2"][:3].lower()], int(g["d2"])), True
            elif g["y3"]:
                d, full = date(int(g["y3"]), MON[g["m3"][:3].lower()], int(g["d3"])), True
            else:
                d, full = date(today.year, int(g["m4"]), int(g["d4"])), False
                if (today - d).days > 30:
                    d = d.replace(year=today.year + 1)
        except ValueError:
            continue
        out.append((m.start(), d, full))
    return out


def times(text: str) -> list[tuple[int, int, int]]:
    out = []
    for m in TIME.finditer(text):
        h, mi = int(m["h"]), int(m["m"] or m["m2"] or 0)
        mark = (m["post"] or m["pre"] or "").lower().replace(".", "")
        if mark in ("pm", "下午", "晚上", "午後", "中午") and h < 12:
            h += 0 if mark == "中午" and h >= 11 else 12
        elif mark in ("am", "上午", "早上", "午前") and h == 12:
            h = 0
        if h < 24:
            out.append((m.start(), h, mi))
    return out


SIGN = {"NT$": "TWD", "NTD": "TWD", "TWD": "TWD", "新台幣": "TWD", "新臺幣": "TWD", "JPY": "JPY", "¥": "JPY", "￥": "JPY", "HK$": "HKD", "HKD": "HKD", "US$": "USD", "USD": "USD", "S$": "SGD", "SGD": "SGD",
        "A$": "AUD", "AUD": "AUD", "CAD": "CAD", "€": "EUR", "EUR": "EUR", "£": "GBP", "GBP": "GBP", "₩": "KRW", "KRW": "KRW", "฿": "THB", "THB": "THB", "CNY": "CNY", "RMB": "CNY", "人民幣": "CNY", "MYR": "MYR", "RM": "MYR",
        "VND": "VND", "₫": "VND", "CHF": "CHF", "$": "USD"}
AFTER = {"日圓": "JPY", "日幣": "JPY", "円": "JPY", "韓元": "KRW", "韓圜": "KRW", "美元": "USD", "美金": "USD", "歐元": "EUR", "英鎊": "GBP", "港幣": "HKD", "泰銖": "THB", "元": "TWD", "台幣": "TWD", **{k: v for k, v in SIGN.items() if k.isalpha() and len(k) == 3 and k.isascii()}}
_alt = lambda d: "|".join(re.escape(k) for k in sorted(d, key=len, reverse=True))
MONEY = re.compile(rf"(?P<a>{_alt(SIGN)})\s?(?P<n>\d[\d,]*(?:\.\d{{1,2}})?)|(?P<n2>\d[\d,]*(?:\.\d{{1,2}})?)\s?(?P<b>{_alt(AFTER)})")


def money(text: str) -> tuple[float, str] | None:
    """優先採用寫著「總計」的那一行。"""
    lines = text.splitlines()
    for ln in [x for x in lines if re.search(r"總|合計|total|票價|金額|amount|paid", x, re.I)] + lines:
        if m := MONEY.search(ln):
            return float((m["n"] or m["n2"]).replace(",", "")), SIGN[m["a"]] if m["a"] else AFTER[m["b"]]
    return None
