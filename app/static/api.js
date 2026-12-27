// 與後端溝通：一般請求，以及會自動重連的即時串流。
const KEY = "triprescue.token";
const store = (fn) => { try { return fn(localStorage); } catch { return null; } };   // 無痕模式可能不給用
let token = store((s) => s.getItem(KEY));
export const hasToken = () => !!token;
export const setToken = (t) => { token = t; store((s) => (t ? s.setItem(KEY, t) : s.removeItem(KEY))); };
const auth = () => (token ? { Authorization: `Bearer ${token}` } : {});

export async function api(method, url, body) {
  let r;
  try {
    r = await fetch(url, { method, headers: { "Content-Type": "application/json", ...auth() }, body: body && JSON.stringify(body) });
  } catch {
    throw Error("連不上伺服器，請檢查網路後再試一次");
  }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(Error(typeof j.detail === "string" && /[\u4e00-\u9fff]/.test(j.detail) ? j.detail : "這個動作沒有完成，請再試一次"), { status: r.status });
  return j;
}

/** 上傳檔案；瀏覽器會自己設定分隔字串，所以不能指定 Content-Type。 */
export async function upload(url, files, text) {
  const f = new FormData();
  files.forEach((x) => f.append("files", x));
  f.append("text", text);
  const r = await fetch(url, { method: "POST", headers: auth(), body: f }).catch(() => { throw Error("連不上伺服器，請檢查網路後再試一次"); });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(Error(typeof j.detail === "string" ? j.detail : "檔案沒有上傳成功，請再試一次"), { status: r.status });
  return j;
}

export async function download(url, name) {
  const r = await fetch(url, { headers: auth() });
  if (!r.ok) throw Error("下載失敗，請再試一次");
  const a = Object.assign(document.createElement("a"), { href: URL.createObjectURL(await r.blob()), download: name });
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

async function events(r, onData) {
  const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buf += value;
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const msg = buf.slice(0, i);
      buf = buf.slice(i + 2);
      if (msg.startsWith("data: ")) onData(JSON.parse(msg.slice(6)));
    }
  }
}

/** 問助理一個問題，逐步收到查詢過程與答案。 */
export async function converse(url, text, onData) {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json", ...auth() }, body: JSON.stringify({ text }) })
    .catch(() => { throw Error("連不上伺服器，請檢查網路後再試一次"); });
  if (!r.ok) throw Object.assign(Error((await r.json().catch(() => ({}))).detail || "這個問題沒有送出，請再試一次"), { status: r.status });
  await events(r, onData);
}

export function stream(caseId, onData, onLink) {
  const ctl = new AbortController();
  (async () => {
    while (!ctl.signal.aborted) {
      try {
        const r = await fetch(`/api/cases/${caseId}/stream`, { headers: auth(), signal: ctl.signal });
        if (r.status === 401 || r.status === 404) return onLink(false);     // 登入失效或案件已清除，重連也沒用
        if (!r.ok) throw Error(String(r.status));
        onLink(true);
        await events(r, onData);
      } catch { /* 下面會等一下再重連 */ }
      if (ctl.signal.aborted) return;
      onLink(false);
      await new Promise((ok) => setTimeout(ok, 1500));
    }
  })();
  return () => ctl.abort();
}
