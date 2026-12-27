// 極小的畫面更新工具：重畫時沿用原本的節點，鍵盤焦點、捲動位置和輸入內容才不會不見。
const EVENTS = ["onclick", "oninput", "onchange", "ontoggle", "onsubmit", "ondrop", "ondragover", "onkeydown"];
const PATHS = {
  flight: '<path fill="currentColor" stroke="none" d="M21.5 12c0 .9-.9 1.5-2.2 1.5h-4.6L10.4 21H8.2l2.2-7.5H6.3L4.6 16H3l1-4-1-4h1.6l1.7 2.5h4.1L8.2 3h2.2l4.3 7.5h4.6c1.3 0 2.2.6 2.2 1.5Z"/>',
  transfer: '<rect x="4.5" y="4" width="15" height="13" rx="2.5"/><path d="M4.5 11.5h15M8 17v2.5M16 17v2.5M8 14.3h.01M16 14.3h.01"/>',
  hotel: '<path d="M3 19V6M3 15.5h18V19M21 15.5v-2a3 3 0 0 0-3-3h-7v5"/><circle cx="7" cy="11.5" r="1.7"/>',
  meal: '<path d="M7 3v18M4 3v4.5a3 3 0 0 0 6 0V3M17 21v-7M17 14c-2 0-2.8-1.6-2.8-4.5S15.3 3 17 3Z"/>',
  activity: '<path d="M4 7h16v3.2a1.9 1.9 0 0 0 0 3.6V17H4v-3.2a1.9 1.9 0 0 0 0-3.6Z"/><path d="M14 7.5v9" stroke-dasharray="2 2.5"/>',
  bus: '<rect x="4.5" y="4" width="15" height="13" rx="2.5"/><path d="M4.5 11.5h15M8 17v2.5M16 17v2.5M8 14.3h.01M16 14.3h.01"/>',
  train: '<rect x="5.5" y="3.5" width="13" height="13.5" rx="4"/><path d="M5.5 11h13M9 14h.01M15 14h.01M9 17l-2.5 3.5M15 17l2.5 3.5M12 3.5V11"/>',
  check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
  chevron: '<path d="m9 5 7 7-7 7"/>',
  warn: '<path d="M12 4 2.8 19.5h18.4Z"/><path d="M12 10v4.5M12 17h.01"/>',
  home: '<path d="M4 11 12 4l8 7v8a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 4 19Z"/><path d="M9.5 20.5V14h5v6.5"/>',
  route: '<circle cx="6" cy="18.5" r="2.3"/><circle cx="18" cy="5.5" r="2.3"/><path d="M8.3 18.5H15a3.2 3.2 0 0 0 0-6.4H9a3.2 3.2 0 0 1 0-6.5h6.7"/>',
  chat: '<path d="M20.5 11.5a7.8 7.8 0 0 1-11.3 7L4 20l1.5-4.6a7.8 7.8 0 1 1 15-3.9Z"/><path d="M9 11.5h.01M12.7 11.5h.01M16.4 11.5h.01"/>',
  bell: '<path d="M6 16.5V11a6 6 0 1 1 12 0v5.5l1.5 1.5h-15ZM10 20.5h4"/>',
  bolt: '<path d="M13 3 5 13.5h6L10 21l9-11h-6.2Z"/>',
  refresh: '<path d="M19.5 12a7.5 7.5 0 1 1-2.2-5.3L20 9.3M20 4.5v4.8h-4.8"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  arrow: '<path d="M5 12h14M13 6l6 6-6 6"/>',
  clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7v5.3l3.3 2"/>',
  cancel: '<circle cx="12" cy="12" r="8.5"/><path d="m9 9 6 6M15 9l-6 6"/>',
  back: '<path d="M9 7 4.5 11.5 9 16M5 11.5h9a5 5 0 0 1 5 5V18"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>',
};

export function el(tag, attrs = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) n[k] = v;
    else if (k === "value") n.value = v;
    else n.setAttribute(k, v === true ? "" : v);
  }
  n.append(...kids.flat(3).filter((x) => x != null && x !== false && x !== ""));
  return n;
}

export function icon(name) {                       // 只接受上面寫死的圖形，不會碰到外部資料
  const t = document.createElement("template");
  t.innerHTML = `<svg class="icon" viewBox="0 0 24 24" aria-hidden="true">${PATHS[name]}</svg>`;
  return t.content.firstChild;
}

const DRAWINGS = {
  arc: '<svg class="arc" viewBox="0 0 160 56" aria-hidden="true"><path class="path" d="M6 48C44 6 116 6 154 48"/><circle cx="6" cy="48" r="4"/><circle cx="154" cy="48" r="4"/><path class="plane" transform="translate(68 4.5)" d="M21.5 12c0 .9-.9 1.5-2.2 1.5h-4.6L10.4 21H8.2l2.2-7.5H6.3L4.6 16H3l1-4-1-4h1.6l1.7 2.5h4.1L8.2 3h2.2l4.3 7.5h4.6c1.3 0 2.2.6 2.2 1.5Z"/></svg>',
};
export function drawing(name) {
  const t = document.createElement("template");
  t.innerHTML = DRAWINGS[name];
  return t.content.firstChild;
}

function morph(a, b) {
  if (a.nodeType === 3) { if (a.data !== b.data) a.data = b.data; return; }
  const userOpened = a.nodeName === "DETAILS";     // 展開與否由使用者決定
  for (const { name } of [...a.attributes]) if (!b.hasAttribute(name) && !(userOpened && name === "open")) a.removeAttribute(name);
  for (const { name, value } of b.attributes) if (a.getAttribute(name) !== value && !(userOpened && name === "open")) a.setAttribute(name, value);
  for (const e of EVENTS) if (a[e] !== b[e]) a[e] = b[e];
  if (a.nodeName === "SELECT") patch(a, [...b.childNodes]);
  if (["INPUT", "TEXTAREA", "SELECT"].includes(a.nodeName)) {
    if (a.type === "radio" || a.type === "checkbox") a.checked = b.checked;
    else if (a !== document.activeElement && a.value !== b.value) a.value = b.value;
    return;
  }
  patch(a, [...b.childNodes]);
}

export function patch(parent, next) {
  const keyed = new Map([...parent.children].filter((c) => c.dataset.key).map((c) => [c.dataset.key, c]));
  let cur = parent.firstChild;
  for (const n of next.flat(3).filter(Boolean)) {
    const key = n.dataset?.key;
    let m = key ? keyed.get(key) : cur && !cur.dataset?.key ? cur : null;
    if (m && m.nodeName !== n.nodeName) m = null;
    if (!m) { parent.insertBefore(n, cur); continue; }
    if (m === cur) cur = cur.nextSibling; else parent.insertBefore(m, cur);
    morph(m, n);
  }
  while (cur) { const x = cur.nextSibling; cur.remove(); cur = x; }
}
