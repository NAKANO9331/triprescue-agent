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

export function stream(caseId, onData, onLink) {
  const ctl = new AbortController();
  (async () => {
    while (!ctl.signal.aborted) {
      try {
        const r = await fetch(`/api/cases/${caseId}/stream`, { headers: auth(), signal: ctl.signal });
        if (r.status === 401 || r.status === 404) return onLink(false);     // 登入失效或案件已清除，重連也沒用
        if (!r.ok) throw Error(String(r.status));
        onLink(true);
        const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
        let buf = "";
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += value;
          let i;
          while ((i = buf.indexOf("\n\n")) >= 0) {
            const msg = buf.slice(0, i);
            buf = buf.slice(i + 2);
            if (msg.startsWith("data: ")) onData(JSON.parse(msg.slice(6)));
          }
        }
      } catch { /* 下面會等一下再重連 */ }
      if (ctl.signal.aborted) return;
      onLink(false);
      await new Promise((ok) => setTimeout(ok, 1500));
    }
  })();
  return () => ctl.abort();
}
