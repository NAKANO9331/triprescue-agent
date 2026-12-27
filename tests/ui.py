"""用真實瀏覽器走完所有畫面，並量測可用性底線。

需要先啟動 API（DEMO_RPM=1000，避免被展示限流擋下）與 worker，並安裝 playwright：
  python -m tests.ui http://127.0.0.1:8000 [截圖資料夾]
檢查項目：文字對比 4.5:1、觸控區 44px、無橫向捲動、更新畫面後焦點不遺失、方向鍵可切換方案、主控台無錯誤。
"""
import sys

from playwright.sync_api import sync_playwright

ICS = "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART;TZID=Asia/Tokyo:20270306T100000\r\nDTEND;TZID=Asia/Tokyo:20270306T113000\r\nSUMMARY:茶道體驗\r\nEND:VEVENT\r\nEND:VCALENDAR"
AUDIT = r"""() => {
  const lin = v => { v /= 255; return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4 };
  const lum = c => .2126 * lin(c[0]) + .7152 * lin(c[1]) + .0722 * lin(c[2]);
  const parse = s => { const m = s.match(/[\d.]+/g).map(Number); return m.length < 4 ? [...m, 1] : m };
  const over = (f, b) => [0, 1, 2].map(i => f[i] * f[3] + b[i] * (1 - f[3])).concat(1);
  const bgOf = n => { const st = []; for (let e = n; e; e = e.parentElement) { const c = parse(getComputedStyle(e).backgroundColor); if (c[3] > 0) { st.push(c); if (c[3] === 1) break } } return st.reverse().reduce((b, c) => over(c, b), parse(getComputedStyle(document.body).backgroundColor)) };
  const seen = n => { const r = n.getBoundingClientRect(); return r.width > 1 && r.height > 1 && n.checkVisibility() };
  const low = [], small = [];
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (w.nextNode()) { const e = w.currentNode.parentElement; if (!w.currentNode.data.trim() || !seen(e) || e.closest('.visually-hidden,:disabled,script')) continue;
    const b = bgOf(e), f = over(parse(getComputedStyle(e).color), b), a = lum(f), c = lum(b), k = (Math.max(a, c) + .05) / (Math.min(a, c) + .05);
    if (k < 4.5) low.push(w.currentNode.data.trim().slice(0, 12) + ' ' + k.toFixed(2)) }
  for (const e of document.querySelectorAll('button,summary,select,textarea,input:not([type=radio]):not([type=checkbox]),label.opt,label.check')) if (seen(e)) { const r = e.getBoundingClientRect(), h = r.height + (e.closest('.segmented') ? 14 : 0); if (h < 43.5 || r.width < 43.5) small.push(e.innerText.slice(0, 10) + ' ' + Math.round(r.width) + '×' + Math.round(h)) }
  return { 低對比: [...new Set(low)], 觸控過小: [...new Set(small)], 橫向溢出: document.documentElement.scrollWidth > innerWidth };
}"""


