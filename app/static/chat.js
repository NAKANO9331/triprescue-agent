// 行程助理的對話畫面。
import { S, act, askAssistant, clearChat, draw } from "./app.js";
import { el, icon } from "./dom.js";
import { btn, copyButton, notice, title } from "./kit.js";

const IDEAS = ["接下來要去哪裡？", "飯店的訂單編號？", "我的飛機準時嗎？", "第二天有什麼行程？", "行程有沒有問題？", "5000 日圓是多少台幣？"];

function bubble(m) {
  if (m.role === "user") return el("li", { class: "said", "data-key": m.id }, m.text);
  const refs = [...new Map((m.tools || []).flatMap((t) => t.orders || []).filter((o) => o.ref).map((o) => [o.ref, o])).values()];
  return el("li", { class: "answer", "data-key": m.id },
    m.tools?.length > 0 && el("p", { class: "footnote used" }, icon("check"), m.tools.map((t) => t.label + (t.error ? "（查不到）" : "")).filter((x, i, a) => a.indexOf(x) === i).join("、")),
    el("p", { class: "text num" }, m.text),
    m.note && notice(m.note, "warn", "warn"),
    refs.length > 0 && refs.length <= 3 && el("div", { class: "buttons" }, refs.map((o) => copyButton(`複製 ${o.ref}`, o.ref))));
}

export function chatView() {
  const c = S.chat, send = () => askAssistant(c.text);
  return [el("div", { class: "stack", "data-key": "chat-head" }, title("行程助理"),
    el("p", { class: "secondary" }, S.cfg.ai ? "用一般的說法提問。答案都來自你的訂單和即時查詢，它不能替你訂位或改行程。" : "可以問訂單、航班、天氣、匯率。目前沒有接上真正的 AI，只聽得懂常見的問法；查到的資料不受影響。")),
  c.messages.length > 0 && el("ol", { class: "chat", "data-key": "log" }, c.messages.map(bubble),
    c.steps && el("li", { class: "answer", "data-key": "wait" }, el("div", { class: "progress" }, el("span", { class: "spinner" }), el("p", { class: "small secondary" }, c.steps.length ? `已${c.steps.at(-1).label}，正在整理答案` : "正在查詢")))),
  !c.messages.length && el("div", { class: "buttons", "data-key": "ideas" }, IDEAS.map((t) => btn(t, () => askAssistant(t), "tinted small-btn"))),
  el("form", { class: "ask", "data-key": "ask", onsubmit: (e) => { e.preventDefault(); send(); } },
    el("input", { class: "field", "aria-label": "問題", placeholder: "輸入問題", maxlength: "1000", autocomplete: "off", value: c.text, oninput: (e) => { c.text = e.target.value; } }),
    el("button", { type: "submit", class: "btn prominent", disabled: !!c.steps }, "送出")),
  c.messages.length > 0 && el("div", { "data-key": "clear" }, btn("清除對話", act(clearChat), "plain"))];
}
