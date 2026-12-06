// Wallet Finder discovery UI. Reads only; the writes are your decisions and queue requests.
const $ = (s, r = document) => r.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const short = w => w ? w.slice(0, 6) + "…" + w.slice(-4) : "";
const money = v => v == null ? "—" : `<span class="${v < 0 ? "neg" : "pos"}">${Number(v).toLocaleString(undefined, {maximumFractionDigits: 0})}</span>`;
const pct = v => v == null ? "—" : Math.round(v * 100) + "%";
const when = ms => ms ? new Date(ms).toLocaleString() : "—";
const ago = ms => ms == null ? "—" : `${Math.max(0, Math.round((Date.now() - ms) / 60000))} min ago`;
const badge = (t, c) => `<span class="badge ${c}">${esc(t)}</span>`;
const selected = new Set();

async function api(path, opts = {}) {
  const r = await fetch(path, {headers: {"Content-Type": "application/json"}, ...opts});
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(body.detail || body.error || `${r.status}`);
  return body;
}
function toast(msg, bad = false) {
  const t = $("#toast"); t.textContent = msg; t.hidden = false; t.style.background = bad ? "#b91c1c" : "#1c2430";
  clearTimeout(t._h); t._h = setTimeout(() => (t.hidden = true), 6000);
}

// ---- routing ----------------------------------------------------------------------------------
function route() {
  const h = location.hash || "#candidates";
  const [view, arg] = h.slice(1).split("/");
  document.querySelectorAll("main > section").forEach(s => (s.hidden = true));
  document.querySelectorAll("nav a").forEach(a => a.classList.toggle("active", a.dataset.view === view));
  if (view === "wallet" && arg) { $("#view-wallet").hidden = false; loadWallet(arg); }
  else if (view === "compare") { $("#view-compare").hidden = false; loadCompare(); }
  else if (view === "runs") { $("#view-runs").hidden = false; loadRuns(); }
  else { $("#view-candidates").hidden = false; loadCandidates(); }
}
window.addEventListener("hashchange", route);

