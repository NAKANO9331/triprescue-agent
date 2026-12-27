// 訂單頁：依類別整理、檢查結果、匯入、手動加入與編輯。
import { S, act, draw, openTrip, parseMail, removeOrder, removeTrip, saveCalendar, saveDraft, saveEdit, set } from "./app.js";
import { el, icon } from "./dom.js";
import { btn, chip, copyButton, day, hm, money, port, title } from "./kit.js";

export const KINDS = [["flight", "機票"], ["hotel", "住宿"], ["train", "火車"], ["bus", "巴士"], ["transfer", "接送"], ["activity", "門票與活動"], ["meal", "餐廳"]];
const when = (s) => `${day(s)} ${hm(s)}`;
const range = (b) => `${when(b.start)} 到 ${b.start.slice(0, 10) === b.end.slice(0, 10) ? hm(b.end) : when(b.end)}`;
const today = (n) => new Date(Date.now() + n * 864e5 + 288e5).toISOString().slice(0, 10);

export const openImport = () => { Object.assign(S, { view: "import", draft: null, error: "", info: "", target: S.trip ? "current" : "new" }); draw(); };

/** 會刪除資料的動作，按第二下才執行。 */
const sure = (key, label, ask, fn) => (S.asking === key
  ? [btn(ask, act(fn), "danger"), btn("保留", set({ asking: null }), "plain")]
  : [btn(label, set({ asking: key }), "plain")]);

// ---------- 訂單清單 ----------
function checksView() {
  if (!S.checks.length) return el("div", { class: "notice good", "data-key": "ok" }, icon("check"), el("p", {}, "行程檢查沒有發現問題。"));
  return el("div", { class: "stack", "data-key": "checks" }, el("p", { class: "group-title" }, `行程檢查，${S.checks.length} 件事要留意`),
    el("div", { class: "group" }, S.checks.map((c) => el("div", { class: `row check-${c.level}`, "data-key": c.title + c.detail }, icon(c.level === "info" ? "info" : "warn"), el("span", {}, c.title, el("small", {}, c.detail))))));
}

function orderRow(b) {
  const map = b.place && `https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(b.place)}`;
  const facts = [["時間", range(b)], ["訂單編號", b.ref], ["座位", b.seat], ["路線", b.kind !== "flight" && b.origin && b.dest && `${b.origin} → ${b.dest}`],
    ["地點", map && el("a", { href: map, target: "_blank", rel: "noopener noreferrer" }, b.place)], ["訂購", b.vendor],
    ["金額", b.cost ? money(b.cost) + (b.price && b.currency !== "TWD" ? `（原價 ${b.currency} ${b.price.toLocaleString("en-US")}）` : "") : null], ["免費取消", b.cancel_by && `${when(b.cancel_by)} 前`]].filter(([, v]) => v);
  return el("details", { class: "order", "data-key": b.id },
    el("summary", {}, chip(b.kind), el("span", {}, b.title, el("small", { class: "num" }, `${when(b.start)}${b.ref ? `，${b.ref}` : ""}`)), (() => { const i = icon("chevron"); i.classList.add("chevron"); return i; })()),
    el("div", {}, el("dl", { class: "facts num" }, facts.flatMap(([k, v]) => [el("dt", {}, k), el("dd", {}, v)])),
      S.unwatched.includes(b.id) && el("p", { class: "footnote" }, "這個出發機場沒有資料來源，系統無法自動監控，請自行留意航空公司通知。"),
      el("div", { class: "buttons" }, b.ref && copyButton("複製編號", b.ref), btn("編輯", () => { S.edit = { where: "trip", data: fromBooking(b) }; S.error = S.info = ""; draw(); scrollTo(0, 0); }), sure(`o-${b.id}`, "移除", "確定移除", () => removeOrder(b.id)))));
}

export function ordersView() {
  const bs = S.trip.bookings, total = bs.reduce((n, b) => n + b.cost, 0);
  return [
    el("div", { class: "stack", "data-key": "orders" }, title("訂單"), el("p", { class: "secondary num" }, `${bs.length} 筆，共 ${money(total)}，${S.trip.party} 人平均每人 ${money(Math.round(total / S.trip.party))}`)),
    S.trips.length > 1 && el("label", { class: "stackd", "data-key": "which" }, "行程", el("select", { class: "field", onchange: (e) => { const id = +e.target.value; act(async () => { await openTrip(id); S.tab = "orders"; })(); } },
      S.trips.map((t) => el("option", { value: String(t.id), selected: t.id === S.trip.id }, `${t.title}，${day(t.start)}`)))),
    el("div", { class: "buttons", "data-key": "add" }, btn("加入訂單", openImport, "prominent"), btn("存成行事曆", act(saveCalendar))),
    checksView(),
    ...KINDS.map(([k, name]) => [name, bs.filter((b) => b.kind === k)]).filter(([, x]) => x.length).map(([name, x]) =>
      el("div", { class: "stack", "data-key": name }, el("p", { class: "group-title num" }, `${name}，${x.length} 筆`), el("div", { class: "group" }, x.map(orderRow)))),
    el("div", { class: "buttons", "data-key": "del" }, sure("trip", "刪除整趟行程", "確定刪除整趟行程", removeTrip)),
  ];
}

