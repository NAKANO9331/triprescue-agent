"""登入與通知管道。沒有密碼：用寄到信箱的一次性驗證碼登入。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import smtplib
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

from .. import config
from ..auth import bearer, client_ip, current_user, limit, make_token, sign, verify

r = APIRouter(prefix="/api")
log = logging.getLogger("account")
CODE_MIN = 10


def code_hash(scope: str, code: str) -> str:
    return sign(f"code:{scope}:{code}".encode())


class EmailStart(BaseModel):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^\s@<>,;:\"]+@[^\s@<>,;:\"]+\.[^\s@<>,;:\"]+$")
    purpose: Literal["login", "email"] = "login"


@r.post("/email/start")
async def email_start(req: Request, body: EmailStart, token: str = Depends(bearer)):
    pool, sender, addr = req.app.state.pool, req.app.state.sender, body.email.lower()
    user = None
    if body.purpose == "email" and (user := await verify(pool, token)) is None:
        raise HTTPException(401, "登入已過期，請重新登入")
    await limit(req, f"mail-ip:{client_ip(req)}", 5, 5)
    await limit(req, f"mail:{addr}", .5, 3, "這個信箱剛寄過驗證碼，請過幾分鐘再試")    # 避免被拿來轟炸別人的信箱
    vid, code = secrets.token_urlsafe(16), f"{secrets.randbelow(10**6):06}"
    out = {"id": vid}
    if sender.enabled("email"):
        try:
            await sender.send("email", addr, f"驗證碼 {code}", f"你的驗證碼是 {code}，{CODE_MIN} 分鐘內有效。\n\n如果不是你本人操作，請忽略這封信。", f"code-{vid}")
        except (OSError, smtplib.SMTPException):
            log.exception("驗證信寄送失敗")
            raise HTTPException(502, "驗證信寄不出去，請稍後再試") from None
    elif config.DEMO_MODE:
        out["demo_code"] = code                              # 展示模式沒有寄信服務，直接給畫面
    else:
        raise HTTPException(503, "尚未設定寄信服務，請聯絡管理者")
    await pool.execute("INSERT INTO verifications (id,purpose,user_id,address,code_hash,expires_at) VALUES ($1,$2,$3,$4,$5, now() + $6 * interval '1 minute')",
                       vid, body.purpose, user, addr, code_hash(vid, code), CODE_MIN)
    return out


class EmailVerify(BaseModel):
    id: str = Field(max_length=64)
    code: str = Field(pattern=r"^\d{6}$")


@r.post("/email/verify")
async def email_verify(req: Request, body: EmailVerify):
    pool = req.app.state.pool
    async with pool.acquire() as con, con.transaction():
        v = await con.fetchrow("SELECT *, expires_at > now() AS alive FROM verifications WHERE id=$1 AND purpose<>'line' FOR UPDATE", body.id)
        ok = v and v["alive"] and not v["used"] and v["tries"] < 5
        good = bool(ok) and hmac.compare_digest(v["code_hash"], code_hash(body.id, body.code))
        if ok:                                               # 錯誤次數必須留下來，所以不能在這裡拋例外讓交易回滾
            await con.execute("UPDATE verifications SET tries=tries+1, used=$2 WHERE id=$1", body.id, good)
        if good:
            user = v["user_id"]
            if v["purpose"] == "login":
                user = await con.fetchval(
                    """INSERT INTO accounts (user_id, email) VALUES ($1,$2) ON CONFLICT (email) DO UPDATE SET email=EXCLUDED.email RETURNING user_id""",
                    "u-" + secrets.token_hex(8), v["address"])
            await con.execute(
                """INSERT INTO contacts (user_id,channel,address) VALUES ($1,'email',$2)
                   ON CONFLICT (user_id,channel) DO UPDATE SET address=$2, created_at=now()""", user, v["address"])
    if not good:
        raise HTTPException(400, "驗證碼不正確或已過期。輸入錯誤五次後，需要重新寄送")
    return {"token": make_token(user)} if v["purpose"] == "login" else {"ok": True}


MCP_TTL_D = 30


@r.post("/mcp-token")
async def mcp_token(user: str = Depends(current_user)):
    """給 AI 助理用的唯讀權杖。「登出所有裝置」會一併撤銷。"""
    return {"url": f"{config.PUBLIC_URL}/mcp/", "token": make_token(user, MCP_TTL_D * 86400, kind="mcp"), "days": MCP_TTL_D}


@r.post("/logout-everywhere")
async def logout(req: Request, user: str = Depends(current_user)):
    """撤銷所有已簽發的權杖，包含通知信裡的連結。"""
    await req.app.state.pool.execute(
        "INSERT INTO accounts (user_id, not_before) VALUES ($1, now()) ON CONFLICT (user_id) DO UPDATE SET not_before=now()", user)
    return {"ok": True}


@r.delete("/contacts/{channel}")
async def remove_contact(channel: Literal["email", "line"], req: Request, user: str = Depends(current_user)):
    await req.app.state.pool.execute("DELETE FROM contacts WHERE user_id=$1 AND channel=$2", user, channel)
    return {"ok": True}


# ---------- LINE ----------

def line_ready() -> None:
    if not (config.LINE_CHANNEL_TOKEN and config.LINE_CHANNEL_SECRET):
        raise HTTPException(503, "尚未設定 LINE 官方帳號")


@r.post("/line/start", dependencies=[Depends(line_ready)])
async def line_start(req: Request, user: str = Depends(current_user)):
    await limit(req, f"line:{user}", 5, 5)
    code = f"TR-{secrets.token_hex(4).upper()}"
    await req.app.state.pool.execute(
        "INSERT INTO verifications (id,purpose,user_id,code_hash,expires_at) VALUES ($1,'line',$2,$3, now() + $4 * interval '1 minute')",
        secrets.token_urlsafe(16), user, code_hash("line", code), CODE_MIN)
    return {"code": code, "bot": config.LINE_BOT_ID}


@r.post("/line/webhook", dependencies=[Depends(line_ready)])
async def line_webhook(req: Request, x_line_signature: str = Header("")):
    """使用者把綁定碼傳給官方帳號，我們才知道他的 LINE 身分。必須先驗簽，再解析內容。"""
    raw = await req.body()
    want = base64.b64encode(hmac.new(config.LINE_CHANNEL_SECRET.encode(), raw, hashlib.sha256).digest())
    if not hmac.compare_digest(x_line_signature.encode(), want):
        raise HTTPException(401, "簽章錯誤")
    pool, sender = req.app.state.pool, req.app.state.sender
    for e in json.loads(raw).get("events", []):
        uid = (e.get("source") or {}).get("userId")
        if not uid:
            continue
        if e.get("type") == "unfollow":
            await pool.execute("DELETE FROM contacts WHERE channel='line' AND address=$1", uid)
        m = re.fullmatch(r"\s*(TR-[0-9A-F]{8})\s*", str((e.get("message") or {}).get("text", "")).upper())
        if e.get("type") != "message" or not m:
            continue
        async with pool.acquire() as con, con.transaction():
            user = await con.fetchval(
                """UPDATE verifications SET used=true WHERE id=(SELECT id FROM verifications WHERE purpose='line' AND NOT used
                   AND code_hash=$1 AND expires_at>now() LIMIT 1 FOR UPDATE) RETURNING user_id""", code_hash("line", m[1]))
            if user:
                await con.execute("""INSERT INTO contacts (user_id,channel,address) VALUES ($1,'line',$2)
                                     ON CONFLICT (user_id,channel) DO UPDATE SET address=$2, created_at=now()""", user, uid)
        if e.get("replyToken"):
            try:
                await sender.reply(e["replyToken"], "綁定完成，航班有異動時會在這裡通知你。" if user else "綁定碼無效或已過期，請回網頁重新產生。")
            except httpx.HTTPError:
                log.warning("LINE 回覆失敗；綁定結果不受影響")
    return {"ok": True}
