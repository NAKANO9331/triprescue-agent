"""全球機場的時區與座標（離線資料，約八千個機場）。"""
from __future__ import annotations

from datetime import datetime, timezone
from functools import cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import airportsdata

from .ground import NAMES

DB = airportsdata.load("IATA")
MORE = {"RMQ": "台中", "HUN": "花蓮", "TTT": "台東", "MZG": "澎湖", "KNH": "金門", "NGO": "名古屋", "SDJ": "仙台", "HIJ": "廣島", "KMJ": "熊本", "OKJ": "岡山",
        "TAK": "高松", "KOJ": "鹿兒島", "GMP": "金浦", "PUS": "釜山", "CJU": "濟州", "MFM": "澳門", "PVG": "上海浦東", "SHA": "上海虹橋", "PEK": "北京首都", "PKX": "北京大興",
        "CAN": "廣州", "SZX": "深圳", "XMN": "廈門", "BKK": "曼谷", "DMK": "曼谷廊曼", "CNX": "清邁", "HKT": "普吉", "SIN": "新加坡", "KUL": "吉隆坡", "SGN": "胡志明市",
        "HAN": "河內", "DAD": "峴港", "MNL": "馬尼拉", "CEB": "宿霧", "DPS": "峇里島", "CGK": "雅加達", "SYD": "雪梨", "MEL": "墨爾本", "BNE": "布里斯本", "AKL": "奧克蘭",
        "LAX": "洛杉磯", "SFO": "舊金山", "SEA": "西雅圖", "JFK": "紐約甘迺迪", "EWR": "紐約紐華克", "ORD": "芝加哥", "YVR": "溫哥華", "YYZ": "多倫多", "HNL": "檀香山",
        "LHR": "倫敦希斯洛", "LGW": "倫敦蓋威克", "CDG": "巴黎戴高樂", "FRA": "法蘭克福", "MUC": "慕尼黑", "AMS": "阿姆斯特丹", "VIE": "維也納", "PRG": "布拉格", "FCO": "羅馬",
        "MXP": "米蘭", "ZRH": "蘇黎世", "BCN": "巴塞隆納", "MAD": "馬德里", "IST": "伊斯坦堡", "DXB": "杜拜", "DOH": "杜哈"}
CHINESE = NAMES | MORE


def known(code: str | None) -> bool:
    return bool(code) and code in DB


def name(code: str) -> str:
    return CHINESE.get(code) or (DB[code]["city"] or code if code in DB else code)


def spot(code: str) -> tuple[float, float]:
    return DB[code]["lat"], DB[code]["lon"]


def zone(code: str) -> str:
    return DB[code]["tz"]


@cache
def _zone(name_: str) -> ZoneInfo:
    return ZoneInfo(name_)


def valid_zone(name_: str) -> bool:
    try:
        _zone(name_)
        return True
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False


def localize(t: datetime, zone_name: str) -> datetime:
    """把當地時間換成帶固定時差的時間。日光節約時間以那一天為準。"""
    return t.replace(tzinfo=timezone(t.replace(tzinfo=_zone(zone_name)).utcoffset()))