// ---------- 編輯 ----------
const blank = () => ({ kind: "hotel", title: "", start: `${S.trip ? S.trip.bookings[0].start.slice(0, 10) : today(7)}T15:00`, end: "", cost: 0, priority: 3, flex: 0, issues: [] });
const fromBooking = (b) => ({ ...Object.fromEntries(["id", "kind", "title", "origin", "dest", "ref", "vendor", "seat", "place", "price", "currency", "cost", "priority", "zone"].map((k) => [k, b[k]])),
  flight_code: b.kind === "flight" ? b.title.split(/ (?=[^ ]+ → )/)[0] : null, start: b.start.slice(0, 16), end: b.end.slice(0, 16), cancel_by: b.cancel_by?.slice(0, 16) ?? null,
  flex: b.latest_start ? Math.max(0, (Date.parse(b.latest_start) - Date.parse(b.start)) / 36e5) : 0, issues: [] });
export const addByHand = (where) => () => { S.edit = { where, data: blank() }; if (where === "draft" && !S.draft) S.draft = { bookings: [], rejected: [] }; S.error = S.info = ""; draw(); };

export function editView() {
  const d = S.edit.data, fly = d.kind === "flight", ride = ["train", "bus", "transfer"].includes(d.kind);
  const input = (label, key, more = {}, map = (v) => v || null) => el("label", { class: "stackd", "data-key": key }, label,
    el("input", { class: "field", value: d[key] ?? "", oninput: (e) => { d[key] = map(e.target.value); }, ...more }));
  const save = act(async () => {
    if (!d.start || !d.end) throw Error("請填寫開始和結束時間");
    if (fly && !(d.flight_code && /^[A-Z]{3}$/.test(d.origin || "") && /^[A-Z]{3}$/.test(d.dest || ""))) throw Error("請填寫航班編號，以及出發和抵達機場的三碼代號，例如 TPE");
    if (fly) d.title = d.flight_code; else if (!d.title?.trim()) throw Error("請填寫名稱");
    await saveEdit();
  });
  const up = (v) => v.toUpperCase().trim() || null, num = { type: "number", inputmode: "numeric", min: "0" };
  return [el("div", { class: "stack", "data-key": "edit" }, title(d.id || d.key ? "編輯訂單" : "手動加入訂單"), el("p", { class: "secondary" }, "時間請填當地時間。")),
    el("form", { class: "group pad", "data-key": "form", onsubmit: (e) => { e.preventDefault(); save(); } },
      el("label", { class: "stackd", "data-key": "kind" }, "類別", el("select", { class: "field", disabled: !!d.id, onchange: (e) => { d.kind = e.target.value; draw(); } }, KINDS.map(([k, t]) => el("option", { value: k, selected: k === d.kind }, t)))),
      fly ? input("航班編號", "flight_code", { placeholder: "BR 198", autocapitalize: "characters" }, up) : input("名稱", "title", { maxlength: "100", placeholder: d.kind === "hotel" ? "飯店名稱" : "" }),
      (fly || ride) && el("div", { class: "pair", "data-key": "route" }, input(fly ? "出發機場三碼" : "出發站", "origin", fly ? { placeholder: "TPE", maxlength: "3" } : {}, fly ? up : undefined), input(fly ? "抵達機場三碼" : "抵達站", "dest", fly ? { placeholder: "NRT", maxlength: "3" } : {}, fly ? up : undefined)),
      el("div", { class: "pair roomy", "data-key": "time" }, input(d.kind === "hotel" ? "入住" : fly || ride ? "出發" : "開始", "start", { type: "datetime-local", class: "field num" }), input(d.kind === "hotel" ? "退房" : fly || ride ? "抵達" : "結束", "end", { type: "datetime-local", class: "field num" })),
      el("div", { class: "pair", "data-key": "ref" }, input("訂單編號（選填）", "ref", { maxlength: "40" }), input("座位（選填）", "seat", { maxlength: "60" })),
      !fly && input("地點（選填）", "place", { maxlength: "200" }),
      el("div", { class: "pair roomy", "data-key": "money" }, input("金額，台幣全體合計", "cost", { ...num, class: "field num" }, (v) => Math.max(0, Math.round(+v) || 0)), input("免費取消期限（選填）", "cancel_by", { type: "datetime-local", class: "field num" })),
      !fly && flexible(d),
      el("div", { class: "buttons", "data-key": "ok" }, btn("儲存", save, "prominent"), btn("取消", () => { S.edit = null; S.error = ""; if (S.draft && !S.draft.bookings.length && !S.draft.rejected.length) S.draft = null; draw(); }, "plain")))];
}

