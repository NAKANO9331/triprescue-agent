import { api, converse, download, hasToken, setToken, stream, upload } from "./api.js";
import { el, icon, patch } from "./dom.js";
import { heroView } from "./cards.js";
import { bar, side, tools, tabs, tripView, sheetView } from "./views.js";

const $ = (s) => document.querySelector(s);
export const S = {
  view: "home", tab: "act", note: "", mail: "", files: [], party: 2, tripName: "", target: "current", edit: null, asking: null, busy: false, linked: true,
  error: "", info: "", trip: null, case: null, pick: null, draft: null, down: false,
  cfg: { demo: true, ai: false, email: false, line: null }, open: [], trips: [], checks: [], unwatched: [], chat: { messages: [], text: "", steps: null }, latest: null, contacts: [], notices: [], sheet: "sim",
  prefs: { max_extra_cost: 20000, needs_checked_bag: false }, mailFlow: { email: "", code: "" }, lineCode: null, mcp: null,
};

export const option = () => S.case?.options?.find((o) => o.id === (S.case.chosen || S.pick));

// ---------- 畫面 ----------
let phase = "", lastPick = null;

export function draw() {
  const hadFocus = document.activeElement !== document.body;
  const full = S.view === "import" || !!S.edit;            // 匯入與編輯會佔滿處理區
  document.body.dataset.tab = full ? "act" : S.tab;
  document.body.classList.toggle("has-case", !!S.case);
  const h = full && innerWidth < 860 ? [] : heroView();
  $("#hero").hidden = !h.length;
  patch($("#hero"), h);
  patch($("#tools"), tools());
  patch($("#tabs"), tabs());
  $("#tabs").hidden = full || !S.trip;
  document.body.classList.toggle("has-tabs", !$("#tabs").hidden);
  patch($("#trip"), tripView());
  patch($("#side"), side());
  const b = bar();
  $("#bar").hidden = !b.length;
  document.body.classList.toggle("has-bar", !!b.length);
  patch($("#bar"), b);
  if ($("#sheet").open) patch($("#sheet"), sheetView());

  const now = `${S.view}/${S.tab}/${!!S.edit}/${S.case?.id}/${S.case?.status}/${S.case?.round}/${!!S.draft}`;
  if (now !== phase) {                              // 只在階段改變時播報，不會整塊重唸
    phase = now;
    $("#live").textContent = $("#side h2")?.textContent || "";
  }
  if (hadFocus && document.activeElement === document.body && !$("#sheet").open) $("#side h2")?.focus({ preventScroll: true });
  if (option()?.id !== lastPick) { lastPick = option()?.id; if (lastPick) ripple(); }
}

function ripple() {                                 // 變動由上往下依序落定，表達「一件事牽動下一件」
  if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  document.querySelectorAll("#trip .stop.source, #trip .stop.moved, #trip .stop.lost").forEach((row, i) =>
    row.querySelectorAll(".when, .state").forEach((n) =>
      n.animate([{ opacity: 0, transform: "translateY(-6px)" }, { opacity: 1, transform: "none" }],
        { duration: 280, delay: i * 45, easing: "cubic-bezier(.32,.72,0,1)", fill: "backwards" })));
}

export const act = (fn) => async () => {
  if (S.busy) return;
  Object.assign(S, { busy: true, error: "", info: "" });
  draw();
  try { await fn(); } catch (e) {
    S.error = `${e.message}。`;
    if (e.status === 401) signOut();
  }
  if (S.error || S.info) {                          // 結果要立刻看得到：重抓現況、切回處理頁、捲到訊息處並播報
    if (S.case?.status === "awaiting_choice") await refresh().catch(() => {});
    if (S.tab === "trip") S.tab = "act";
  }
  S.busy = false;
  draw();
  if (S.error || S.info) { scrollTo({ top: 0 }); $("#live").textContent = S.error || S.info; }
};

export const set = (patchState) => () => { Object.assign(S, patchState); draw(); };
export const openSheet = (which) => async () => {
  S.sheet = which;
  patch($("#sheet"), sheetView());
  $("#sheet").showModal();
  if (which === "notify") { await loadMe(S.case?.id).catch(() => {}); draw(); }
};
export const closeSheet = () => $("#sheet").close();
$("#sheet").onclick = (e) => { if (e.target === e.currentTarget) closeSheet(); };

