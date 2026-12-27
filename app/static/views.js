// 所有畫面片段。只讀狀態、回傳節點，不直接呼叫後端。
import { S, act, begin, closeSheet, confirmPick, draw, inject, openSheet, option, removeContact, replan, restart, sendCode, sendEvent, set, settle, openChat, signOutEverywhere, startLine, startMcp, switchCase, verifyCode } from "./app.js";
import { ticket, tile } from "./cards.js";
import { chatView } from "./chat.js";
import { el, icon } from "./dom.js";
import { btn, copyButton, day, disclose, hm, money, notice, port, row, title } from "./kit.js";
import { editView, importView, openImport, ordersView } from "./orders.js";

// ---------- 文字格式 ----------
const span = (m) => [m >= 60 && `${Math.floor(m / 60)} 小時`, m % 60 && `${m % 60} 分`].filter(Boolean).join(" ");
const late = (m) => (m === 0 ? "準時抵達" : m < 0 ? `早到 ${span(-m)}` : `晚到 ${span(m)}`);


const tool = (key, ic, text, onclick, more = {}) => el("button", { type: "button", class: "tool", "data-key": key, disabled: S.busy, onclick, ...more }, icon(ic), el("span", {}, text));
export const tools = () => [
  S.view !== "login" && S.trip && tool("notify", "bell", "通知", openSheet("notify")),
  S.cfg.demo && ["awaiting_choice", "no_option"].includes(S.case?.status) && S.view !== "import" && !S.edit && tool("sim", "bolt", "模擬狀況", openSheet("sim")),
  S.cfg.demo && tool("restart", "refresh", "重新開始", restart, { disabled: false }),
];

const TABS = [["act", "home", "處理"], ["trip", "route", "行程"], ["orders", "activity", "訂單"], ["chat", "chat", "助理"]];
export const tabs = () => TABS.map(([k, ic, t]) => {
  const n = k === "trip" ? option()?.plan.changes.length : 0;
  return el("button", { type: "button", class: `tab-${k}`, "aria-pressed": String(S.tab === k), onclick: k === "chat" ? act(openChat) : set({ tab: k, error: "", info: "" }) },
    el("span", { class: "tab-icon" }, icon(ic), n > 0 && el("span", { class: "pip num", "aria-hidden": "true" }, String(n))), el("span", {}, t, n > 0 && el("span", { class: "visually-hidden" }, `，${n} 項變動`)));
});

// ---------- 行程時間軸 ----------
const LIVE = ["planning", "awaiting_choice", "no_option", "failed", "expired", "superseded"];

function stopRow(b, x, o) {
  const c = S.case, done = c?.status === "done";
  let kind = "", state = b.kind === "hotel" ? "入住" : `到 ${hm(b.end)}`;
  if (x) {
    const fee = x.fee ? `，多付 ${money(x.fee)}` : "";
    const start = x.new_start, moved = start && start !== x.old_start;
    [kind, state] = {
      replace: ["source", o.own ? (moved ? "續搭，時間延後" : "續搭") : `改搭這班${fee}`],
      swap: ["moved", `改走另一個機場的接駁${fee}`],
      shift: ["moved", (b.kind === "transfer" ? "改搭較晚班次" : done ? "已延後，待店家確認" : "延後，待店家同意") + (x.fee ? `，改期費 ${money(x.fee)}` : "")],
      drop: ["lost", `放棄${b.cost ? ` ${money(b.cost)}` : ""}`],
    }[x.action];
  } else if (c && !o && LIVE.includes(c.status)) {
    if (b.flight_ids.includes(c.flight_id)) [kind, state] = ["broken", "航班異動"];
    else if (c.impact?.at_risk.includes(b.id)) [kind, state] = ["risk", "可能受影響"];
  }
  if (!x && S.open.some((k) => k.id !== c?.id && b.flight_ids.includes(k.flight_id))) [kind, state] = ["broken", "這班也有異動"];
  const now = x?.new_start || b.start, moved = now !== b.start;
  return el("li", { class: `stop ${kind}`, "data-key": b.id },
    el("div", { class: "when num" }, el("span", { class: "now" }, hm(now)),
      moved && now.slice(0, 10) !== b.start.slice(0, 10) && el("small", {}, day(now)),
      moved && el("s", {}, el("span", { class: "visually-hidden" }, "原訂 "), hm(b.start))),
    el("div", { class: "node" }, icon(b.kind)),
    el("div", { class: "what" }, el("p", { class: "title" }, x?.new_title || b.title), el("p", { class: "state" }, state)));
}