// ---- candidates -------------------------------------------------------------------------------
function whyText(why) {
  return (why || []).map(w => {
    if (w.source === "ws_trades") {
      const coins = Object.entries(w.coins).map(([c, n]) => `${c}×${n}`).join(", ");
      const seeds = w.seed_counterparties.length ? ` · <b>counterparty of seed ${w.seed_counterparties.map(short).join(", ")}</b>` : "";
      return `<div class="why"><b>seen trading</b> ${esc(coins)} (${w.count} sightings, ${when(w.first_ms)} → ${when(w.last_ms)})${seeds}</div>`;
    }
    if (w.source === "vault") return `<div class="why"><b>vault leader</b>: ${w.vaults.map(v => `${esc(v.name || v.vault)} (tvl ${esc(v.tvl)}${v.is_closed ? ", closed" : ""})`).join("; ")}</div>`;
    if (w.source === "vault_address") return `<div class="why"><b>is itself a vault</b></div>`;
    if (w.source === "manual") return `<div class="why"><b>added manually</b>: ${esc(w.notes.join("; "))}</div>`;
    return `<div class="why">${esc(w.source)}</div>`;
  }).join("");
}
function roleBadges(c) {
  return (c.roles || []).map(r => badge(r === "vault" ? "VAULT" : r === "vault_leader" ? "leads a vault" : "wallet", r === "vault" ? "ok" : r === "vault_leader" ? "warn" : "")).join(" ");
}
function linkText(c) {
  const L = c.links || {as_vault: [], as_leader: []};
  const a = L.as_vault.map(v => `led by <a href="#wallet/${esc(v.leader)}"><code>${esc(short(v.leader))}</code></a>${v.followers != null ? `, ${v.followers} followers` : ""}${v.leader_fraction != null ? `, leader ${Math.round(v.leader_fraction * 100)}%` : ""}${v.relationship !== "normal" ? ", " + esc(v.relationship) : ""}`);
  const b = L.as_leader.map(v => `leads <a href="#wallet/${esc(v.vault)}"><code>${esc(v.name || short(v.vault))}</code></a> (tvl ${money(v.tvl)})`);
  return [...a, ...b].map(x => `<div class="small">${x}</div>`).join("");
}
function stateCell(c) {
  const st = badge(c.status, c.status === "evaluated" ? "ok" : c.status === "failed" ? "bad" : c.status === "screened_out" ? "bad" : c.status === "no_perp_fills" ? "bad" : "warn");
  const ev = badge(`evidence: ${c.evidence_level}`, c.evidence_level === "adequate" ? "ok" : "warn");
  const rule = c.screen_rule ? `<div class="small muted">rule: ${esc(c.screen_rule)} <button class="tiny secondary" data-unscreen="${esc(c.address)}">reverse</button></div>` : "";
  const prof = c.profile ? badge(c.profile, "warn") : "";
  const err = c.last_error ? `<div class="small bad" title="${esc(c.last_error)}">${esc(c.last_error.slice(0, 60))}</div>` : "";
  const np = c.status === "no_perp_fills" ? `<div class="small muted">no own perp fills: Tier-2 slot not consumed</div>` : "";
  return `${st} ${ev} ${prof}${rule}${err}${np}`;
}
function scopeTag(m) {
  if (!m) return "";
  if (m.scope === "vault") return ` ${badge("vault perf", "ok")}`;
  if (m.may_include_vault_pnl) return ` ${badge("may incl. vault P&L", "bad")}`;
  return "";
}
function t1Cells(m) {
  if (!m) return "<td>—</td><td>—</td><td>—</td><td>—</td>";
  const share = m.best_month_share == null ? `<span class="muted" title="${esc(m.best_month_share_note || "")}">n/a</span>` : pct(m.best_month_share);
  return `<td class="num">${m.account_age_weeks ?? "—"}w${scopeTag(m)}</td><td class="num">${m.months_active}</td><td class="num">${pct(m.positive_month_share)}</td><td class="num">${share}</td>`;
}
function t2Cells(m, ap) {
  if (!m) return "<td>—</td><td>—</td><td>—</td><td>—</td><td>—</td><td>—</td>";
  const share = m.best_month_share == null ? `<span class="muted" title="${esc(m.best_month_share_note || "")}">n/a</span>` : pct(m.best_month_share);
  const labels = ap ? [ap.repeatability, ap.early_edge, ap.velocity].filter(Boolean).map(l => badge(l, "")).join(" ") +
    (ap.completeness && ap.completeness !== "complete" ? " " + badge(ap.completeness, "warn") : "") : "";
  return `<td class="num">${m.months_active}${scopeTag(m)}</td><td class="num">${pct(m.positive_month_share)}</td><td class="num">${share}</td>
          <td class="num">${m.round_trips_total ?? "—"}</td><td class="num">${money(m.net_total)}</td><td>${labels}</td>`;
}
function decisionCell(c) {
  const opts = ["undecided", "shortlisted", "watching", "rejected"].map(d => `<option ${c.decision === d ? "selected" : ""}>${d}</option>`).join("");
  return `<select data-decide="${esc(c.address)}">${opts}</select>${c.decision_note ? `<div class="small muted">${esc(c.decision_note)}</div>` : ""}`;
}
async function loadCandidates() {
  const q = new URLSearchParams();
  const st = $("#f-status").value, de = $("#f-decision").value;
  if (st) q.set("status", st); if (de) q.set("decision", de);
  const profSel = $("#f-profile"); if (profSel.selectedIndex === 1) q.set("profile", ""); if (profSel.selectedIndex === 2) q.set("profile", "market-maker-like");
  const [rows, counts] = await Promise.all([api("/api/candidates?" + q), api("/api/candidates/counts")]);
  $("#counts").innerHTML = `${counts.total} candidates · ${counts.new_24h} new in 24h · ` +
    Object.entries(counts.by_status).map(([k, v]) => `${k} ${v}`).join(" · ") +
    ` · roles: ` + Object.entries(counts.by_role || {}).map(([k, v]) => `${k} ${v}`).join(", ");
  const evalOnly = $("#f-evaluated-only").checked;
  $("#cands tbody").innerHTML = rows.filter(c => !evalOnly || c.status === "evaluated").map(c => `<tr>
    <td><input type="checkbox" data-sel="${esc(c.address)}" ${selected.has(c.address) ? "checked" : ""}></td>
    <td><a href="#wallet/${esc(c.address)}"><code>${esc(short(c.address))}</code></a><div>${roleBadges(c)}</div><div class="small muted">first ${ago(c.first_seen_ms)}</div></td>
    <td>${whyText(c.why_entered)}${linkText(c)}</td>
    <td>${stateCell(c)}</td>
    <td class="small"><b>${c.priority}</b> ${esc(c.priority_reasons)}</td>
    ${t1Cells(c.tier1)}${t2Cells(c.tier2, c.approved)}
    <td>${decisionCell(c)}</td>
    <td>${c.status !== "evaluating" ? `<button class="tiny secondary" data-queue="${esc(c.address)}">Evaluate next</button>` : ""}</td>
  </tr>`).join("") || `<tr><td colspan="17" class="muted">No candidates match. Run the stream / vault import, or add one manually.</td></tr>`;
}
$("#cands").addEventListener("change", async ev => {
  const sel = ev.target.closest("input[data-sel]");
  if (sel) { sel.checked ? selected.add(sel.dataset.sel) : selected.delete(sel.dataset.sel); return; }
  const d = ev.target.closest("select[data-decide]");
  if (d) {
    const note = d.value === "undecided" ? "" : (prompt(`Note for "${d.value}" (optional):`, "") ?? "");
    try { await api("/api/candidates/decide", {method: "POST", body: JSON.stringify({address: d.dataset.decide, decision: d.value, note})}); toast(`${short(d.dataset.decide)} → ${d.value}`); loadCandidates(); }
    catch (e) { toast(e.message, true); }
  }
});
$("#cands").addEventListener("click", async ev => {
  const q = ev.target.closest("button[data-queue]"), u = ev.target.closest("button[data-unscreen]");
  try {
    if (q) { await api(`/api/candidates/${q.dataset.queue}/queue`, {method: "POST"}); toast("queued for the next run (counts against the Tier-2 cap)"); loadCandidates(); }
    if (u) { await api(`/api/candidates/${u.dataset.unscreen}/unscreen`, {method: "POST"}); toast("screen reversed"); loadCandidates(); }
  } catch (e) { toast(e.message, true); }
});
["#f-status", "#f-decision", "#f-profile", "#f-evaluated-only"].forEach(s => ($(s).onchange = loadCandidates));
$("#reload").onclick = loadCandidates;
$("#add-manual").onsubmit = async ev => {
  ev.preventDefault(); const f = new FormData(ev.target);
  try { await api("/api/candidates", {method: "POST", body: JSON.stringify({address: f.get("address"), note: f.get("note")})}); ev.target.reset(); toast("added"); loadCandidates(); }
  catch (e) { toast(e.message, true); }
};

