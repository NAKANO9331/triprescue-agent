"""即時查詢：天氣、匯率、桃園機場航班動態。都是免金鑰的公開服務。

查不到就明說，不用舊資料或常識代替。同一個查詢會快取，也不會同時送出兩次。
"""
from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta

import httpx

from .. import config
from ..flights.sources import TDX, TPE, Snapshot, Taoyuan

SKY = {0: "晴", 1: "大致晴朗", 2: "局部多雲", 3: "陰", 45: "有霧", 48: "有霧", 51: "毛毛雨", 53: "毛毛雨", 55: "毛毛雨", 56: "凍雨", 57: "凍雨", 61: "小雨", 63: "中雨", 65: "大雨", 66: "凍雨", 67: "凍雨",
       71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒", 80: "陣雨", 81: "陣雨", 82: "強陣雨", 85: "陣雪", 86: "強陣雪", 95: "雷雨", 96: "雷雨夾冰雹", 99: "雷雨夾冰雹"}


class LiveError(Exception):
    """訊息會直接顯示給使用者。"""


class Live:
    def __init__(self, http: httpx.AsyncClient | None = None):
        self.http = http or httpx.AsyncClient(timeout=8, headers={"User-Agent": "TripRescue"})
        self._cache: OrderedDict = OrderedDict()
        self._locks: dict = {}
        self.boards = [TDX()] if config.TDX_CLIENT_ID and config.TDX_CLIENT_SECRET else []
        self.boards.append(Taoyuan(self.http))

    async def _cached(self, key, ttl: float, fetch, label: str):
        lock = self._locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                hit = self._cache.get(key)
                if hit and time.monotonic() < hit[0]:
                    return hit[1]
                try:
                    v = await fetch()
                except (httpx.HTTPError, ValueError, KeyError, TypeError, RuntimeError) as e:
                    raise LiveError(f"{label}暫時連不上") from e
                self._cache[key] = (time.monotonic() + ttl, v)
                while len(self._cache) > 500:
                    self._cache.popitem(last=False)
                return v
        finally:
            if not lock.locked():
                self._locks.pop(key, None)

    async def _json(self, url: str, **params) -> dict:
        r = await self.http.get(url, params=params)
        r.raise_for_status()
        return r.json()

    async def find_city(self, name: str) -> dict:
        async def go():
            r = (await self._json("https://geocoding-api.open-meteo.com/v1/search", name=name, count=1, language="zh", format="json")).get("results")
            return r and {"name": r[0]["name"], "lat": r[0]["latitude"], "lon": r[0]["longitude"]}
        got = await self._cached(("city", name), 86400, go, "地點查詢服務")
        if not got:
            raise LiveError(f"找不到「{name}」這個城市")
        return got

    async def weather(self, lat: float, lon: float, day: date) -> dict:
        """預報只涵蓋未來十六天，超過就明說。"""
        async def go():
            d = (await self._json("https://api.open-meteo.com/v1/forecast", latitude=round(lat, 2), longitude=round(lon, 2), timezone="auto", forecast_days=16,
                                  daily="weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"))["daily"]
            return {t: {"sky": SKY.get(c, "不明"), "high": hi, "low": lo, "rain_pct": p} for t, c, hi, lo, p in
                    zip(d["time"], d["weather_code"], d["temperature_2m_max"], d["temperature_2m_min"], d["precipitation_probability_max"])}
        got = (await self._cached(("wx", round(lat, 2), round(lon, 2)), 1800, go, "天氣服務")).get(day.isoformat())
        if not got:
            raise LiveError(f"{day.month} 月 {day.day} 日還沒有天氣預報，預報只涵蓋未來 16 天")
        return got

    async def rate(self, a: str, b: str) -> float:
        """1 單位的 a 等於多少 b。"""
        if a == b:
            return 1.0
        async def go():
            r = await self._json(f"https://open.er-api.com/v6/latest/{a}")
            if r.get("result") != "success":
                raise ValueError(r.get("error-type"))
            return {"at": r["time_last_update_utc"], "rates": r["rates"]}
        got = await self._cached(("fx", a), 6 * 3600, go, "匯率服務")
        if b not in got["rates"]:
            raise LiveError(f"查不到 {b} 的匯率")
        return got["rates"][b]

    async def flight(self, code: str, airport: str, sched: datetime) -> dict:
        """查詢出發機場的即時看板。目前只有台灣的機場有免費的公開資料。"""
        if airport not in (config.POLL_AIRPORTS if len(self.boards) > 1 else ["TPE"]):
            raise LiveError("這個出發機場沒有可用的即時資料，目前只查得到台灣的機場")
        now, day = datetime.now(TPE), sched.astimezone(TPE).date()
        if not now.date() - timedelta(days=1) <= day <= now.date() + timedelta(days=1):
            raise LiveError("機場看板只有昨天到明天的航班，請在出發前一天再查")
        key, err = code.replace(" ", "").upper(), None
        for b in self.boards:
            try:
                snaps: list[Snapshot] = await self._cached(("board", b.name, airport), 180, lambda b=b: b.fetch(airport), "機場看板")
            except LiveError as e:
                err = e
                continue
            for s in snaps:
                if s.code == key and s.sched_dep.astimezone(TPE).date() == day:
                    return {"status": s.status, "scheduled": s.sched_dep.isoformat(), "estimated": (s.est_dep or s.sched_dep).isoformat(), "source": b.name}
        raise err or LiveError(f"機場看板上找不到 {code}")
