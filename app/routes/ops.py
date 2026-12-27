"""外部系統與維運用的端點。"""
from __future__ import annotations

import hmac

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse
from prometheus_client import CollectorRegistry, Gauge, generate_latest

from .. import config
from ..auth import bearer, sign
from .common import FlightEvent, record

r = APIRouter()


@r.post("/api/events/flight", status_code=202)
async def flight_event(req: Request, x_signature: str = Header("")):
    """航班動態的 webhook。立刻落地並回應，實際工作交給 worker。"""
    raw = await req.body()
    if not hmac.compare_digest(x_signature.encode(), sign(raw).encode()):
        raise HTTPException(401, "簽章錯誤")
    try:
        e = FlightEvent.model_validate_json(raw)
    except ValueError:
        raise HTTPException(422, "事件格式錯誤") from None
    return await record(req, e)


@r.get("/healthz")
async def healthz(req: Request):
    await req.app.state.pool.fetchval("SELECT 1")
    return {"ok": True}


def metrics_access(token: str = Depends(bearer)) -> None:
    if config.METRICS_TOKEN:
        if not hmac.compare_digest(token.encode(), config.METRICS_TOKEN.encode()):
            raise HTTPException(401)
    elif not config.DEMO_MODE:
        raise HTTPException(404)                             # 正式模式沒設定就視為關閉


@r.get("/metrics", response_class=PlainTextResponse, dependencies=[Depends(metrics_access)])
async def metrics(req: Request):
    """從資料庫即時計算，因此任何一個 API 副本回報的都是全域數字。"""
    p, reg = req.app.state.pool, CollectorRegistry()

    async def table(name: str, doc: str, labels: list[str], sql: str) -> None:
        g = Gauge(name, doc, labels, registry=reg)
        for x in await p.fetch(sql):
            g.labels(*x[:-1]).set(x[-1])
    one = lambda name, doc, v: Gauge(name, doc, registry=reg).set(v or 0)
    await table("triprescue_jobs", "各狀態任務數", ["kind", "status"], "SELECT kind, status, count(*) FROM jobs GROUP BY 1,2")
    await table("triprescue_cases", "各狀態案件數", ["status", "planner"], "SELECT status, coalesce(planner,''), count(*) FROM cases GROUP BY 1,2")
    await table("triprescue_notifications", "各狀態通知數", ["channel", "status"], "SELECT channel, status, count(*) FROM notifications GROUP BY 1,2")
    await table("triprescue_events", "收到的航班事件與處理結果", ["source", "outcome"], "SELECT source, outcome, count(*) FROM flight_events GROUP BY 1,2")
    await table("triprescue_event_lag_p95_seconds", "事件發生到系統收到的 P95（近一天）", ["source"],
                """SELECT source, percentile_cont(.95) WITHIN GROUP (ORDER BY extract(epoch FROM received_at-observed_at))::float
                   FROM flight_events WHERE received_at > now() - interval '1 day' AND outcome='applied' GROUP BY 1""")
    one("triprescue_queue_oldest_seconds", "最舊的待辦等了多久（擴容依據）", await p.fetchval(
        "SELECT extract(epoch FROM now()-min(run_at))::float FROM jobs WHERE status='queued' AND run_at<=now()"))
    q = await p.fetchrow("""SELECT avg((num_nonnulls(fare_diff, seats_left, bag_kg))/3.0)::float full_rate,
                              count(*) FILTER (WHERE conflict) conflicts,
                              extract(epoch FROM max(now()-checked_at))::float oldest FROM flights WHERE dep > now()""")
    one("triprescue_field_completeness", "未來航班的欄位完整率", q["full_rate"])
    one("triprescue_flights_conflicting", "來源說法不一的航班數", q["conflicts"])
    one("triprescue_flight_data_oldest_seconds", "最久沒確認的未來航班", q["oldest"])
    one("triprescue_stale_choices_blocked", "因無法確認最新資料而擋下的改搭", await p.fetchval("SELECT count(*) FROM audit WHERE kind='stale_blocked'"))
    return generate_latest(reg).decode()