const flexible = (b) => el("div", { class: "pair", "data-key": "flex" },
  el("label", { class: "stackd" }, "最多可延後（小時）", el("input", { class: "field num", type: "number", inputmode: "decimal", min: "0", max: "72", step: "0.5", value: String(b.flex), oninput: (e) => { b.flex = Math.min(72, Math.max(0, +e.target.value || 0)); } })),
  el("label", { class: "stackd" }, "重要程度", el("select", { class: "field", onchange: (e) => { b.priority = +e.target.value; } },
    [[1, "可以放棄"], [3, "普通"], [5, "一定要保住"]].map(([v, t]) => el("option", { value: String(v), selected: v === b.priority }, t)))));

// ---------- 匯入 ----------
const sample = () => {
  const a = S.trip ? S.trip.bookings[0].start.slice(0, 10) : today(7), d = (n) => new Date(Date.parse(a) + n * 864e5).toISOString().slice(0, 10);
  return S.trip ? `新幹線 指定席
訂單編號 JR-5512
${d(2)} 06:30 - 07:20
上野 → 宇都宮
座位：3車 1A、1B
總計 ¥9,480

餃子館 訂位確認
訂位編號 GZ-2041
${d(2)} 07:40，4 位
地址：宇都宮市（虛構地址）` : `長榮航空 電子機票
訂位代號 QX7RT2
BR 132 ${a} 08:35 桃園 TPE → ${a} 12:05 大阪 KIX
BR 131 ${d(3)} 18:30 大阪 KIX → ${d(3)} 20:40 桃園 TPE
合計 NT$22,400

特急列車 指定席
訂單編號 HK-30417
${a} 13:44 - 15:00
關西機場 → 京都
座位：4車 7D
總計 ¥3,440

飯店：京都 竹林旅宿
確認碼 KYT88213
入住 ${a} 16:00
退房 ${d(3)} 10:00
總計 ¥54,000
${d(-3)} 前可免費取消

水族館 電子門票
訂單編號 TK20270306
使用日期 ${d(1)}
NT$1,360`;
};
const ACCEPT = ".pdf,.eml,.ics,.txt,.html,.htm,application/pdf,message/rfc822,text/calendar,text/plain,text/html";
const take = (files) => { S.files = [...S.files, ...files].slice(0, 10); draw(); };

function draftRow(b) {
  const fly = b.kind === "flight";
  return el("div", { class: "draft", "data-key": b.key },
    el("div", { class: "draft-head" }, el("div", {}, el("strong", {}, fly ? `${b.flight_code || "航班"}，${port(b.origin || "？")} → ${port(b.dest || "？")}` : b.title),
      el("p", { class: "small secondary num" }, [KINDS.find(([k]) => k === b.kind)[1], b.end ? range(b) : when(b.start), b.ref && `編號 ${b.ref}`, b.seat && `座位 ${b.seat}`, b.cost && money(b.cost)].filter(Boolean).join("，"))),
    el("div", { class: "acts" }, btn("編輯", () => { S.edit = { where: "draft", data: { ...b } }; draw(); scrollTo(0, 0); }, "plain", { "aria-label": `編輯 ${b.title}` }),
      btn("移除", () => { S.draft.bookings = S.draft.bookings.filter((x) => x !== b); draw(); }, "plain", { "aria-label": `移除 ${b.title}` }))),
    b.issues.length > 0 && el("ul", { class: "warnings" }, b.issues.map((x) => el("li", {}, icon("warn"), x))));
}

