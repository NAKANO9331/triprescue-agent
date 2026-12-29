// 行程助理的對話畫面。
import { S, act, askAssistant, clearChat, draw, dropMemory } from "./app.js";
import { el, icon } from "./dom.js";
import { btn, copyButton, disclose, notice, title } from "./kit.js";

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

const memoryRow = (m) => el("div", { class: "memory", "data-key": `m-${m.id}` },
  el("p", {}, m.content, el("small", { class: "secondary" }, `${m.kind}・${m.this_trip ? "只限這趟行程" : "每趟行程"}・你說過「${m.quote}」`)),
  btn("刪除", act(() => dropMemory(m.id)), "tinted small-btn", { "aria-label": `刪除記憶：${m.content}` }));

export function chatView() {
  const c = S.chat, send = () => askAssistant(c.text);
  return [el("div", { class: "stack", "data-key": "chat-head" }, title("行程助理")),
  c.messages.length > 0 && el("ol", { class: "chat", "data-key": "log" }, c.messages.map(bubble),
    c.steps && el("li", { class: "answer", "data-key": "wait" }, el("div", { class: "progress" }, el("span", { class: "spinner" }), el("p", { class: "small secondary" }, c.steps.length ? `已${c.steps.at(-1).label}，正在整理答案` : "正在查詢")))),
  !c.messages.length && el("div", { class: "buttons", "data-key": "ideas" }, IDEAS.map((t) => btn(t, () => askAssistant(t), "tinted small-btn"))),
  el("form", { class: "ask", "data-key": "ask", onsubmit: (e) => { e.preventDefault(); send(); } },
    el("input", { class: "field", "aria-label": "問題", placeholder: "輸入問題", maxlength: "1000", autocomplete: "off", value: c.text, oninput: (e) => { c.text = e.target.value; } }),
    el("button", { type: "submit", class: "btn prominent", disabled: !!c.steps }, "送出")),
  c.memories?.length > 0 && disclose("memories", `記得的事（${c.memories.length}）`, c.memories.map(memoryRow)),
  c.messages.length > 0 && el("div", { "data-key": "clear" }, btn("清除對話", act(clearChat), "plain"))];
}
