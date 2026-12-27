// 共用的小元件與文字格式。
import { S } from "./app.js";
import { el, icon } from "./dom.js";

// ---------- 文字格式 ----------
export const hm = (s) => s.slice(11, 16);
export const day = (s) => `${+s.slice(5, 7)} 月 ${+s.slice(8, 10)} 日`;
export const money = (n) => `NT$${n.toLocaleString("en-US")}`;
const PORT = { TPE: "桃園", TSA: "松山", NRT: "成田", HND: "羽田", KIX: "關西", ITM: "伊丹", KHH: "高雄", FUK: "福岡", OKA: "那霸", CTS: "札幌", ICN: "仁川", HKG: "香港" };
export const port = (c) => PORT[c] || c;


// ---------- 小元件 ----------
export const chip = (kind) => el("span", { class: `chip k-${kind}` }, icon(kind));
export const btn = (text, onclick, style = "tinted", more = {}) => el("button", { type: "button", class: `btn ${style}`, disabled: S.busy, onclick, ...more }, text);
export const title = (t) => el("h2", { tabindex: "-1" }, t);
export const notice = (t, kind = "", ic = "info") => el("div", { class: `notice ${kind}`, "data-key": `n-${t}` }, icon(ic), el("p", {}, t));
export const row = (label, hint, onclick, goes = false) => el("button", { type: "button", class: "row", disabled: S.busy, onclick },
  el("span", {}, label, hint && el("small", {}, hint)), goes && chevron());   // 箭頭只給「會前往別處」的列
const chevron = () => { const i = icon("chevron"); i.classList.add("chevron"); return i; };
export const disclose = (key, label, ...body) => el("details", { class: "group", "data-key": key }, el("summary", {}, el("span", {}, label), chevron()), el("div", {}, body));

export const copyButton = (label, text, cls) => btn(label, async (e) => {
  const t = e.currentTarget;
  try { await navigator.clipboard.writeText(text); t.textContent = "已複製"; } catch { t.textContent = "無法複製，請手動選取"; }
}, cls);