export function tripView() {
  if (!S.trip) return [];
  const o = option(), ch = Object.fromEntries((o?.plan.changes || []).map((x) => [x.booking_id, x])), bs = S.trip.bookings;
  const days = [...new Set(bs.map((b) => b.start.slice(0, 10)))];
  return [
    ...days.map((d) => el("div", { class: "day", "data-key": d }, el("h3", {}, day(d)),
      el("ol", { class: "group" }, bs.filter((b) => b.start.startsWith(d)).map((b) => stopRow(b, ch[b.id], o))))),
  ];
}

// ---------- 方案 ----------
const since = () => (Date.now() - (S.case.at || Date.now())) / 1000;
/** AI 重排後不再推薦的方案，只有正被選著時才留在畫面上。 */
const shown = (c) => c.options.filter((o) => !o.hidden || o.id === S.pick);

function freshness(o) {
  const v = o.plan.itinerary.legs.map((x) => S.case.live[x.id]).filter(Boolean);
  if (!v.length || v.some((x) => x.age_s == null)) return "票價尚未確認";
  const m = Math.floor((Math.max(...v.map((x) => x.age_s)) + since()) / 60);
  return m < 1 ? "" : `票價為 ${m} 分鐘前的資料`;
}

function optionCard(o) {
  const p = o.plan, legs = p.itinerary.legs, on = S.pick === o.id;
  const route = [legs[0].origin, ...legs.map((x) => x.dest)].map(port).join(" → ");
  const total = p.extra_cost + p.lost_value;
  return el("label", { class: "opt", "data-key": o.id },
    el("input", { type: "radio", name: "option", value: o.id, checked: on, onchange: () => { S.pick = o.id; draw(); } }),
    el("span", { class: "mark" }, icon("check")),
    el("span", { class: "opt-main" },
      el("span", { class: "opt-top" },
        el("span", { class: "times num" }, hm(o.dep), el("span", { class: "arrow" }, " → "), hm(o.arr), o.dep.slice(0, 10) !== o.arr.slice(0, 10) && el("small", { class: "small" }, " 隔天")),
        el("span", { class: `loss num${total ? "" : " none"}` }, total ? `損失 ${money(total)}` : "沒有損失")),
      el("span", { class: "small" }, `${o.own ? "續搭原班機 " : ""}${o.code}，${route}${legs.length > 1 ? "，轉機一次" : ""}`),
      el("span", { class: "small secondary num" }, [late(p.delay_min), `多付 ${money(p.extra_cost)}`, `放棄 ${money(p.lost_value)}`].flatMap((t, i, a) => [el("span", { class: "keep" }, i < a.length - 1 ? `${t}，` : t), el("wbr")])),
      o.label !== "備選" && el("span", { class: "badges" }, o.label.split("・").map((t) => el("span", { class: "badge" }, t))),
      p.warnings.length > 0 && el("ul", { class: "warnings" }, p.warnings.map((w) => el("li", {}, icon("warn"), w)))));
}

const confirmText = () => { const o = option(); return o?.own ? "續搭原班機" : `改搭 ${o?.code || ""}`; };