// ---------- 動作 ----------
let stop = () => {};

const seen = (c) => Object.assign(c, { at: Date.now() });      // 伺服器只在有變動時推送，經過的時間由這裡自己算
setInterval(() => { if (["awaiting_choice", "no_option"].includes(S.case?.status) && !document.hidden) draw(); }, 30000);

async function loadMe(caseId) {
  const me = await api("GET", `/api/me${caseId ? `?case=${caseId}` : S.trip ? `?trip=${S.trip.id}` : ""}`);
  Object.assign(S, { trips: me.trips, checks: me.checks || [], unwatched: me.unwatched || [], open: me.open_cases, latest: me.latest_case, contacts: me.contacts, notices: me.notifications });
  return me;
}

function attach(me) {
  if (S.case?.id === me.case.id && S.case.status !== "superseded") { S.case = seen(me.case); return; }
  Object.assign(S, { trip: me.trip, case: seen(me.case), pick: me.case.options?.[0]?.id ?? null });
  stop();
  stop = stream(me.case.id, receive, (ok) => { if (S.linked !== ok) { S.linked = ok; draw(); } });
}

/** 換成另一個還沒處理的案件；行程一定要一起換成最新版。 */
export const switchCase = (id) => act(async () => { S.nextTrip = null; attach(await loadMe(id)); S.tab = "act"; });

export async function begin() {
  stop();
  const d = await api("POST", "/api/demo/start", { note: S.note });
  setToken(d.token);
  Object.assign(S, { trip: null, edit: null, files: [], chat: { messages: [], text: "", steps: null }, case: null, pick: null, down: false, view: "home", draft: null, tab: "act", nextTrip: null });
  S.trip = (await loadMe()).trip;
}

function signOut() {
  stop();
  setToken(null);
  Object.assign(S, { case: null, trip: null, trips: [], checks: [], edit: null, chat: { messages: [], text: "", steps: null }, open: [], contacts: [], notices: [], mailFlow: { email: "", code: "" }, lineCode: null, mcp: null, view: S.cfg.demo ? "home" : "login" });
}
export const signOutEverywhere = act(async () => { await api("POST", "/api/logout-everywhere"); $("#sheet").close(); signOut(); if (S.cfg.demo) await begin(); });

async function follow(from) {
  for (let i = 0; i < 40; i++) {
    const me = await loadMe();
    if (me.latest_case && me.latest_case !== from) { attach(await loadMe(me.latest_case)); return; }
    await new Promise((ok) => setTimeout(ok, 250));
  }
  throw Error("等不到重新規劃的結果，背景服務可能沒有啟動");
}

const OUTCOME = {
  stale: "系統忽略了這則通知，因為它比已知的狀態還舊。",
  no_change: "這則通知和目前的狀態相同，不需要處理。",
  future: "系統拒絕了這則通知，因為它的時間在未來。",
};

export async function sendEvent(body) {
  const from = S.latest;
  const { outcome } = await api("POST", "/api/demo/event", body);
  if (outcome === "applied") await follow(from);
  else S.info = OUTCOME[outcome] || "通知沒有造成變動。";
}

async function refresh() {                          // 不等下一次推送，避免畫面還寫著「剛剛確認過」
  const c = await api("GET", `/api/cases/${S.case.id}`);
  if (c.id === S.case?.id) S.case = seen(c);
}

async function receive(c) {
  if (c.id !== S.case?.id) return;
  const was = S.case.status;
  if (S.case.refining && c.planner === "agent" && c.status === was && c.round === S.case.round && c.options[0].id !== S.case.options[0].id)
    S.info = `${S.cfg.ai ? "AI" : "模擬模型"}調整了推薦順序。你選的仍是 ${option()?.code}。`;
  S.case = seen(c);
  if (c.status === "awaiting_choice" && was !== c.status) S.tab = "act";
  if (c.status === "superseded" && was !== "superseded") follow(c.id).catch((e) => { S.error = `${e.message}。`; }).then(draw);
  if (c.status === "awaiting_choice" && !c.options.some((o) => o.id === S.pick)) S.pick = c.options[0].id;
  if (c.status !== was) {                           // 同一趟行程的其他案件可能也變了
    const me = await loadMe(c.id).catch(() => null);
    if (me && c.status === "done") S.nextTrip = me.trip;
  }
  draw();
}

