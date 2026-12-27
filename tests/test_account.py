"""登入、通知、LINE 綁定、限流與安全設定。"""
import base64
import hashlib
import hmac
import json
import time

import httpx

from app import auth, config, notify
from tests.conftest import drain
from tests.test_flow import event, me, start


class Outbox(notify.Sender):
    """攔下寄出的信；LINE 則走假伺服器。"""
    def __init__(self, line=None):
        self.mails, self.pushes = [], []

        def h(req):
            self.pushes.append((req.url.path, dict(req.headers), json.loads(req.content)))
            return line(len(self.pushes)) if line else httpx.Response(200, json={})
        super().__init__(httpx.AsyncClient(transport=httpx.MockTransport(h), base_url="http://line"))

    def enabled(self, channel):
        return True

    async def _email(self, to, title, body, key):
        self.mails.append((to, title, body, key))


def use(http_app, deps, box):
    from app import api
    api.app.state.sender = deps.sender = box
    return box


async def link_email(http, h, box, addr="me@example.com"):
    v = (await http.post("/api/email/start", json={"email": addr, "purpose": "email"}, headers=h)).json()
    assert "demo_code" not in v
    code = box.mails[-1][1].split()[-1]
    assert (await http.post("/api/email/verify", json={"id": v["id"], "code": code})).json() == {"ok": True}


async def test_one_notification_with_working_link(http, clean, deps, monkeypatch):
    box = use(http, deps, Outbox())
    h = {"Authorization": "Bearer " + (await http.post("/api/demo/start", json={})).json()["token"]}
    await link_email(http, h, box)
    await event(http, h)
    await drain(clean, deps)
    await event(http, h, "delayed", delay_min=60, minutes_ago=60)         # 過時的通知不會再吵一次
    await clean.execute("UPDATE jobs SET status='queued', attempts=0 WHERE kind='notify'")     # 任務被重跑也不會再寄
    await drain(clean, deps)
    sent = [m for m in box.mails if "SKY 801" in m[1]]
    assert len(sent) == 1 and "已取消" in sent[0][1] and sent[0][0] == "me@example.com"
    frag = dict(x.split("=", 1) for x in sent[0][2].split("/#")[1].split("&"))
    r = await http.get(f"/api/cases/{frag['case']}", headers={"Authorization": "Bearer " + frag["t"]})
    assert r.json()["status"] == "awaiting_choice"
    assert "/#case=" not in (await clean.fetchval("SELECT body FROM notifications"))          # 可登入的連結不落地


async def test_notifies_again_when_options_appear_and_when_resolved(http, clean, deps):
    box = use(http, deps, Outbox())
    h = {"Authorization": "Bearer " + (await http.post("/api/demo/start", json={})).json()["token"]}
    await link_email(http, h, box)
    await http.post("/api/demo/inject", json={"what": "sellout_all"}, headers=h)
    await event(http, h)
    await drain(clean, deps)
    await http.post("/api/demo/inject", json={"what": "seats"}, headers=h)
    await drain(clean, deps)
    await event(http, h, "scheduled")
    await drain(clean, deps)
    assert [m[1] for m in box.mails[1:]] == ["SKY 801 已取消，目前沒有替代方案", "找到新的替代方案", "SKY 801 恢復正常"]


async def test_delivery_failures(http, clean, deps):
    """LINE：5xx 用同一把金鑰重試；409 視為已送達；4xx 不重試。"""
    codes = [500, 409]
    box = use(http, deps, Outbox(lambda n: httpx.Response(codes[n - 1] if n <= 2 else 400)))
    h = await start(http)
    uid = await clean.fetchval("SELECT user_id FROM trips")
    await clean.execute("INSERT INTO contacts (user_id,channel,address) VALUES ($1,'line','U1')", uid)
    await drain(clean, deps)
    await clean.execute("UPDATE jobs SET run_at=now() WHERE kind='notify'")
    await drain(clean, deps)
    keys = [p[1]["x-line-retry-key"] for p in box.pushes]
    assert len(keys) == 2 and keys[0] == keys[1]
    assert await clean.fetchval("SELECT status FROM notifications") == "sent"
    await event(http, h, booking_id="f2")
    await drain(clean, deps)
    assert len(box.pushes) == 3 and await clean.fetchval("SELECT status FROM notifications ORDER BY id DESC LIMIT 1") == "failed"


async def test_without_transport_nothing_is_sent(http, clean, deps):
    h = {"Authorization": "Bearer " + (await http.post("/api/demo/start", json={})).json()["token"]}
    v = (await http.post("/api/email/start", json={"email": "a@b.co", "purpose": "email"}, headers=h)).json()
    await http.post("/api/email/verify", json={"id": v["id"], "code": v["demo_code"]})
    await event(http, h)
    await drain(clean, deps)
    assert [n["status"] for n in (await me(http, h))["notifications"]] == ["simulated"]