export function bar() {
  const o = option();
  if (S.view === "import" || S.edit || !["act", "trip"].includes(S.tab) || S.case?.status !== "awaiting_choice" || !o) return [];
  return [el("div", { class: "small num" }, el("strong", {}, `${hm(o.dep)} → ${hm(o.arr)}`), el("span", { class: "secondary" }, `多付 ${money(o.plan.extra_cost)}`)),
    btn(confirmText(), confirmPick, "prominent")];
}

function howItWorks(c) {
  if (!c.planner) return null;
  const calls = (c.trace || []).flatMap((t) => t.tools), sims = calls.filter((x) => x.name === "simulate_plan"), errs = calls.filter((x) => x.error);
  const skipped = Object.entries(c.excluded || {});
  const by = `由${c.planner !== "agent" ? "規則引擎" : S.cfg.ai ? " AI " : "模擬模型"}排序`, reason = option()?.reason;
  return disclose("how", "推薦依據", el("p", { class: "small" }, reason ? `${by}：${reason}` : by),
    sims.length > 0 && el("ol", { class: "steps" }, sims.map((x) => el("li", {}, el("span", {}, x.arg || "航程"), el("span", { class: "secondary" }, x.result)))),
    errs.length > 0 && el("ol", { class: "steps" }, errs.map((x) => el("li", { class: "err" }, x.result))),
    skipped.length > 0 && el("p", { class: "small secondary" }, `未列入：${skipped.map(([k, v]) => `${k} ${v} 個`).join("、")}。`));
}

// ---------- 模擬狀況（展示用） ----------
const simulate = (fn) => { const run = act(fn); return () => { closeSheet(); run(); }; };

export const sheetView = () => (S.sheet === "notify" ? notifySheet() : simSheet());

function simSheet() {
  const o = option(), id = S.case?.impact?.broken, booked = o && !o.own;
  return [el("div", { class: "sheet" },
    el("div", { class: "sheet-head" }, el("h2", { id: "sheet-title" }, "模擬狀況"), btn("關閉", closeSheet, "plain")),
    booked && el("div", { class: "stack" }, el("p", { class: "group-title" }, `你選的 ${o.code}`), el("div", { class: "group" },
      row("賣完了", null, simulate(() => inject("sellout", "這班已賣完。"))),
      row("漲價了", null, simulate(() => inject("price", "這班每人漲了 NT$1,500。"))))),
    S.case?.status === "no_option" ? el("div", { class: "stack" }, el("p", { class: "group-title" }, "座位"), el("div", { class: "group" },
      row("有人退票", null, simulate(() => inject("seats", "有人退票，空出座位了。")))))
      : el("div", { class: "stack" }, el("p", { class: "group-title" }, "所有航班"), el("div", { class: "group" },
        row("替代航班全部賣完", null, simulate(() => inject("sellout_all", "所有替代航班都賣完了。"))))),
    S.case?.status === "awaiting_choice" && el("div", { class: "stack" }, el("p", { class: "group-title" }, "資料來源"), el("div", { class: "group" },
      S.down ? row("恢復連線", null, simulate(async () => { await inject("up", "資料來源恢復連線了。"); S.down = false; }))
        : row("中斷連線", null, simulate(async () => { await inject("down", "資料來源斷線，目前是 20 分鐘前的資料。"); S.down = true; })))),
    id && el("div", { class: "stack" }, el("p", { class: "group-title" }, "航班通知"), el("div", { class: "group" },
      row("晚到的舊通知", null, simulate(() => sendEvent({ booking_id: id, status: "delayed", delay_min: 60, minutes_ago: 120 }))),
      row("TDX 說照常起飛", null, simulate(() => sendEvent({ booking_id: id, status: "scheduled", source: "tdx" }))),
      row("航空公司恢復航班", null, simulate(() => sendEvent({ booking_id: id, status: "scheduled" }))))))];
}

// ---------- 通知與登入 ----------
const SENT = { queued: "寄送中", sent: "已寄出", simulated: "展示模式，沒有真的寄出", failed: "寄送失敗" };