// ---- wallet -----------------------------------------------------------------------------------
function dl(obj, keys) {
  return "<dl>" + keys.map(([k, label, fmt]) => `<dt>${esc(label)}</dt><dd>${fmt ? fmt(obj[k]) : esc(obj[k] ?? "—")}</dd>`).join("") + "</dl>";
}
const METRIC_KEYS = [["months_active", "active months"], ["months_spanned", "months spanned"], ["activity_ratio", "activity ratio"],
  ["positive_month_share", "positive-month share", pct], ["best_month_share", "best-month share of gains", pct], ["best_month_share_note", "share note"],
  ["gains_total", "gains $", money], ["losses_total", "losses $", money], ["net_total", "net $", money], ["worst_month", "worst month $", money],
  ["max_drawdown_usd", "max drawdown $", money], ["drawdown_now_usd", "drawdown now $", money], ["recent_3m_net", "last 3 months $", money], ["prior_net", "earlier months $", money],
  ["round_trips_total", "closed round trips"], ["round_trips_per_active_month", "round trips / active month"], ["evidence_level", "evidence"], ["evidence_note", "evidence note"]];
async function loadWallet(addr) {
  let c; try { c = await api(`/api/candidates/${addr}`); } catch (e) { return toast(e.message, true); }
  $("#w-title").innerHTML = `<code>${esc(addr)}</code> ${roleBadges(c)} ${badge(c.status, "warn")} ${badge("evidence: " + c.evidence_level, c.evidence_level === "adequate" ? "ok" : "warn")} ${c.profile ? badge(c.profile, "warn") : ""}`;
  $("#w-why").innerHTML = whyText(c.why_entered) + linkText(c) + `<div class="small muted">why next: <b>${c.priority}</b> ${esc(c.priority_reasons)}</div>` +
    (c.performance_scope === "vault" ? `<div class="banner">This is a <b>vault</b>: every figure below is the pooled account's performance, not its leader's personal trading.</div>` : "") +
    ((c.roles || []).includes("vault_leader") && c.performance_scope !== "vault" ? `<div class="banner">This address <b>leads a vault</b>. Its Tier-1 series may include vault-derived P&L and is not credited as a personal track record. Its own trading, if any, is judged only from its own perp fills.</div>` : "");
  $("#w-decide").innerHTML = decisionCell(c) + ` <button class="tiny secondary" id="w-queue">Evaluate next</button>`;
  $("#w-decide select").onchange = async ev => {
    const note = ev.target.value === "undecided" ? "" : (prompt(`Note for "${ev.target.value}" (optional):`, c.decision_note || "") ?? "");
    try { await api("/api/candidates/decide", {method: "POST", body: JSON.stringify({address: addr, decision: ev.target.value, note})}); toast("saved"); loadWallet(addr); } catch (e) { toast(e.message, true); }
  };
  $("#w-queue").onclick = async () => { try { await api(`/api/candidates/${addr}/queue`, {method: "POST"}); toast("queued"); } catch (e) { toast(e.message, true); } };
  $("#w-t1").innerHTML = c.tier1 ? `<div class="small muted">${esc(c.tier1.proxy_note)} · fetched ${ago(c.tier1_fetched_ms)}</div>` +
    dl(c.tier1, [["account_age_weeks", "account age (weeks)"], ["account_value_usd", "account value $ (all dexes)", money], ["lifetime_volume_usd", "lifetime volume $", money], ...METRIC_KEYS.filter(k => !k[0].startsWith("round_trips"))])
    : `<div class="muted">not fetched yet</div>`;
  $("#w-t2").innerHTML = c.tier2 ? `<div class="small muted">from public fills, approved Net P&L and trade definitions · computed ${ago(c.tier2_computed_ms)}</div>` + dl(c.tier2, METRIC_KEYS)
    : `<div class="muted">not evaluated yet — queue it, or wait for the next run</div>`;
  const rep = c.report;
  $("#w-months").innerHTML = rep ? `<table><thead><tr><th>month</th><th>data</th><th>fills</th><th>trades</th><th>win%</th><th>net $</th><th>impact %</th><th>status</th><th>unrealised $</th><th>notes</th></tr></thead><tbody>` +
    rep.months.map(m => `<tr><td>${m.month}</td><td>${m.data_status}</td><td class="num">${m.fills}</td><td class="num">${m.trades}</td><td class="num">${m.win_rate == null ? "—" : pct(m.win_rate)}</td>
      <td class="num">${money(m.net_pnl)}</td><td class="num">${m.impact_pct == null ? "—" : (m.impact_pct * 100).toFixed(2)}</td><td>${esc(m.impact_status)}</td><td class="num">${money(m.unrealised_pnl)}</td><td class="small muted">${esc((m.notes || []).join("; "))}</td></tr>`).join("") +
    `</tbody></table><div class="small muted">flags: ${(rep.flags || []).map(f => badge(f, "warn")).join(" ") || "none"} · report computed ${ago(c.report_computed_ms)}</div>`
    : `<div class="muted">no approved report yet (Tier 2 not run)</div>`;
  let tv = null; try { tv = await api(`/api/candidates/${addr}/trades?limit=200`); } catch (e) {}
  if (!tv) { $("#w-banner").innerHTML = "No public fills held for this wallet yet — the trade view appears after evaluation."; ["#w-rts", "#w-pos", "#w-fills"].forEach(s => ($(s).innerHTML = "")); }
  else {
    const b = tv.banner;
    $("#w-banner").innerHTML = `<b>What these trades are:</b> ${esc(b.source)}, <b>${when(b.fills_from_ms)} → ${when(b.fills_to_ms)}</b>, ${b.perp_fills} perp fills · completeness <b>${esc(b.completeness)}</b> · ${esc(b.scope)} · ${esc(b.reconciliation || "live reconciliation not recorded")} · <i>${esc(b.pnl_caption)}</i>` +
      (b.coverage_notes.length ? `<div class="small">${b.coverage_notes.map(esc).join(" · ")}</div>` : "");
    $("#w-rts").innerHTML = `<table><thead><tr><th>coin</th><th>dir</th><th>opened</th><th>closed</th><th>status</th><th>fills</th><th>realised $</th><th>fees $</th><th>net $</th><th></th></tr></thead><tbody>` +
      tv.round_trips.slice(0, 300).map(r => `<tr><td>${esc(r.coin)}</td><td>${r.direction > 0 ? "long" : "short"}</td><td class="small">${when(r.open_ms)}</td><td class="small">${when(r.close_ms)}</td><td>${esc(r.status)}</td><td class="num">${r.fills}</td><td class="num">${money(r.closed_pnl)}</td><td class="num">${money(-r.fees)}</td><td class="num">${money(r.net_pnl)}</td><td class="small muted">${r.opened_before_data ? "opened before data" : ""}</td></tr>`).join("") + `</tbody></table>`;
    $("#w-pos").innerHTML = tv.open_positions.length ? `<table><thead><tr><th>coin</th><th>size</th><th>avg entry</th><th>mark</th></tr></thead><tbody>` +
      tv.open_positions.map(p => `<tr><td>${esc(p.coin)}</td><td class="num">${p.size}</td><td class="num">${p.entry_known ? p.avg_entry : '<span class="muted">unknown (entry before data)</span>'}</td><td class="num">${p.mark ?? "—"}</td></tr>`).join("") + `</tbody></table>` : `<div class="muted">flat</div>`;
    $("#w-fills-n").textContent = `showing ${tv.fills.length} of ${tv.fills_total}, newest first`;
    $("#w-fills").innerHTML = `<table><thead><tr><th>time</th><th>coin</th><th>dir</th><th>side</th><th>px</th><th>sz</th><th>startPosition</th><th>closedPnl</th><th>fee</th><th>tid</th></tr></thead><tbody>` +
      tv.fills.map(f => `<tr><td class="small">${when(f.time_ms)}</td><td>${esc(f.coin)}</td><td>${esc(f.dir)}</td><td>${f.side}</td><td class="num">${f.px}</td><td class="num">${f.sz}</td><td class="num">${f.start_position}</td><td class="num">${money(f.closed_pnl)}</td><td class="num">${f.fee}</td><td class="small muted">${f.tid}</td></tr>`).join("") + `</tbody></table>`;
  }
  $("#w-events").innerHTML = `<table><thead><tr><th>time</th><th>kind</th><th>from</th><th>to</th><th>actor</th><th>detail</th></tr></thead><tbody>` +
    c.events.map(e => `<tr><td class="small">${when(e.time_ms)}</td><td>${esc(e.kind)}</td><td>${esc(e.from_value)}</td><td>${esc(e.to_value)}</td><td>${esc(e.actor)}</td><td class="small muted">${esc(e.detail)}</td></tr>`).join("") + `</tbody></table>`;
}