async def test_login_by_email(http, clean, deps, monkeypatch):
    box = use(http, deps, Outbox())
    ids = set()
    for addr in ("Foo@Example.com", "foo@example.com"):
        v = (await http.post("/api/email/start", json={"email": addr})).json()
        r = await http.post("/api/email/verify", json={"id": v["id"], "code": box.mails[-1][1].split()[-1]})
        ids.add(r.json()["token"].split(".")[0])
        assert (await http.post("/api/email/verify", json={"id": v["id"], "code": box.mails[-1][1].split()[-1]})).status_code == 400   # 只能用一次
    assert len(ids) == 1
    monkeypatch.setattr(config, "DEMO_MODE", False)
    box.enabled = lambda c: False
    assert (await http.post("/api/email/start", json={"email": "x@y.zz"})).status_code == 503     # 正式模式絕不把驗證碼回給畫面


async def test_code_guessing_is_blocked(http, clean, deps):
    box = use(http, deps, Outbox())
    v = (await http.post("/api/email/start", json={"email": "g@g.gg"})).json()
    code = box.mails[-1][1].split()[-1]
    wrong = f"{(int(code) + 1) % 10**6:06}"
    for _ in range(5):
        assert (await http.post("/api/email/verify", json={"id": v["id"], "code": wrong})).status_code == 400
    assert (await http.post("/api/email/verify", json={"id": v["id"], "code": code})).status_code == 400


async def test_mail_bombing_is_limited(http, clean, deps):
    use(http, deps, Outbox())
    codes = [(await http.post("/api/email/start", json={"email": "victim@example.com"})).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    for bad in ("a@b.co\nBcc: x@y.zz", "a@b", "a b@c.dd", "<a@b.co>"):
        assert (await http.post("/api/email/start", json={"email": bad})).status_code == 422


async def test_token_expiry_and_revocation(http, clean, deps):
    get = lambda t: http.get("/api/me", headers={"Authorization": "Bearer " + t})
    assert (await get(auth.make_token("u-1", 60))).status_code == 200
    old = auth.make_token("u-1", 60, now=time.time() - 61)
    assert (await get(old)).status_code == 401
    u, iat, exp, sig = old.split(".")
    assert (await get(f"{u}.{iat}.{int(exp) + 9999}.{sig}")).status_code == 401               # 改期限會讓簽章失效
    t = auth.make_token("u-1", 600, now=time.time() - 5)
    assert (await http.post("/api/logout-everywhere", headers={"Authorization": "Bearer " + t})).status_code == 200
    assert (await get(t)).status_code == 401
    assert (await get(auth.make_token("u-1", 600, now=time.time() + 1))).status_code == 200
    assert (await get(auth.make_token("u-2"))).status_code == 200


async def test_line_binding(http, clean, deps, monkeypatch):
    assert (await http.post("/api/line/webhook", content=b"{}")).status_code == 503
    monkeypatch.setattr(config, "LINE_CHANNEL_TOKEN", "t")
    monkeypatch.setattr(config, "LINE_CHANNEL_SECRET", "s")
    box = use(http, deps, Outbox())
    h = {"Authorization": "Bearer " + auth.make_token("u-line")}
    code = (await http.post("/api/line/start", headers=h)).json()["code"]

    async def hook(ev, secret=b"s"):
        raw = json.dumps({"events": [ev]}).encode()
        return await http.post("/api/line/webhook", content=raw, headers={"x-line-signature": base64.b64encode(hmac.new(secret, raw, hashlib.sha256).digest()).decode()})
    msg = lambda uid: {"type": "message", "source": {"userId": uid}, "replyToken": "r", "message": {"type": "text", "text": code.lower()}}
    assert (await hook(msg("Uevil"), b"wrong")).status_code == 401
    assert (await hook(msg("U1"))).status_code == 200
    await hook(msg("U2"))                                                 # 綁定碼只能用一次
    assert [r["address"] for r in await clean.fetch("SELECT address FROM contacts")] == ["U1"]
    assert (await me(http, h))["contacts"] == [{"channel": "line", "address": ""}]
    await hook({"type": "unfollow", "source": {"userId": "U1"}})
    assert await clean.fetchval("SELECT count(*) FROM contacts") == 0
    assert [p[0] for p in box.pushes] == ["/v2/bot/message/reply"] * 2


async def test_demo_rate_limit_and_proxy_header(http, clean, deps, monkeypatch):
    monkeypatch.setattr(config, "DEMO_RPM", 5)
    codes = [(await http.post("/api/demo/start", json={}, headers={"X-Forwarded-For": f"1.1.1.{i}"})).status_code for i in range(8)]
    assert codes == [200] * 5 + [429] * 3                                 # 預設不相信來路不明的標頭
    monkeypatch.setattr(config, "TRUST_PROXY", True)
    codes = [(await http.post("/api/demo/start", json={}, headers={"X-Forwarded-For": f"1.1.1.{i}, 9.9.9.9"})).status_code for i in range(8)]
    assert codes == [200] * 5 + [429] * 3                                 # 開啟後看代理寫的那一個，偽造左邊沒用


async def test_headers_and_metrics_access(http, clean, monkeypatch):
    r = await http.get("/")
    assert "default-src 'none'" in r.headers["content-security-policy"] and "unsafe" not in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    monkeypatch.setattr(config, "DEMO_MODE", False)
    assert (await http.get("/metrics")).status_code == 404 and (await http.post("/api/demo/start", json={})).status_code == 404
    monkeypatch.setattr(config, "METRICS_TOKEN", "m")
    assert (await http.get("/metrics")).status_code == 401
    assert (await http.get("/metrics", headers={"Authorization": "Bearer m"})).status_code == 200