export const confirmPick = act(() => api("POST", `/api/cases/${S.case.id}/choose`, { option_id: S.pick }));
export const settle = (booked) => act(() => api("POST", `/api/cases/${S.case.id}/settle`, { booked }));
export const replan = act(() => api("POST", `/api/cases/${S.case.id}/replan`));

export async function inject(what, info) {
  const o = option(), leg = o && !o.own ? o.plan.itinerary.legs.at(-1).id : "";
  await api("POST", "/api/demo/inject", { what, leg_id: leg });
  S.info = info;
}

// ---------- 訂單 ----------
const withKeys = (list, from = 0) => list.map((b, i) => ({ ...b, key: `d${from + i}`, priority: b.priority ?? 3, flex: b.flex ?? 0 }));

export async function parseMail() {
  const d = S.files.length ? await upload("/api/import/files", S.files, S.mail) : await api("POST", "/api/import", { text: S.mail });
  S.draft = { ...d, bookings: withKeys(d.bookings) };
  S.files = [];
}

const clean = ({ key, flex, issues, id, ...b }) => ({ ...b, flexible_min: Math.round((flex || 0) * 60) });

/** 重新載入目前的行程；處理中的案件一併更新。 */
export async function reload() {
  const me = await loadMe();
  S.trip = me.trip;
  S.nextTrip = null;
  if (!me.trip) { S.case = null; return; }
  if (S.case && me.open_cases.some((c) => c.id === S.case.id)) await refresh();
}

export async function saveDraft() {
  const bookings = S.draft.bookings.map(clean);
  if (S.target === "current" && S.trip) {
    await api("POST", `/api/trips/${S.trip.id}/bookings`, { bookings });
    await reload();
    S.info = `已加入 ${bookings.length} 筆訂單。`;
  } else {
    const r = await api("POST", "/api/trips", { title: S.tripName.trim() || "我的行程", party: S.party, bookings, prefs: { ...S.prefs, note: S.note } });
    await openTrip(r.trip_id);
    S.info = "行程已建立。";
  }
  Object.assign(S, { view: "mine", draft: null, mail: "", tab: "orders" });
}

export async function openTrip(id) {
  stop();
  Object.assign(S, { trip: { id }, case: null, pick: null, nextTrip: null, view: "mine", chat: { messages: [], text: "", steps: null } });
  const me = await loadMe();
  S.trip = me.trip;
  if (me.case && me.open_cases.length) attach(me);
}

export async function saveEdit() {
  const { data, where } = S.edit;
  if (where === "trip") {
    if (data.id) await api("PUT", `/api/trips/${S.trip.id}/bookings/${data.id}`, clean(data));
    else await api("POST", `/api/trips/${S.trip.id}/bookings`, { bookings: [clean(data)] });
    await reload();
    S.info = data.id ? "訂單已更新。" : "已加入訂單。";
    S.tab = "orders";
  } else {
    data.issues = [];
    S.draft.bookings = data.key ? S.draft.bookings.map((b) => (b.key === data.key ? data : b)) : [...S.draft.bookings, ...withKeys([data], S.draft.bookings.length + 100)];
  }
  S.edit = null;
}
export async function removeOrder(id) { await api("DELETE", `/api/trips/${S.trip.id}/bookings/${id}`); S.asking = null; await reload(); S.info = "訂單已移除。"; }
export async function removeTrip() {
  await api("DELETE", `/api/trips/${S.trip.id}`);
  stop();
  Object.assign(S, { asking: null, trip: null, case: null, chat: { messages: [], text: "", steps: null } });
  const me = await loadMe();
  S.trip = me.trip;
  if (me.case && me.open_cases.length) attach(me);
  if (!S.trip && S.cfg.demo) await begin(); else S.info = "行程已刪除。";
}
export const saveCalendar = () => download(`/api/trips/${S.trip.id}/calendar.ics`, `${S.trip.title}.ics`);