function mailForm(purpose) {
  const f = S.mailFlow, enter = (fn) => (e) => { e.preventDefault?.(); fn(); };
  const send = act(async () => { if (!/^\S+@\S+\.\S+$/.test(f.email.trim())) throw Error("請輸入完整的 Email，例如 name@example.com"); await sendCode(purpose); });
  const check = act(async () => { if (!/^\d{6}$/.test(f.code.trim())) throw Error("驗證碼是六位數字"); await verifyCode(); });
  if (!f.id) return el("form", { class: "group pad", "data-key": "mail-1", onsubmit: enter(send) },
    el("label", { class: "stackd" }, "Email", el("input", { class: "field", type: "email", autocomplete: "email", placeholder: "name@example.com", value: f.email, oninput: (e) => { f.email = e.target.value; } })),
    el("div", {}, btn("寄送驗證碼", send, purpose === "login" ? "prominent" : "tinted")));
  return el("form", { class: "group pad", "data-key": "mail-2", onsubmit: enter(check) },
    el("p", { class: "small secondary" }, f.demo ? `驗證碼是 ${f.demo}` : `驗證碼已寄到 ${f.email}`),
    el("label", { class: "stackd" }, "驗證碼", el("input", { class: "field num", inputmode: "numeric", autocomplete: "one-time-code", maxlength: "6", value: f.code, oninput: (e) => { f.code = e.target.value; } })),
    el("div", { class: "buttons" }, btn("確認", check, purpose === "login" ? "prominent" : "tinted"), btn("換一個 Email", () => { S.mailFlow = { email: "", code: "" }; draw(); }, "plain")));
}

function notifySheet() {
  const mail = S.contacts.find((c) => c.channel === "email"), line = S.contacts.some((c) => c.channel === "line");
  const linked = (name, detail, channel) => el("div", { class: "group" }, el("div", { class: "row" }, el("span", {}, name, el("small", {}, detail)), btn("移除", act(() => removeContact(channel)), "plain", { "aria-label": `移除 ${name}` })));
  return [el("div", { class: "sheet" },
    el("div", { class: "sheet-head" }, el("h2", { id: "sheet-title" }, "通知與連接"), btn("關閉", closeSheet, "plain", { disabled: false })),
    S.error && notice(S.error, "bad", "warn"),
    el("div", { class: "stack", "data-key": "email" }, el("p", { class: "group-title" }, "Email"), mail ? linked(mail.address, "已驗證", "email") : mailForm("email")),
    (line || S.cfg.line) && el("div", { class: "stack", "data-key": "line" }, el("p", { class: "group-title" }, "LINE"), line ? linked("LINE", "已綁定", "line")
      : S.lineCode ? el("div", { class: "group pad" }, el("p", {}, "加官方帳號 ", el("strong", {}, S.cfg.line), " 為好友，再把這組綁定碼傳給它：", el("strong", { class: "num" }, ` ${S.lineCode.code}`)), el("div", {}, btn("我傳好了", openSheet("notify"))))
          : el("div", { class: "group" }, row("綁定 LINE", null, act(startLine)))),
    el("div", { class: "stack", "data-key": "mcp" }, el("p", { class: "group-title" }, "AI 助理"),
      S.mcp ? el("div", { class: "group pad" }, el("p", { class: "num wrap" }, S.mcp.url),
        el("div", { class: "buttons" }, copyButton("複製網址", S.mcp.url, "plain"), copyButton("複製權杖", S.mcp.token, "plain")),
        el("p", { class: "small secondary" }, `唯讀，不能訂位，${S.mcp.days} 天後失效`))
        : el("div", { class: "group" }, row("連接 AI 助理", null, act(startMcp)))),
    S.notices.length > 0 && el("div", { class: "stack", "data-key": "log" }, el("p", { class: "group-title" }, "最近的通知"),
      el("div", { class: "group" }, S.notices.map((n) => el("div", { class: "row", "data-key": `n${n.id}` }, el("span", {}, n.title, el("small", {}, `${n.channel === "line" ? "LINE" : "Email"}，${SENT[n.status]}`)))))),
    el("div", { "data-key": "out" }, btn("登出所有裝置", signOutEverywhere, "plain")))];
}

