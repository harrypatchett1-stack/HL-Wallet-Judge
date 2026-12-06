// Wallet Finder M1 UI. Reads are cheap; the only writes to Apex go through an explicit dry-run then a
// confirmed push, and the server refuses anything the managed-mode check doesn't allow.
const $ = (s, r = document) => r.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const money = v => v == null ? "—" : Number(v).toLocaleString(undefined, {maximumFractionDigits: 0});
const ago = ms => ms == null ? "—" : `${Math.max(0, Math.round((Date.now() - ms) / 60000))} min ago`;
const short = w => w ? w.slice(0, 6) + "…" + w.slice(-4) : "";
const selected = new Set();
let state = {instances: [], wallets: [], assignments: [], events: [], guards: {}};

async function api(path, opts = {}) {
  const r = await fetch(path, {headers: {"Content-Type": "application/json"}, ...opts});
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(body.detail || body.error || `${r.status} ${r.statusText}`);
  return body;
}
function toast(msg, bad = false) {
  const t = $("#toast"); t.textContent = msg; t.hidden = false; t.style.background = bad ? "#b91c1c" : "#1c2430";
  clearTimeout(t._h); t._h = setTimeout(() => (t.hidden = true), 6000);
}
function badge(text, cls) { return `<span class="badge ${cls}">${esc(text)}</span>`; }

async function load() {
  const [h, instances, wallets, assignments, events] = await Promise.all([
    api("/health"), api("/api/instances"), api("/api/wallets"), api("/api/assignments"), api("/api/events?limit=100")]);
  state = {instances, wallets, assignments, events, guards: h.guards || {}};
  render();
}

function render() {
  const g = state.guards;
  $("#guards").innerHTML =
    badge(g.allow_live_writes ? "live writes ALLOWED" : "paper instances only", g.allow_live_writes ? "bad" : "ok") +
    badge(g.allow_multi_instance ? "multi-instance ON" : "one instance per wallet", g.allow_multi_instance ? "warn" : "ok");

  $("#instances tbody").innerHTML = state.instances.map(i => {
    const s = i.status || {}, m = i.managed_mode, rc = i.reconciliation;
    const paper = s.paper_trade === true ? badge("paper", "ok") : s.paper_trade === false ? badge("LIVE", "bad") : badge("unknown", "warn");
    const managed = m ? (m.write_allowed ? badge("writes allowed", "ok") : badge("writes blocked", "bad")) : badge("not checked", "warn");
    const reasons = m && !m.write_allowed ? `<div class="small muted">${esc((m.checks || []).filter(c => c.result !== "ok").map(c => c.name + ": " + c.detail).join(" · "))}</div>` : "";
    const disc = rc ? (rc.summary.total ? badge(`${rc.summary.total}`, "warn") : badge("0", "ok")) : "—";
    const err = i.error ? `<div class="small bad">${esc(i.error.errors.join(" · "))}</div>` : "";
    return `<tr><td><b>${esc(i.label)}</b><div class="small muted">${esc(i.id)} · ${esc(i.base_url)}</div>${err}</td>
      <td>${paper}</td><td class="num">${money(s.equity_usd)}</td><td class="num">${money(s.realised_usd)}</td>
      <td class="num">${money(s.committed_usd)}</td><td class="num">${s.open_positions ?? "—"}</td>
      <td>${i.roster ? i.roster.length : "—"}</td><td>${managed}${reasons}</td><td>${disc}</td><td class="small muted">${ago(i.last_refresh_ms)}</td></tr>`;
  }).join("") || `<tr><td colspan="10" class="muted">No instances yet — add one below.</td></tr>`;

  const sel = $("#assign-instance"); const cur = sel.value;
  sel.innerHTML = `<option value="">assign to instance…</option>` + state.instances.filter(i => i.enabled)
    .map(i => `<option value="${esc(i.id)}">${esc(i.label)}</option>`).join("");
  sel.value = cur;

  $("#wallets tbody").innerHTML = state.wallets.map(w => `<tr>
      <td><input type="checkbox" data-w="${esc(w.wallet)}" ${selected.has(w.wallet) ? "checked" : ""}></td>
      <td><code title="${esc(w.wallet)}">${esc(short(w.wallet))}</code><div class="small muted">computed ${ago(w.computed_ms)}</div></td>
      <td class="num">${w.active_months ?? "—"}</td><td class="num">${w.months_with_impact_pct ?? "—"}</td>
      <td class="num">${money(w.total_net_pnl_usd)}</td><td>${esc(w.repeatability || "—")}</td><td>${esc(w.early_edge || "—")}</td>
      <td>${esc(w.velocity || "—")}</td><td class="num">${w.copyable_pct == null ? "—" : Math.round(w.copyable_pct * 100) + "%"}</td>
      <td>${esc(w.completeness || "—")}</td><td class="small">${(w.flags || []).map(f => badge(f, "warn")).join(" ")}</td>
      <td>${(w.assigned_to || []).map(a => badge(a, "ok")).join(" ")}</td></tr>`).join("")
    || `<tr><td colspan="12" class="muted">No cached reports yet — the daily ingest fills this.</td></tr>`;
  $("#selected-count").textContent = `${selected.size} selected`;

  $("#assignments tbody").innerHTML = state.assignments.map(a => {
    const d = (a.discrepancies || []).map(k => badge(k, k === "not_yet_pushed" ? "warn" : "bad")).join(" ");
    const canPush = a.state !== "removed", canRemove = a.state !== "removed";
    return `<tr><td><code title="${esc(a.wallet)}">${esc(short(a.wallet))}</code></td><td>${esc(a.instance_id)}</td>
      <td>${badge(a.state, a.state === "pushed" ? "ok" : a.state === "removed" ? "bad" : "warn")}</td><td>${d || badge("in sync", "ok")}</td>
      <td>${canPush ? `<button class="tiny secondary" data-act="add" data-w="${esc(a.wallet)}" data-i="${esc(a.instance_id)}">Dry-run push</button>` : ""}
          ${canRemove ? `<button class="tiny danger" data-act="remove" data-w="${esc(a.wallet)}" data-i="${esc(a.instance_id)}">Dry-run remove</button>` : ""}</td></tr>`;
  }).join("") || `<tr><td colspan="5" class="muted">No assignments. Select wallets above and record an intent.</td></tr>`;

  $("#events tbody").innerHTML = state.events.map(e => `<tr><td class="small">${new Date(e.time_ms).toLocaleString()}</td>
      <td><code>${esc(short(e.wallet))}</code></td><td>${esc(e.instance_id)}</td><td>${esc(e.action)}</td>
      <td>${e.dry_run ? "yes" : ""}</td><td>${e.confirmed ? "yes" : ""}</td>
      <td>${badge(e.outcome, e.outcome === "ok" || e.outcome === "recorded" ? "ok" : e.outcome === "dry_run" ? "warn" : "bad")}</td>
      <td class="small muted">${esc(e.detail)}</td></tr>`).join("");
}