// ---- compare ----------------------------------------------------------------------------------
async function loadCompare() {
  const addrs = [...selected];
  if (!addrs.length) return ($("#cmp").innerHTML = `<div class="muted">Nothing selected.</div>`);
  const rows = await api("/api/candidates/compare?addresses=" + addrs.join(","));
  const metric = (r, basis, k, fmt) => { const m = r[basis]; if (!m) return "—"; const v = m[k]; return v == null ? "—" : (fmt ? fmt(v) : esc(v)); };
  const lines = [["entity", r => roleBadges(r) + (r.performance_scope ? " " + badge("scope: " + r.performance_scope, r.performance_scope === "vault" ? "ok" : "") : "")],
    ["status", r => badge(r.status, "warn") + " " + badge(r.evidence_level, r.evidence_level === "adequate" ? "ok" : "warn")],
    ["decision", r => esc(r.decision)], ["why next", r => `<span class="small">${esc(r.priority_reasons)}</span>`],
    ["— Tier 1 (proxy) —", () => ""], ["account age (weeks)", r => metric(r, "tier1", "account_age_weeks")], ["active months", r => metric(r, "tier1", "months_active")],
    ["positive-month share", r => metric(r, "tier1", "positive_month_share", pct)], ["best-month share", r => metric(r, "tier1", "best_month_share", pct)], ["max drawdown $", r => metric(r, "tier1", "max_drawdown_usd", money)],
    ["— Tier 2 (fills, approved) —", () => ""], ["active months", r => metric(r, "tier2", "months_active")], ["positive-month share", r => metric(r, "tier2", "positive_month_share", pct)],
    ["best-month share", r => metric(r, "tier2", "best_month_share", pct)], ["closed round trips", r => metric(r, "tier2", "round_trips_total")], ["net $", r => metric(r, "tier2", "net_total", money)],
    ["worst month $", r => metric(r, "tier2", "worst_month", money)], ["max drawdown $", r => metric(r, "tier2", "max_drawdown_usd", money)], ["last 3 months $", r => metric(r, "tier2", "recent_3m_net", money)],
    ["repeatability (approved)", r => r.approved ? esc(r.approved.repeatability) : "—"], ["early edge (approved)", r => r.approved ? esc(r.approved.early_edge) : "—"], ["completeness", r => r.approved ? esc(r.approved.completeness) : "—"]];
  $("#cmp").innerHTML = `<table><thead><tr><th></th>${rows.map(r => `<th><a href="#wallet/${esc(r.address)}"><code>${esc(short(r.address))}</code></a></th>`).join("")}</tr></thead><tbody>` +
    lines.map(([label, fn]) => `<tr><th>${esc(label)}</th>${rows.map(r => `<td>${fn(r)}</td>`).join("")}</tr>`).join("") + `</tbody></table>`;
}