const loginView = () => [el("div", { class: "stack", "data-key": "login" }, title("登入")), mailForm("login")];

/** 同一趟行程還有別的班機要處理。 */
function others() {
  const o = S.open.filter((c) => c.id !== S.case?.id);
  if (!o.length || S.view === "import") return null;
  const hint = { awaiting_choice: "已有替代方案，等你選擇", planning: "正在規劃", executing: "正在訂位", no_option: "還沒有替代方案", expired: "方案已過期", failed: "上次沒有訂成", needs_review: "要向航空公司確認" };
  return el("div", { class: "stack", "data-key": "others" }, el("p", { class: "group-title" }, `還有 ${o.length} 班飛機要處理`),
    el("div", { class: "group" }, o.map((c) => row(`${c.code}，${port(c.origin)} → ${port(c.dest)}`, hint[c.status], switchCase(c.id), true))));
}

// ---------- 主面板 ----------
function home() {
  const f = S.trip.bookings.filter((b) => b.flight_ids.length), out = f[0], back = f.length > 1 ? f.at(-1) : null;
  const next = f.find((b) => Date.parse(b.start) > Date.now()), pass = next && ticket(next);
  const add = el("div", { class: "tiles", "data-key": "own" }, tile("plus", "加入訂單", openImport, true), tile("chat", "行程助理", act(openChat), true));
  const head = el("div", { class: "stack", "data-key": "home" }, title("目前一切正常"));
  if (!S.cfg.demo) return [head,
    S.unwatched.length > 0 && notice(`${S.unwatched.length} 班飛機的出發機場沒有資料來源，無法自動監控。`, "warn", "warn"),
    !S.contacts.length && el("div", { "data-key": "ask" }, btn("設定通知", openSheet("notify"), "prominent")),
    pass, add];
  const ev = (b, status, delay_min = 0) => act(() => sendEvent({ booking_id: b.id, status, delay_min }));
  return [
    head,
    pass,
    add,
    out && el("div", { class: "stack", "data-key": "sims" }, el("p", { class: "group-title" }, "模擬意外"), el("div", { class: "tiles" },
      tile("cancel", "去程取消", ev(out, "cancelled")),
      tile("clock", "去程延誤 1 小時", ev(out, "delayed", 60)),
      tile("clock", "去程延誤 4 小時", ev(out, "delayed", 240)),
      back && tile("back", "回程取消", ev(back, "cancelled")))),
    S.view === "home" && S.cfg.ai && disclose("note", "旅行備註",
      el("textarea", { class: "field", "aria-label": "旅行備註", maxlength: "500", placeholder: "例如：同行有長輩，希望不要太晚到", oninput: (e) => { S.note = e.target.value; }, value: S.note }),
      el("div", {}, btn("套用", act(async () => { await begin(); S.info = "已套用備註。"; })))),
  ];
}

const ENDED = {
  no_option: ["目前沒有可行的替代方案", null, true],
  expired: ["這些方案已經過期", null, true],
  failed: ["沒有訂成，也沒有留下訂位", null, true],
  resolved: ["航班恢復正常", null, false],
  needs_review: ["請先向航空公司確認", "這班可能已經訂成功，請勿重複訂位。", false],
};

function message(m) {
  const b = copyButton("複製訊息", m.text);
  return el("div", { class: "draft", "data-key": `m-${m.to}` }, el("strong", {}, m.to), el("p", { class: "small" }, m.text), el("div", {}, b));
}

