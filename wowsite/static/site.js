// Copy buttons and a live status refresh. The site works without this file.
"use strict";

document.addEventListener("click", async (ev) => {
  const btn = ev.target.closest("button[data-copy]");
  if (!btn) return;
  const src = document.getElementById(btn.dataset.copy);
  if (!src) return;
  const text = src.textContent.trim();
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    // http:// on a LAN address isn't a secure context: no async clipboard.
    const range = document.createRange();
    range.selectNodeContents(src);
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    try { document.execCommand("copy"); } catch { /* selected; Ctrl+C works */ }
  }
  const was = btn.textContent;
  btn.textContent = "Copied";
  setTimeout(() => { btn.textContent = was; }, 1500);
});

function light(el, ok) {
  el.innerHTML = "";
  const b = document.createElement("b");
  b.className = ok ? "ok" : "bad";
  b.textContent = ok ? "Online" : "Offline";
  el.appendChild(b);
}

async function refresh() {
  if (document.hidden) return;
  let st;
  try {
    const r = await fetch("/api/status", { cache: "no-store" });
    if (!r.ok) return;
    st = await r.json();
  } catch { return; }
  const q = (k) => document.querySelector(`[data-live="${k}"]`);
  const up = st.login_up && st.world_up;
  const pill = q("pill");
  if (pill) {
    pill.className = "pill " + (up ? "up" : "down");
    pill.textContent = up ? "Realm online" : "Realm offline";
  }
  if (q("login")) light(q("login"), st.login_up);
  if (q("world")) light(q("world"), st.world_up);
  for (const k of ["uptime", "players", "bots", "accounts"]) {
    const key = { players: "players_online", bots: "bots_online" }[k] || k;
    if (q(k) && st[key] !== null && st[key] !== undefined) q(k).textContent = st[key];
  }
}

setInterval(refresh, 30000);
document.addEventListener("visibilitychange", refresh);
