"""通知：和案件狀態在同一個交易寫入，再由 worker 寄出，所以不會「狀態改了卻忘記通知」。

保證「同一案件、同一種狀況、同一管道」只有一則。LINE 用防重送金鑰；
Email 沒有這種機制，若在寄出後、記錄前當機，極少數情況可能收到兩封。
"""
from __future__ import annotations

import asyncio
import re
import smtplib
import ssl
import uuid
from email.message import EmailMessage

import httpx

from . import config
from .auth import make_token
from .infra.jobs import Ctx, enqueue

TEXT = {
    "action": ("{code} {what}，請選擇替代方案", "「{trip}」的 {code} {what}。我們找到 {n} 個替代方案，請盡快選擇，座位可能會被搶走。"),
    "no_option": ("{code} {what}，目前沒有替代方案", "「{trip}」的 {code} {what}，目前沒有趕得上的替代航班。我們會持續查詢，一有方案就通知你。"),
    "found": ("找到新的替代方案", "「{trip}」的 {code} 有新的替代方案了，請盡快選擇。"),
    "resolved": ("{code} 恢復正常", "「{trip}」的 {code} 已恢復原本的時間，不需要改動行程。"),
    "needs_review": ("請向航空公司確認訂位", "「{trip}」的改票送出後沒有收到結果，可能已經訂成功。請先向航空公司確認，不要重複訂票。"),
    "failed": ("改票沒有成功", "「{trip}」的改票沒有完成，也沒有留下任何訂位。請重新選擇方案。"),
}


async def queue(con, case_id: int, kind: str) -> None:
    """必須在變更案件狀態的同一個交易內呼叫。"""
    c = await con.fetchrow(
        """SELECT c.user_id, jsonb_array_length(coalesce(c.options,'[]')) n, t.doc->>'title' trip, f.code, f.status
           FROM cases c JOIN trips t ON t.id=c.trip_id JOIN flights f ON f.id=c.flight_id WHERE c.id=$1""", case_id)
    if c is None:
        return
    if kind == "action" and await con.fetchval("SELECT 1 FROM notifications WHERE case_id=$1 AND kind='no_option' LIMIT 1", case_id):
        kind = "found"
    what = {"cancelled": "已取消", "delayed": "時間有變動"}.get(c["status"], "有異動")
    clean = lambda s: re.sub(r"[\x00-\x1f\x7f]+", " ", s)      # 標題會進信件標頭，不能有換行
    title, body = (clean(t.format(code=c["code"], what=what, trip=c["trip"], n=c["n"])) for t in TEXT[kind])
    for r in await con.fetch("SELECT channel, address FROM contacts WHERE user_id=$1", c["user_id"]):
        nid = await con.fetchval(
            """INSERT INTO notifications (user_id,case_id,kind,channel,address,title,body,dedupe) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
               ON CONFLICT (dedupe) DO NOTHING RETURNING id""",
            c["user_id"], case_id, kind, r["channel"], r["address"], title, body, f"{case_id}:{kind}:{r['channel']}")
        if nid:
            await enqueue(con, "notify", f"notify:{nid}", {"notification_id": nid}, priority=3)


def link(user: str, case_id: int) -> str:
    """連結放在 # 後面：瀏覽器不會把它送到伺服器，也就不會留在存取紀錄裡。"""
    return f"{config.PUBLIC_URL}/#case={case_id}&t={make_token(user, config.LINK_TTL_S)}"


class Sender:
    def __init__(self, client: httpx.AsyncClient | None = None):
        self.http = client or httpx.AsyncClient(base_url="https://api.line.me", timeout=15)

    def enabled(self, channel: str) -> bool:
        return bool(config.SMTP_HOST if channel == "email" else config.LINE_CHANNEL_TOKEN)

    async def send(self, channel: str, address: str, title: str, body: str, key: str) -> None:
        await (self._email if channel == "email" else self._line)(address, title, body, key)

    async def _email(self, to: str, title: str, body: str, key: str) -> None:
        m = EmailMessage()
        m["From"], m["To"], m["Subject"], m["Message-ID"] = config.MAIL_FROM, to, title, f"<{key}@triprescue>"
        m.set_content(body)

        def go():
            with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=20) as s:
                if s.has_extn("starttls") or config.SMTP_USER:
                    s.starttls(context=ssl.create_default_context())   # 有帳密時一定要加密，否則寧可失敗
                if config.SMTP_USER:
                    s.login(config.SMTP_USER, config.SMTP_PASSWORD)
                s.send_message(m)
        await asyncio.to_thread(go)

    async def _line(self, to: str, title: str, body: str, key: str) -> None:
        r = await self.http.post("/v2/bot/message/push", json={"to": to, "messages": [{"type": "text", "text": f"{title}\n\n{body}"}]},
                                 headers={"Authorization": f"Bearer {config.LINE_CHANNEL_TOKEN}",
                                          "X-Line-Retry-Key": str(uuid.uuid5(uuid.NAMESPACE_URL, key))})
        if r.status_code == 409:                              # 這一則先前已經被接受
            return
        r.raise_for_status()

    async def reply(self, token: str, text: str) -> None:
        await self.http.post("/v2/bot/message/reply", json={"replyToken": token, "messages": [{"type": "text", "text": text}]},
                             headers={"Authorization": f"Bearer {config.LINE_CHANNEL_TOKEN}"})


async def deliver(ctx: Ctx) -> None:
    n = await ctx.pool.fetchrow("SELECT * FROM notifications WHERE id=$1 AND status='queued'", ctx.payload["notification_id"])
    if n is None:
        return
    out = "simulated"
    if ctx.deps.sender.enabled(n["channel"]):
        try:
            await ctx.deps.sender.send(n["channel"], n["address"], n["title"], f"{n['body']}\n\n{link(n['user_id'], n['case_id'])}",
                                       f"notification-{n['id']}")
            out = "sent"
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 429 and e.response.status_code < 500:
                out = "failed"                                # 對方明確拒絕（例如已封鎖），重試沒用
            else:
                raise
    async with ctx.tx(finish=True) as con:
        await con.execute("UPDATE notifications SET status=$2, sent_at=now() WHERE id=$1", n["id"], out)