// ---------- 助理 ----------
export async function openChat() {
  S.tab = "chat";
  if (!S.chat.loaded) S.chat.messages = (await api("GET", `/api/trips/${S.trip.id}/chat`)).messages;
  await loadMemories();
  S.chat.loaded = true;
}
async function loadMemories() { S.chat.memories = (await api("GET", `/api/trips/${S.trip.id}/memories`)).memories; }
export async function clearChat() { await api("DELETE", `/api/trips/${S.trip.id}/chat`); S.chat = { messages: [], text: "", steps: null, loaded: true, memories: S.chat.memories }; }
export async function dropMemory(id) { await api("DELETE", `/api/trips/${S.trip.id}/memories/${id}`); await loadMemories(); }

export async function askAssistant(text) {
  const c = S.chat, q = text.trim();
  if (!q || c.steps) return;
  Object.assign(c, { text: "", steps: [], messages: [...c.messages, { id: `q${Date.now()}`, role: "user", text: q }] });
  const show = () => { draw(); document.querySelector("#side .chat")?.lastElementChild?.scrollIntoView({ block: "nearest" }); };
  const box = document.querySelector(".ask input");
  if (box) box.value = "";                          // 重畫時會保留輸入中的文字，所以送出後要自己清空
  show();
  try {
    await converse(`/api/trips/${S.trip.id}/chat`, q, (e) => {
      if (e.type === "tool") c.steps.push(e);
      else if (e.type === "restart") c.steps = [];
      else c.messages = [...c.messages, { id: `a${Date.now()}`, role: "assistant", text: e.text, tools: e.tools, note: e.note }];
      show();
    });
  } catch (e) {
    c.messages = [...c.messages, { id: `e${Date.now()}`, role: "assistant", text: `${e.message}。`, tools: [], failed: true }];
  }
  if (c.messages.at(-1).tools?.some((t) => t.name === "remember" || t.name === "forget")) await loadMemories().catch(() => {});
  c.steps = null;
  show();
  $("#live").textContent = c.messages.at(-1).text;
}

// ---------- 登入與通知 ----------
export async function sendCode(purpose) {
  const f = S.mailFlow, r = await api("POST", "/api/email/start", { email: f.email.trim(), purpose });
  Object.assign(f, { id: r.id, demo: r.demo_code, code: "" });
}
export async function verifyCode() {
  const r = await api("POST", "/api/email/verify", { id: S.mailFlow.id, code: S.mailFlow.code.trim() });
  S.mailFlow = { email: "", code: "" };
  if (r.token) { setToken(r.token); await enter(); } else await loadMe(S.case?.id);
}
export async function removeContact(channel) { await api("DELETE", `/api/contacts/${channel}`); await loadMe(S.case?.id); }
export async function startMcp() { S.mcp = await api("POST", "/api/mcp-token"); }
export async function startLine() { S.lineCode = await api("POST", "/api/line/start"); }

/** 沿用上次的登入，或從通知信的連結進來。 */
async function enter(caseId) {
  const me = await loadMe(caseId);
  Object.assign(S, { trip: me.trip, view: S.cfg.demo ? "home" : "mine" });
  if (me.case && (caseId || me.open_cases.length)) attach(me);
}

async function boot() {
  S.cfg = await api("GET", "/api/config");
  const link = new URLSearchParams(location.hash.slice(1));
  if (link.get("t")) {
    setToken(link.get("t"));
    history.replaceState(null, "", location.pathname);      // 網址列和瀏覽紀錄不留登入資訊
  }
  if (hasToken()) {
    try { await enter(Number(link.get("case")) || undefined); if (S.trip || !S.cfg.demo) return; } catch (e) { if (e.status !== 401 && e.status !== 404) throw e; }
    setToken(null);
  }
  if (S.cfg.demo) await begin(); else S.view = "login";
}

export const restart = () => { stop(); Object.assign(S, { busy: false, case: null, trip: null }); act(S.cfg.demo ? begin : boot)(); };
act(boot)();