// --- actions -----------------------------------------------------------------------------------
$("#refresh-all").onclick = async () => {
  $("#refresh-all").disabled = true;
  try { await api("/api/refresh", {method: "POST"}); await load(); toast("Instances refreshed"); }
  catch (e) { toast(e.message, true); } finally { $("#refresh-all").disabled = false; }
};
$("#add-instance").onsubmit = async ev => {
  ev.preventDefault(); const f = new FormData(ev.target);
  const payload = {id: f.get("id"), label: f.get("label") || f.get("id"), base_url: f.get("base_url"), token_env: f.get("token_env") || null};
  if (f.get("port")) payload.expected_identity = {port: String(f.get("port"))};
  try { await api("/api/instances", {method: "POST", body: JSON.stringify(payload)}); ev.target.reset(); await load(); toast("Instance added — refresh to check it"); }
  catch (e) { toast(e.message, true); }
};
$("#wallets").onchange = ev => {
  const cb = ev.target.closest("input[data-w]"); if (!cb) return;
  cb.checked ? selected.add(cb.dataset.w) : selected.delete(cb.dataset.w);
  $("#selected-count").textContent = `${selected.size} selected`;
};
$("#record-intents").onclick = async () => {
  const inst = $("#assign-instance").value;
  if (!inst) return toast("Choose an instance first", true);
  if (!selected.size) return toast("Select at least one wallet", true);
  let ok = 0;
  for (const w of [...selected]) {
    try { await api("/api/assignments", {method: "POST", body: JSON.stringify({wallet: w, instance_id: inst, reason: "selected in Wallet Finder"})}); ok++; selected.delete(w); }
    catch (e) { toast(`${short(w)}: ${e.message}`, true); }
  }
  await load(); if (ok) toast(`${ok} intent(s) recorded — nothing sent to Apex yet`);
};
$("#assignments").onclick = async ev => {
  const b = ev.target.closest("button[data-act]"); if (!b) return;
  await act(b.dataset.act, b.dataset.w, b.dataset.i, false);
};
async function act(action, wallet, instance_id, confirm) {
  const path = action === "add" ? "/api/assignments/push" : "/api/assignments/remove";
  const box = $("#push-result"); box.hidden = false;
  try {
    const r = await api(path, {method: "POST", body: JSON.stringify({wallet, instance_id, confirm})});
    const m = r.managed_mode || {};
    const checks = (m.checks || []).map(c => `  ${c.result === "ok" ? "✓" : c.result === "fail" ? "✗" : "?"} ${c.name}: ${c.detail}`).join("\n");
    if (r.dry_run) {
      box.innerHTML = `<b>DRY RUN — nothing was sent to Apex.</b>\nWould call ${esc(r.would_call.method)} ${esc(instance_id)}${esc(r.would_call.path)} with ${esc(JSON.stringify(r.would_call.body))}\n\nManaged-mode check (${m.write_allowed ? "write would be allowed" : "write would be BLOCKED"}):\n${esc(checks)}` +
        (m.write_allowed ? `<div class="confirm"><label><input type="checkbox" id="confirm-box"> I confirm this write to <b>${esc(instance_id)}</b></label>
         <button id="confirm-btn" class="${action === "remove" ? "danger" : ""}" disabled>${action === "add" ? "Push to Apex" : "Remove on Apex"} (confirmed)</button></div>` : "");
      const cb = $("#confirm-box"), btn = $("#confirm-btn");
      if (cb) { cb.onchange = () => (btn.disabled = !cb.checked); btn.onclick = () => act(action, wallet, instance_id, true); }
    } else {
      box.innerHTML = `<b>SENT to ${esc(instance_id)}.</b> Apex replied: ${esc(JSON.stringify(r.apex))}\nState is now <b>${esc(r.state)}</b>. Refresh instances to reconcile.`;
      await load(); toast(`${action === "add" ? "Pushed" : "Removed"} ${short(wallet)} on ${instance_id}`);
    }
  } catch (e) { box.innerHTML = `<b class="bad">Refused / blocked:</b> ${esc(e.message)}`; await load(); }
}

// Reads are cheap and local; re-poll the instances every 60s while the tab is visible.
load().catch(e => toast(e.message, true));
setInterval(() => { if (!document.hidden) api("/api/refresh", {method: "POST"}).then(load).catch(() => {}); }, 60000);