// ---- runs -------------------------------------------------------------------------------------
async function loadRuns() {
  const r = await api("/api/runs");
  $("#runs").innerHTML = `<p>Today: Tier 1 <b>${r.today.tier1_done}</b> · Tier 2 <b>${r.today.tier2_done}</b> (caps are configured in the environment; a cap being hit is logged, never silent).</p>
    <h3>Pipeline runs</h3><table><thead><tr><th>started</th><th>runtime</th><th>tier0</th><th>tier1</th><th>tier2</th><th>failures</th><th>API weight</th><th>backlog</th><th>cap hit</th></tr></thead><tbody>` +
    r.pipeline_runs.map(x => `<tr><td class="small">${when(x.started_ms)}</td><td class="num">${x.detail.runtime_s ?? "—"}s</td><td class="num">${x.detail.tier0 ?? "—"}</td><td class="num">${x.detail.tier1 ?? "—"}</td><td class="num">${x.detail.tier2 ?? "—"}</td><td class="num">${x.failures}</td><td class="num">${x.api_weight}</td><td class="small">${esc(JSON.stringify(x.detail.backlog || {}))}</td><td>${x.cap_hit ? badge((x.detail.cap_hit || []).join(","), "warn") : ""}</td></tr>`).join("") +
    `</tbody></table><h3>Stream runs</h3><table><thead><tr><th>started</th><th>ended</th><th>coins</th><th>frames</th><th>trades</th><th>sightings</th><th>reconnects</th><th>errors</th></tr></thead><tbody>` +
    r.stream_runs.map(x => `<tr><td class="small">${when(x.started_ms)}</td><td class="small">${when(x.ended_ms)}</td><td title="${esc(x.coins.join(", "))}">${x.coins.length} (${Object.values(x.coin_sources).filter(v => v.includes("top30")).length} top30, ${Object.values(x.coin_sources).filter(v => v.includes("seed")).length} seed)</td><td class="num">${x.frames}</td><td class="num">${x.trades}</td><td class="num">${x.sightings}</td><td class="num">${x.reconnects}</td><td class="small muted">${(x.errors || []).map(esc).join("<br>")}</td></tr>`).join("") + `</tbody></table>`;
}

route();
