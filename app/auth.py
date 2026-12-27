"""權杖：有期限、可撤銷。撤銷用帳號上的 not_before，不需要保存每一張權杖。"""
from __future__ import annotations

import hashlib
import hmac
import time

from fastapi import Header, HTTPException, Request

from . import config
from .infra.bus import RateLimited


def sign(data: bytes) -> str:
    return hmac.new(config.APP_SECRET.encode(), data, hashlib.sha256).hexdigest()


def make_token(user: str, ttl_s: int | None = None, now: float | None = None, kind: str = "user") -> str:
    """kind 寫進簽章：user 是完整權限，mcp 只能讀取。兩種不能互換。"""
    iat = int(time.time() if now is None else now)
    body = f"{user}.{iat}.{iat + (ttl_s or config.TOKEN_TTL_S)}"
    return f"{body}.{sign(f'{kind}:{body}'.encode())}"


async def verify(pool, token: str, kind: str = "user") -> str | None:
    body, _, sig = token.rpartition(".")
    if not body or not hmac.compare_digest(sig.encode(), sign(f"{kind}:{body}".encode()).encode()):
        return None
    user, iat, exp = body.rsplit(".", 2)
    if time.time() >= int(exp):
        return None
    if await pool.fetchval("SELECT not_before > to_timestamp($2) FROM accounts WHERE user_id=$1", user, int(iat)):
        return None
    return user


def subject(token: str) -> str:
    """只取出身分，不驗證；給已經驗證過的請求使用。"""
    return token.rsplit(".", 3)[0]


def bearer(authorization: str = Header("")) -> str:
    return authorization.removeprefix("Bearer ")


async def current_user(req: Request, authorization: str = Header("")) -> str:
    user = await verify(req.app.state.pool, bearer(authorization))
    if user is None:
        raise HTTPException(401, "登入已過期，請重新登入")
    return user


def client_ip(req: Request) -> str:
    if config.TRUST_PROXY:                       # 最右邊那一個是我們自己的代理加上的，左邊的可以偽造
        fwd = req.headers.get("x-forwarded-for", "").split(",")[-1].strip()
        if fwd:
            return fwd
    return req.client.host if req.client else "unknown"


async def limit(req: Request, name: str, per_min: float, burst: int, message: str = "操作太頻繁，請稍後再試") -> None:
    try:
        await req.app.state.bus.limit(name, per_min, burst)
    except RateLimited:
        raise HTTPException(429, message) from None
