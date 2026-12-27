// 視覺重點：行程摘要、登機證與快捷磚。
import { S, option, set } from "./app.js";
import { drawing, el, icon } from "./dom.js";
import { day, hm, money, port } from "./kit.js";

const stat = (label, value) => el("div", { class: "stat" }, el("dt", {}, label), el("dd", { class: "num" }, value));

export function heroView() {
  if (!S.trip?.bookings?.length) return [];
  const bs = S.trip.bookings, o = option(), n = { move: 0, lost: 0 };
  for (const x of o?.plan.changes || []) if (x.action === "drop") n.lost++; else if (x.action !== "replace") n.move++;
  const flights = bs.filter((b) => b.flight_ids.length).length;
  const nights = Math.round((Date.parse(bs.at(-1).start.slice(0, 10)) - Date.parse(bs[0].start.slice(0, 10))) / 864e5) + 1;
  return [
    el("div", { class: "hero-top" },
      el("div", { class: "stack" },
        el("h2", { class: "large-title" }, S.trip.title),
        el("p", { class: "num" }, `${day(bs[0].start)}到 ${day(bs.at(-1).start)}，${S.trip.party} 人`),
        o && el("div", { class: "counts" },
          n.move > 0 && el("span", { class: "count move" }, `${n.move} 項順延`),
          n.lost > 0 && el("span", { class: "count lost" }, `${n.lost} 項放棄`),
          el("span", { class: "count" }, `${bs.length - n.move - n.lost - 1} 項不變`))),
      el("dl", { class: "stats" }, stat("天數", `${nights}`), stat("總花費", money(bs.reduce((s, b) => s + b.cost, 0))), stat("監控航班", `${flights - S.unwatched.length}`))),
  ];
}

/** 下一班飛機，畫成登機證。 */
export function ticket(b) {
  return el("article", { class: "ticket", "data-key": "ticket", "aria-label": "下一班飛機" },
    el("header", {}, el("span", {}, b.title.split(/ (?=[^ ]+ → )/)[0]), el("span", { class: "num" }, day(b.start))),
    el("div", { class: "route" },
      el("div", {}, el("strong", {}, b.origin), el("span", {}, port(b.origin)), el("span", { class: "num" }, hm(b.start))),
      drawing("arc"),
      el("div", {}, el("strong", {}, b.dest), el("span", {}, port(b.dest)), el("span", { class: "num" }, hm(b.end)))),
    el("footer", {},
      el("dl", {}, el("div", {}, el("dt", {}, "訂單編號"), el("dd", { class: "num" }, b.ref || "未填")), el("div", {}, el("dt", {}, "座位"), el("dd", { class: "num" }, b.seat || "未填"))),
      el("button", { type: "button", class: "round", "aria-label": "查看所有訂單", onclick: set({ tab: "orders", error: "", info: "" }) }, icon("arrow"))));
}

export const tile = (ic, label, onclick, main = false) => el("button", { type: "button", class: `tile${main ? " main" : ""}`, disabled: S.busy, onclick }, el("span", { class: "chip" }, icon(ic)), el("strong", {}, label));