def walk(b, base, out, scheme, width, height, scale=1):
    ctx = b.new_context(viewport={"width": width, "height": height}, color_scheme=scheme, has_touch=width < 860)
    ctx.grant_permissions(["clipboard-read", "clipboard-write"])
    pg, errs, name, bad = ctx.new_page(), [], f"{scheme}-{width}" + ("-large" if scale > 1 else ""), []
    pg.set_default_timeout(9000)
    pg.on("pageerror", lambda e: errs.append(str(e)))
    narrow = width < 860
    seen = lambda t: pg.wait_for_selector(f"#side >> text={t}")
    click = lambda t: pg.click(f"button:visible:has-text('{t}')")
    pg.goto(base)
    if scale > 1:
        pg.evaluate(f"document.documentElement.style.fontSize = '{scale * 100}%'")   # 頁面的 CSP 不允許插入樣式標籤

    def check(step):
        pg.wait_for_timeout(700)
        r = pg.evaluate(AUDIT)
        if any(r.values()):
            bad.append((step, {k: v for k, v in r.items() if v}))
        if out:
            pg.screenshot(path=f"{out}/{name}-{step}.png", full_page=not narrow or step in ("home", "done", "drafts"))

    def simulate(t):
        click("模擬狀況")
        pg.click(f"dialog button:has-text('{t}')")
        pg.wait_for_selector("dialog", state="hidden")

    seen("目前一切正常"); check("home")
    click("去程取消"); seen("請選一個方案"); check("options")
    # 鍵盤：方向鍵切換方案；即時更新後焦點仍在
    pg.focus("input[name=option]:checked"); first = pg.evaluate("document.activeElement.value")
    pg.keyboard.press("ArrowDown")
    assert pg.evaluate("document.querySelector('input[name=option]:checked').value") != first, "方向鍵沒有切換方案"
    if scheme == "light" and not narrow:
        pg.wait_for_timeout(11000)
        assert pg.evaluate("document.activeElement.name") == "option", "即時更新後焦點遺失"
    if narrow:
        click("行程"); check("trip"); click("處理")
    click("模擬狀況"); pg.wait_for_timeout(400); check("sheet"); pg.keyboard.press("Escape")
    simulate("晚到的舊通知"); seen("比已知的狀態還舊")
    simulate("中斷連線"); seen("資料來源斷線"); click("改搭"); seen("無法確認最新票價"); check("blocked")
    assert "分鐘前" in pg.inner_text("#side"), "資料已過舊，畫面卻沒有反映"
    assert pg.evaluate("document.querySelector('.notice.bad').getBoundingClientRect().top") < height, "錯誤訊息在螢幕外"
    simulate("恢復連線"); seen("恢復連線了"); simulate("漲價了"); seen("每人漲了"); click("改搭"); seen("我們沒有替你訂")
    simulate("TDX"); seen("說法不一"); seen("請選一個方案")
    click("改搭"); seen("機票已改好"); check("done")
    click("複製訊息"); pg.wait_for_selector("text=已複製")
    click("這班又取消了"); pg.wait_for_selector("#side >> text=/請選一個方案|沒有可行/")
    click("重新開始"); seen("目前一切正常"); click("去程延誤 1 小時"); seen("請選一個方案")
    pg.click(".opt:has-text('續搭')"); click("續搭原班機"); seen("依新時間更新")
    click("重新開始"); seen("目前一切正常"); click("回程取消"); seen("請選一個方案"); simulate("航空公司恢復"); seen("航班恢復正常")
    click("重新開始"); seen("目前一切正常"); click("加入訂單"); click("整理成草稿"); seen("請先選擇檔案或貼上信件"); check("import")
    # 訂單：範例信件加上檔案 → 草稿可編輯 → 加入目前行程
    click("使用範例信件"); pg.wait_for_timeout(300)
    pg.set_input_files("input[type=file]", [{"name": "活動.ics", "mimeType": "text/calendar", "buffer": ICS.encode()}, {"name": "照片.png", "mimeType": "image/png", "buffer": b"\x89PNG"}])
    seen("活動.ics"); click("整理成草稿"); seen("請確認這 3 筆訂單"); seen("讀不了圖片"); check("drafts")
    pg.click(".draft:has-text('茶道') button:has-text('編輯')"); seen("編輯訂單"); pg.fill("input[maxlength='60']", "A 席"); check("edit"); click("儲存"); seen("座位 A 席")
    click("加入行程"); seen("已加入 3 筆訂單"); check("orders")
    pg.click(".order:has-text('新幹線') summary"); seen("JR-5512"); click("複製編號"); pg.wait_for_selector("text=已複製")
    pg.click(".order[open] button:has-text('移除')"); click("確定移除"); seen("訂單已移除"); assert not pg.is_visible(".order:has-text('新幹線')")
    with pg.expect_download() as f:
        click("存成行事曆")
    assert "BEGIN:VCALENDAR" in open(f.value.path(), encoding="utf-8").read()
    # 助理：由工具查詢，重新整理後對話還在
    click("助理"); click("飯店的訂單編號"); seen("KM-204817"); pg.fill(".ask input", "第二天有什麼行程"); pg.keyboard.press("Enter"); seen("樂園一日票")
    assert pg.input_value(".ask input") == "", "送出後輸入框沒有清空"
    check("chat"); pg.reload(); seen("目前一切正常"); click("助理"); seen("樂園一日票"); click("清除對話"); seen("接下來要去哪裡")
    click("處理"); click("去程取消"); seen("請選一個方案")
    # 建立另一趟行程並切換
    click("訂單"); click("加入訂單"); click("使用範例信件"); pg.wait_for_timeout(300); click("整理成草稿"); seen("請確認這"); pg.select_option("select", "new"); check("new-trip")
    pg.fill("input[placeholder='我的行程']", "第二趟"); click("建立行程"); seen("行程已建立"); assert pg.locator("#side select option").count() == 2
    click("刪除整趟行程"); click("確定刪除"); seen("行程已刪除")

    # 通知：驗證信箱 → 出事時留下通知紀錄
    click("重新開始"); seen("目前一切正常"); click("通知"); pg.wait_for_selector("dialog >> text=最近的通知", state="detached")
    pg.fill("dialog input[type=email]", "不是信箱"); pg.click("dialog button:has-text('寄送驗證碼')"); pg.wait_for_selector("dialog >> text=完整的 Email")
    pg.fill("dialog input[type=email]", f"{name}@example.com"); pg.click("dialog button:has-text('寄送驗證碼')")
    code = pg.wait_for_selector("dialog >> text=驗證碼是").inner_text().split("驗證碼是 ")[1][:6]
    pg.fill("dialog input[inputmode=numeric]", code); pg.click("dialog button:has-text('確認')"); pg.wait_for_selector("dialog >> text=已驗證"); check("notify")
    pg.click("dialog button:has-text('連接 AI 助理')"); pg.wait_for_selector("dialog >> text=不能訂位"); check("mcp")
    pg.keyboard.press("Escape")

    # 去回程都出事：兩件都看得到，處理完第一件會接著處理第二件
    click("去程取消"); seen("請選一個方案")
    pg.evaluate("""async () => { const t = localStorage.getItem('triprescue.token');
        await fetch('/api/demo/event', {method: 'POST', headers: {'Content-Type': 'application/json', Authorization: 'Bearer ' + t}, body: JSON.stringify({booking_id: 'f2'})}) }""")
    pg.wait_for_timeout(1500); pg.reload()                    # 重新整理後要能接續，不會變成新的行程
    if scale > 1:
        pg.evaluate(f"document.documentElement.style.fontSize = '{scale * 100}%'")
    seen("還有 1 班飛機要處理"); check("two-cases")
    if not narrow:
        assert pg.is_visible("#trip >> text=這班也有異動"), "時間軸沒有標出另一班異動的飛機"
    click("改搭"); seen("機票已改好"); pg.click("#side button:has-text('SKY 822')"); seen("你剛更新了同一趟行程的另一班飛機")
    click("改搭"); seen("機票已改好"); assert not pg.is_visible("#side >> text=飛機要處理")
    click("通知"); pg.wait_for_selector("dialog >> text=沒有真的寄出"); pg.keyboard.press("Escape")

    # 沒有方案：自動重查，有人退票後不用按任何按鈕就會出現新方案
    click("重新開始"); seen("目前一切正常"); click("去程取消"); seen("請選一個方案"); simulate("全部賣完"); seen("都賣完了")
    click("改搭"); seen("系統會自動持續查詢"); check("no-option"); simulate("有人退票"); seen("剛剛出現新的替代方案")
    ctx.close()
    print(name, "通過" if not bad and not errs else "有問題", *bad, *errs, sep="\n  " if bad or errs else " ")
    return not bad and not errs