function caseView(c) {
  const busy = (t) => [el("div", { class: "group pad", "data-key": "busy" }, el("div", { class: "progress" }, el("span", { class: "spinner" }), title(t)))];
  if (c.status === "planning" || c.status === "superseded") return busy("正在重新安排行程");
  if (c.status === "executing") return busy("正在向航空公司訂位");
  if (c.status === "awaiting_choice") {
    const o = option();
    return [
      el("div", { class: "stack", "data-key": "ask" }, title(`${c.live[c.flight_id]?.code || "航班"} 有異動，請選一個方案`)),
      el("fieldset", { class: "options", "data-key": "options" }, el("legend", { class: "visually-hidden" }, "替代方案"), shown(c).map(optionCard)),
      el("div", { class: "stack", "data-key": "go" }, el("div", { class: "wide-only" }, btn(confirmText(), confirmPick, "prominent block")), o && !o.own && freshness(o) && el("p", { class: "footnote" }, freshness(o))),
    ];
  }
  if (c.status === "done") {
    const own = option()?.own;
    return [
      el("div", { class: "stack", "data-key": "done" }, title(own ? "行程已依新時間更新" : "機票已改好，行程已更新")),
      c.messages.length > 0 && el("div", { class: "stack", "data-key": "msgs" }, el("p", { class: "group-title" }, "請傳給店家確認"), el("div", { class: "group" }, c.messages.map(message))),
      el("div", { class: "stack", "data-key": "again" }, el("p", { class: "group-title" }, "模擬意外"), el("div", { class: "group" },
        row("這班又取消了", null, act(async () => { const id = c.impact.broken; S.trip = S.nextTrip || S.trip; await sendEvent({ booking_id: id, status: "cancelled" }); })))),
    ];
  }
  const [t, d, again] = ENDED[c.status];
  const m = Math.floor(((c.checked_age_s ?? 0) + since()) / 60);
  return [el("div", { class: "stack", "data-key": "ended" }, title(t), d && el("p", { class: "secondary" }, d)),
    c.status === "no_option" && el("div", { class: "group pad", "data-key": "watch" }, el("p", {}, "系統會自動持續查詢"), el("p", { class: "small secondary" },
      `上次查詢：${m < 1 ? "剛剛" : `${m} 分鐘前`}`), !S.contacts.length && el("div", {}, btn("設定通知", openSheet("notify")))),
    c.status === "needs_review" && el("div", { class: "group pad", "data-key": "settle" }, el("p", {}, `航空公司怎麼說？`),
      el("div", { class: "buttons" }, btn("已經訂成功", settle(true), "tinted"), btn("沒有訂成", settle(false), "plain"))),
    again && el("div", { "data-key": "retry" }, btn(c.status === "no_option" ? "現在就查" : "重新規劃", replan, c.status === "no_option" ? "tinted" : "prominent"))];
}

export function side() {
  const c = S.case, top = [
    !S.linked && c && notice("即時連線中斷，正在重新連線。畫面上的資料可能不是最新的。", "warn", "warn"),
    S.error && notice(S.error, "bad", "warn"), S.info && notice(S.info),
    c?.notice && S.view !== "import" && !S.edit && S.tab === "act" && c.status !== "done" && notice(c.notice, "warn", "warn")];
  if (S.view === "login") return [...top, ...loginView()];
  if (S.edit) return [...top, ...editView()];
  if (S.view === "import") return [...top, ...importView()];
  if (!S.trip && !S.cfg.demo && !S.busy) return [...top, el("div", { class: "stack" }, title("還沒有行程")), el("div", {}, btn("加入訂單", openImport, "prominent"))];
  if (!S.trip) return [...top, S.error ? el("div", {}, btn("再試一次", restart, "prominent")) : el("div", { class: "group pad" }, el("div", { class: "progress" }, el("span", { class: "spinner" }), el("p", {}, S.cfg.demo ? "正在準備示範行程" : "正在載入行程")))];
  if (S.tab === "orders") return [...top, ...ordersView()];
  if (S.tab === "chat") return [...top, ...chatView()];
  return [...top, ...(c ? [...caseView(c), others(), howItWorks(c)] : home())];
}