export function importView() {
  const back = btn("取消", () => { Object.assign(S, { view: "mine", draft: null, files: [], error: "" }); draw(); }, "plain");
  if (!S.draft) return [el("div", { class: "stack", "data-key": "paste" }, title("加入訂單"),
    el("p", { class: "secondary", id: "mail-hint" }, "機票、火車、巴士、住宿、門票、餐廳都可以。檔案只用來讀取，不會保存。請先遮住信用卡號和護照號碼。")),
  el("label", { class: "drop", "data-key": "drop", ondragover: (e) => e.preventDefault(), ondrop: (e) => { e.preventDefault(); take(e.dataTransfer.files); } },
    el("input", { type: "file", multiple: true, accept: ACCEPT, class: "visually-hidden", onchange: (e) => { take(e.target.files); e.target.value = ""; } }),
    el("strong", {}, "選擇檔案，或拖曳到這裡"), el("span", { class: "small secondary" }, "PDF、電子郵件（.eml）、行事曆（.ics）、文字檔，每個 5 MB 以內")),
  S.files.length > 0 && el("div", { class: "group", "data-key": "files" }, S.files.map((f, i) => el("div", { class: "row", "data-key": `${f.name}-${i}` }, el("span", {}, f.name), btn("移除", () => { S.files = S.files.filter((x) => x !== f); draw(); }, "plain", { "aria-label": `移除 ${f.name}` })))),
  el("label", { class: "stackd", "data-key": "mail" }, "或貼上訂位確認信，多封之間空一行", el("textarea", { class: "field tall", "aria-label": "訂位確認信內容", "aria-describedby": "mail-hint", oninput: (e) => { S.mail = e.target.value; }, value: S.mail })),
  el("div", { class: "buttons", "data-key": "paste-b" }, btn("整理成草稿", act(async () => { if (!S.mail.trim() && !S.files.length) throw Error("請先選擇檔案或貼上信件，也可以使用範例"); await parseMail(); }), "prominent"),
    btn("使用範例信件", () => { S.mail = sample(); draw(); }), btn("手動加入", addByHand("draft")), back),
  !S.cfg.ai && el("p", { class: "footnote", "data-key": "mode" }, "目前沒有接上真正的 AI，使用固定規則解析。格式特殊的信件可能讀不出來，可以改用手動加入。")];

  const d = S.draft, n = d.bookings.length, fresh = S.target === "new" || !S.trip;
  return [el("div", { class: "stack", "data-key": "confirm" }, title(n ? `請確認這 ${n} 筆訂單` : "沒有整理出任何訂單"),
    el("p", { class: "secondary" }, n ? "確認時間和編號正確，再加入行程。有問題的可以直接編輯。" : "請確認內容有寫出日期和時間，或改用手動加入。")),
  d.rejected.length > 0 && el("div", { class: "notice warn", "data-key": "rejected" }, icon("warn"), el("div", {}, el("p", {}, "這些沒有採用："), el("ul", {}, d.rejected.map((x) => el("li", {}, x))))),
  n > 0 && el("div", { class: "group", "data-key": "drafts" }, d.bookings.map(draftRow)),
  n > 0 && el("div", { class: "group pad", "data-key": "party" },
    S.trip && el("label", { class: "stackd", "data-key": "target" }, "加到哪趟行程", el("select", { class: "field", onchange: (e) => { S.target = e.target.value; draw(); } }, [["current", `目前的「${S.trip.title}」`], ["new", "建立新的行程"]].map(([v, t]) => el("option", { value: v, selected: v === S.target }, t)))),
    fresh && [el("label", { class: "stackd", "data-key": "name" }, "行程名稱", el("input", { class: "field", maxlength: "60", placeholder: "我的行程", value: S.tripName, oninput: (e) => { S.tripName = e.target.value; } })),
      el("label", { class: "stackd", "data-key": "n" }, "同行人數", el("input", { class: "field num", type: "number", inputmode: "numeric", min: "1", max: "9", value: String(S.party), oninput: (e) => { S.party = Math.min(9, Math.max(1, Math.round(+e.target.value) || 1)); } })),
      el("label", { class: "stackd", "data-key": "max" }, "班機出狀況時，全體最多願意加價（NT$）", el("input", { class: "field num", type: "number", inputmode: "numeric", min: "0", step: "500", value: String(S.prefs.max_extra_cost), oninput: (e) => { S.prefs.max_extra_cost = Math.max(0, Math.round(+e.target.value) || 0); } })),
      el("label", { class: "check", "data-key": "bag" }, el("input", { type: "checkbox", checked: S.prefs.needs_checked_bag, onchange: (e) => { S.prefs.needs_checked_bag = e.target.checked; } }), "需要託運行李")]),
  el("div", { class: "buttons", "data-key": "confirm-b" }, n > 0 && btn(fresh ? "建立行程" : "加入行程", act(saveDraft), "prominent"), btn("手動加入", addByHand("draft")), btn("重新選擇", set({ draft: null, error: "" }), "plain"), back)];
}