def login(b, base, out):
    """正式模式：Email 登入 → 匯入行程 → 用通知信連結進入。需要另一個 DEMO_MODE=0 的服務與收信夾。"""
    import re
    import time
    import urllib.request
    pg, errs = b.new_page(viewport={"width": 390, "height": 844}), []
    pg.set_default_timeout(9000)
    pg.on("pageerror", lambda e: errs.append(str(e)))
    mails = lambda: urllib.request.build_opener(urllib.request.ProxyHandler({})).open("http://127.0.0.1:8026/").read().decode()
    pg.goto(base); pg.wait_for_selector("text=不需要密碼")
    assert not pg.is_visible("text=模擬"), "正式模式不該出現展示功能"
    addr = f"ui{int(time.time())}@example.com"
    pg.fill("input[type=email]", addr); pg.keyboard.press("Enter"); pg.wait_for_selector("text=驗證碼已寄到")
    if out:
        pg.screenshot(path=f"{out}/live-login.png")
    pg.fill("input[inputmode=numeric]", re.findall(r"驗證碼是 (\d{6})", mails())[-1]); pg.keyboard.press("Enter")
    pg.wait_for_selector("text=還沒有行程"); pg.click("button:has-text('加入訂單')"); pg.click("button:has-text('使用範例信件')")
    pg.wait_for_timeout(300); pg.click("button:has-text('整理成草稿')"); pg.click("button:has-text('建立行程')"); pg.wait_for_selector("text=行程已建立"); pg.click("button:has-text('處理')"); pg.wait_for_selector("text=沒有資料來源")
    if out:
        pg.screenshot(path=f"{out}/live-home.png")
    # 關掉網頁 → 航空公司送來取消事件 → 收到一封信 → 點信中連結直接看到這件事
    import datetime as dt
    import hashlib
    import hmac
    import json
    import os
    fid = pg.evaluate("""async () => (await (await fetch('/api/me', {headers: {Authorization: 'Bearer ' + localStorage.getItem('triprescue.token')}})).json()).trip.bookings[0].flight_ids[0]""")
    pg.close()
    raw = json.dumps({"event_id": f"ui-{time.time()}", "flight_id": fid, "status": "cancelled", "observed_at": dt.datetime.now(dt.UTC).isoformat()}).encode()
    sig = hmac.new(os.environ["LIVE_APP_SECRET"].encode(), raw, hashlib.sha256).hexdigest()
    t0 = time.time()
    urllib.request.build_opener(urllib.request.ProxyHandler({})).open(urllib.request.Request(f"{base}/api/events/flight", raw, {"x-signature": sig}))
    mine = lambda: [m for m in mails().split("=====") if addr in m and "/#case=" in m]
    while not mine() and time.time() - t0 < 30:
        time.sleep(.1)
    took = time.time() - t0
    time.sleep(2)
    assert len(mine()) == 1, f"應該剛好一封，收到 {len(mine())} 封"
    pg = b.new_context(viewport={"width": 390, "height": 844}).new_page()           # 全新的瀏覽器，沒有登入過
    pg.goto(re.search(r"http\S+#case=\S+", mine()[0])[0]); pg.wait_for_selector("text=目前沒有可行的替代方案")
    assert "#" not in pg.url, "登入資訊留在網址列"
    print(f"事件送出到收到通知信：{took:.1f} 秒")
    print("正式模式登入", "通過" if not errs else errs)
    return not errs


if __name__ == "__main__":
    base, out = sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None
    with sync_playwright() as p:
        br = p.chromium.launch()
        ok = [walk(br, base, out, *a) for a in (("light", 1280, 900), ("dark", 1280, 900), ("light", 390, 844), ("dark", 390, 844), ("light", 320, 640), ("light", 390, 844, 1.6))]
        if len(sys.argv) > 3:
            ok.append(login(br, sys.argv[3], out))
    sys.exit(not all(ok))
