// Wallet Finder — presentation layer. Plain-English summaries come from the API's `summary` block, which is
// derived only from stored fields. Exact figures live under "More detail". Actions are unchanged:
// decision select, Evaluate next (queue), reverse (unscreen), add by address, reload.
const $ = (s, r = document) => r.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const short = w => w ? w.slice(0, 6) + "…" + w.slice(-4) : "";
const usd = v => v == null ? "—" : (v < 0 ? "−" : "") + "$" + Math.abs(Math.round(v)).toLocaleString();
const money = v => v == null ? "—" : `<span class="${v < 0 ? "neg" : "pos"}">${v >= 0 ? "+" : ""}${usd(v)}</span>`;
const pct = v => v == null ? "—" : Math.round(v * 100) + "%";
const when = ms => ms ? new Date(ms).toLocaleString() : "—";
const ago = ms => { if (ms == null) return "—"; const m = Math.max(0, Math.round((Date.now() - ms) / 60000)); return m < 120 ? `${m} min ago` : m < 2880 ? `${Math.round(m / 60)} h ago` : `${Math.round(m / 1440)} days ago`; };
const monthName = m => { const [y, mo] = m.split("-"); return new Date(Date.UTC(+y, +mo - 1, 1)).toLocaleString(undefined, {month: "short", year: "2-digit"}); };
const selected = new Set();

async function api(path, opts = {}) {
  const r = await fetch(path, {headers: {"Content-Type": "application/json"}, ...opts});
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(body.detail || body.error || `${r.status}`);
  return body;
}
function toast(msg, bad = false) {
  const t = $("#toast"); t.textContent = msg; t.hidden = false; t.style.borderColor = bad ? "var(--red)" : "var(--border)"; t.style.color = bad ? "var(--red)" : "var(--text)";
  clearTimeout(t._h); t._h = setTimeout(() => (t.hidden = true), 6000);
}

// ---- inline SVG charts (no dependency) ----------------------------------------------------------
const HATCH = `<defs><pattern id="hatch" width="4" height="4" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="2" height="4" fill="#8d95a3"/></pattern></defs>`;
function strip(series, estimate) {
  if (!series || !series.length) return `<div class="muted small">no monthly results yet</div>`;
  const W = 360, H = 44, n = series.length, bw = Math.max(2, Math.floor(W / n) - 1);
  const max = Math.max(...series.map(([, v]) => Math.abs(v)), 1e-9), mid = H / 2;
  const bars = series.map(([m, v], i) => {
    const h = Math.max(1, Math.abs(v) / max * (mid - 2)), x = i * (W / n), y = v >= 0 ? mid - h : mid;
    return `<rect class="bar ${estimate ? "est" : (v >= 0 ? "up" : "down")}" x="${x}" y="${y}" width="${bw}" height="${h}"><title>${esc(monthName(m))}: ${esc(usd(v))}</title></rect>`;
  }).join("");
  return `<svg class="strip" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="monthly results">${HATCH}<line class="axis" x1="0" x2="${W}" y1="${mid}" y2="${mid}"/>${bars}</svg>`;
}
function chart(series, estimate) {
  if (!series || !series.length) return `<div class="muted">No monthly results to chart yet.</div>`;
  const W = 900, H = 240, padL = 60, padR = 16, padT = 10, padB = 28, n = series.length;
  const iw = W - padL - padR, ih = H - padT - padB, bw = Math.max(2, iw / n - 2);
  let cum = 0; const cumv = series.map(([, v]) => (cum += v));
  const lo = Math.min(0, ...series.map(([, v]) => v), ...cumv), hi = Math.max(0, ...series.map(([, v]) => v), ...cumv) || 1;
  const y = v => padT + (hi - v) / (hi - lo || 1) * ih, x = i => padL + i * (iw / n);
  const bars = series.map(([m, v], i) => `<rect class="bar ${estimate ? "est" : (v >= 0 ? "up" : "down")}" x="${x(i)}" y="${Math.min(y(v), y(0))}" width="${bw}" height="${Math.max(1, Math.abs(y(v) - y(0)))}"><title>${esc(monthName(m))}: ${esc(usd(v))}</title></rect>`).join("");
  const line = `<polyline class="cum" points="${cumv.map((c, i) => `${x(i) + bw / 2},${y(c)}`).join(" ")}"><title>running total</title></polyline>`;
  const ticks = [lo, 0, hi].filter((v, i, a) => a.indexOf(v) === i).map(v => `<text class="tick" x="${padL - 6}" y="${y(v) + 3}" text-anchor="end">${esc(usd(v))}</text><line class="axis" x1="${padL}" x2="${W - padR}" y1="${y(v)}" y2="${y(v)}"/>`).join("");
  const step = Math.ceil(n / 9), labels = series.map(([m], i) => i % step ? "" : `<text class="tick" x="${x(i) + bw / 2}" y="${H - 8}" text-anchor="middle">${esc(monthName(m))}</text>`).join("");
  return `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="monthly net results with running total">${HATCH}${ticks}${bars}${line}${labels}</svg>
    <div class="muted small">Bars: each month's net result${estimate ? " (hatched = estimate)" : ""}. Line: running total over the period shown.</div>`;
}

// ---- routing ----------------------------------------------------------------------------------
function route() {
  const [view, arg] = (location.hash || "#manager").slice(1).split("/");
  document.querySelectorAll("main > section").forEach(s => (s.hidden = true));
  document.querySelectorAll("nav a").forEach(a => a.classList.toggle("active", a.dataset.view === view));
  if (view === "manager") { $("#view-manager").hidden = false; loadManager(); }
  else if (view === "wallet" && arg) { $("#view-wallet").hidden = false; loadWallet(arg); }
  else if (view === "compare") { $("#view-compare").hidden = false; loadCompare(); }
  else if (view === "runs") { $("#view-runs").hidden = false; loadRuns(); }
  else if (view === "candidates") { $("#view-candidates").hidden = false; loadCandidates(); }
  else { location.hash = "#manager"; }
}
window.addEventListener("hashchange", route);

// ---- shared summary renderers ---------------------------------------------------------------------
function consistencyText(s) {
  const c = s.consistency;
  if (c.label == null) return `<span class="muted">Not enough results to say — ${esc(c.reason)}.</span>`;
  return `Positive in <b>${esc(c.label)}</b> months (${c.positive} of ${c.months}, ${pct(c.share)}).`;
}
function concentrationText(s) {
  const c = s.concentration;
  if (c.label == null) return `<span class="muted">Largest month's share of gains: not meaningful — ${esc(c.reason)}.</span>`;
  return `Gains <b>${esc(c.label)}</b>: the largest month was ${pct(c.share)} of all gains.`;
}
function decisionControl(c) {
  const opts = ["undecided", "shortlisted", "watching", "rejected"].map(d => `<option ${c.decision === d ? "selected" : ""}>${d}</option>`).join("");
  return `<label class="small muted">My decision <select data-decide="${esc(c.address)}">${opts}</select></label>`;
}
function actionsFor(c) {
  const q = c.status !== "evaluating" ? `<button class="tiny secondary" data-queue="${esc(c.address)}">Evaluate next</button>` : "";
  const u = c.status === "screened_out" ? `<button class="tiny secondary" data-unscreen="${esc(c.address)}">reverse</button>` : "";
  return `<div class="actions">${decisionControl(c)} ${q} ${u}</div>`;
}
function whyText(why) {
  return (why || []).map(w => {
    if (w.source === "ws_trades") return `seen trading ${esc(Object.entries(w.coins).map(([c, n]) => `${c}×${n}`).join(", "))} (${w.count} sightings, ${when(w.first_ms)} → ${when(w.last_ms)})` + (w.seed_counterparties.length ? `; counterparty of seed ${w.seed_counterparties.map(short).join(", ")}` : "");
    if (w.source === "vault") return `listed as the manager of vault(s): ${w.vaults.map(v => `${esc(v.name || v.vault)} (tvl ${esc(v.tvl)}${v.is_closed ? ", closed" : ""})`).join("; ")}`;
    if (w.source === "vault_address") return `listed as a vault in the public vault list`;
    if (w.source === "manual") return `added by you: ${esc(w.notes.join("; "))}`;
    return esc(w.source);
  }).map(t => `<div>${t}</div>`).join("");
}
function metricsDl(m) {
  if (!m) return `<div class="muted">none</div>`;
  const rows = [["basis", m.basis], ["scope", m.scope], ["active months", m.months_active], ["months spanned", m.months_spanned], ["activity ratio (active ÷ spanned)", m.activity_ratio],
    ["positive-month share", pct(m.positive_month_share)], ["largest month's share of gains", m.best_month_share == null ? (m.best_month_share_note || "n/a") : pct(m.best_month_share)],
    ["gains total", usd(m.gains_total)], ["losses total", usd(m.losses_total)], ["net total", usd(m.net_total)], ["best month", usd(m.best_month)], ["worst month", usd(m.worst_month)],
    ["largest drop from a peak (max drawdown)", usd(m.max_drawdown_usd)], ["current distance below peak", usd(m.drawdown_now_usd)], ["last 3 months net", usd(m.recent_3m_net)], ["earlier months net", usd(m.prior_net)],
    ["complete trades (round trips)", m.round_trips_total], ["trades per active month", m.round_trips_per_active_month], ["evidence level", m.evidence_level], ["evidence note", m.evidence_note],
    ["history completeness", m.completeness], ["account age (weeks)", m.account_age_weeks], ["account value (all dexes)", usd(m.account_value_usd)], ["may include vault P&L", m.may_include_vault_pnl], ["note", m.proxy_note || m.scope_note]];
  return "<dl>" + rows.filter(([, v]) => v !== undefined).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v ?? "—")}</dd>`).join("") + "</dl>";
}

// ---- candidates ---------------------------------------------------------------------------------
async function loadCandidates() {
  const q = new URLSearchParams();
  if ($("#f-checked").value) q.set("status", $("#f-checked").value);
  if ($("#f-decision").value) q.set("decision", $("#f-decision").value);
  const type = $("#f-type").value;
  const [rows, counts] = await Promise.all([api("/api/candidates?" + q), api("/api/candidates/counts")]);
  const bs = counts.by_status || {};
  $("#counts").textContent = `${counts.total.toLocaleString()} candidates · ${bs.evaluated || 0} fully checked · ${bs.queued || 0} waiting in the queue · ${(bs.tier1_pending || 0) + (bs.new || 0)} not checked yet · ${bs.no_perp_fills || 0} can't be checked`;
  const visible = rows.filter(c => !type || (type === "wallet" ? !c.roles.length || c.roles.every(r => r === "personal_wallet") : c.roles.includes(type)));
  $("#cards").innerHTML = visible.map(card).join("") || `<div class="muted">No candidates match these filters.</div>`;
}
function card(c) {
  const s = c.summary, p = s.performance, est = p.basis === "estimate";
  return `<article class="card">
    <div class="who">
      <div><label><input type="checkbox" data-sel="${esc(c.address)}" ${selected.has(c.address) ? "checked" : ""}> <span class="title">${esc(s.identity.title)}</span></label>
        <a class="addr" href="#wallet/${esc(c.address)}"><code>${esc(short(c.address))}</code> · open</a></div>
      <div class="small muted">${esc(s.identity.sentence)}</div>
    </div>
    <div class="block"><h4>Performance <span class="est-tag">${est ? "estimate" : p.basis === "trades" ? "from public trades" : ""}</span></h4>
      ${strip(p.series, est)}
      <p>${!p.series.length ? `<span class="muted">${esc(p.note || "")}</span>` : `Net result over ${p.months_active} month${p.months_active === 1 ? "" : "s"}: <span class="net">${money(p.net_total)}</span>`}</p></div>
    <div class="block"><h4>Consistency &amp; concentration</h4><p>${consistencyText(s)}</p><p>${concentrationText(s)}</p></div>
    <div class="block"><h4>Evidence</h4><p>${esc(s.evidence.headline)}.</p><p class="small muted">${esc(s.evidence.points[1] || s.evidence.points[0] || "")}</p></div>
    <div class="next"><div><b>Next:</b> ${esc(s.next_step.headline)} ${s.next_step.detail ? `<span class="muted small">${esc(s.next_step.detail)}</span>` : ""}${s.next_step.decision ? ` · <b>${esc(s.next_step.decision)}</b>` : ""}</div>${actionsFor(c)}</div>
    <details class="more" style="grid-column:1 / -1"><summary>More detail</summary><div class="inner">
      <h3>How it entered</h3>${whyText(c.why_entered)}
      <h3>Queue order (not quality)</h3><div>priority ${c.priority} — ${esc(c.priority_reasons)}</div>
      <h3>All evidence points</h3><ul>${s.evidence.points.map(x => `<li>${esc(x)}</li>`).join("")}</ul>
      <h3>Tier 1 · estimate from the exchange's weekly summary</h3>${metricsDl(c.tier1)}
      <h3>Tier 2 · from public trades</h3>${metricsDl(c.tier2)}
      <h3>Approved labels</h3>${c.approved ? `<dl><dt>repeatability</dt><dd>${esc(c.approved.repeatability)}</dd><dt>early edge</dt><dd>${esc(c.approved.early_edge)}</dd><dt>velocity</dt><dd>${esc(c.approved.velocity)}</dd><dt>months with Impact %</dt><dd>${esc(c.approved.months_with_impact_pct)}</dd><dt>flags</dt><dd>${esc((c.approved.flags || []).join("; ") || "none")}</dd></dl>` : `<div class="muted">no approved report yet</div>`}
      <h3>Record</h3><dl><dt>status</dt><dd>${esc(c.status)}</dd><dt>evidence level (stored)</dt><dd>${esc(c.evidence_level)}</dd><dt>roles</dt><dd>${esc(c.roles.join(", ") || "—")}</dd><dt>profile</dt><dd>${esc(c.profile || "—")}</dd><dt>first seen</dt><dd>${when(c.first_seen_ms)}</dd><dt>last seen</dt><dd>${when(c.last_seen_ms)}</dd>${c.last_error ? `<dt>last error</dt><dd>${esc(c.last_error)}</dd>` : ""}</dl>
    </div></details>
  </article>`;
}
$("#cards").addEventListener("change", async ev => {
  const sel = ev.target.closest("input[data-sel]");
  if (sel) { sel.checked ? selected.add(sel.dataset.sel) : selected.delete(sel.dataset.sel); return; }
  const d = ev.target.closest("select[data-decide]");
  if (d) {
    const note = d.value === "undecided" ? "" : (prompt(`Note for "${d.value}" (optional):`, "") ?? "");
    try { await api("/api/candidates/decide", {method: "POST", body: JSON.stringify({address: d.dataset.decide, decision: d.value, note})}); toast(`${short(d.dataset.decide)} → ${d.value}`); loadCandidates(); }
    catch (e) { toast(e.message, true); }
  }
});
$("#cards").addEventListener("click", async ev => {
  const q = ev.target.closest("button[data-queue]"), u = ev.target.closest("button[data-unscreen]");
  try {
    if (q) { await api(`/api/candidates/${q.dataset.queue}/queue`, {method: "POST"}); toast("Queued for the next run (counts against the daily full-check cap)"); loadCandidates(); }
    if (u) { await api(`/api/candidates/${u.dataset.unscreen}/unscreen`, {method: "POST"}); toast("Reversed"); loadCandidates(); }
  } catch (e) { toast(e.message, true); }
});
["#f-checked", "#f-type", "#f-decision"].forEach(s => ($(s).onchange = loadCandidates));
$("#reload").onclick = loadCandidates;
$("#add-manual").onsubmit = async ev => {
  ev.preventDefault(); const f = new FormData(ev.target);
  try { await api("/api/candidates", {method: "POST", body: JSON.stringify({address: f.get("address"), note: f.get("note")})}); ev.target.reset(); toast("Added"); loadCandidates(); }
  catch (e) { toast(e.message, true); }
};

// ---- wallet page --------------------------------------------------------------------------------
async function loadWallet(addr) {
  let c; try { c = await api(`/api/candidates/${addr}`); } catch (e) {
    let w; try { w = await api(`/api/wallets/${addr}`); } catch (e2) { return toast(e.message, true); }
    return renderTrackedWallet(addr, w);
  }
  const s = c.summary, p = s.performance, est = p.basis === "estimate", d = s.dependability;
  const links = c.links || {as_vault: [], as_leader: []};
  const linkHtml = [...links.as_vault.map(v => `Managed by <a href="#wallet/${esc(v.leader)}"><code>${esc(short(v.leader))}</code></a>${v.followers != null ? ` · ${v.followers} depositors` : ""}${v.leader_fraction != null ? ` · manager holds ${Math.round(v.leader_fraction * 100)}%` : ""}`),
                    ...links.as_leader.map(v => `Manages vault <a href="#wallet/${esc(v.vault)}"><code>${esc(v.name || short(v.vault))}</code></a>`)].map(x => `<div class="small">${x}</div>`).join("");
  $("#w-summary").innerHTML = `
    <div class="lead">${esc(s.identity.title)} <code>${esc(short(addr))}</code></div>
    <p>${esc(s.identity.sentence)}</p>${linkHtml}
    <div class="summary-grid">
      <div class="full"><h3>How it has performed <span class="est-tag muted small">${est ? "— estimate from the exchange's weekly summary" : p.basis === "trades" ? "— based on its public trades" : ""}</span></h3>
        ${chart(p.series, est)}
        <p>${!p.series.length ? esc(p.note || "") : `<span class="stat">Net result: <b>${money(p.net_total)}</b> over ${p.months_active} completed month${p.months_active === 1 ? "" : "s"}</span><span class="stat">Best month: <b>${money(p.best_month)}</b></span><span class="stat">Worst month: <b>${money(p.worst_month)}</b></span>`}</p></div>
      <div><h3>How dependable it looks</h3>
        <p>${consistencyText(s)}</p><p>${concentrationText(s)}</p>
        <p>${d.max_drawdown_usd == null ? `<span class="muted">Largest drop from a peak: not available.</span>` : `Largest drop from a peak (the "drawdown"): <b>${usd(d.max_drawdown_usd)}</b>${d.drawdown_now_usd > 0 ? `; currently <b>${usd(d.drawdown_now_usd)}</b> below its best point.` : "; currently at or near its best point."}`}</p>
        <p class="muted small">The current month is not counted until it ends.</p></div>
      <div><h3>What the evidence does and doesn't tell us</h3><ul class="limits">${s.evidence.points.map(x => `<li>${esc(x)}</li>`).join("") || "<li>No evidence yet.</li>"}</ul></div>
      <div class="full"><h3>What happens next</h3><p><b>${esc(s.next_step.headline)}</b> ${s.next_step.detail ? esc(s.next_step.detail) : ""}${s.next_step.decision ? ` · ${esc(s.next_step.decision)}` : ""}</p>${actionsFor(c)}</div>
    </div>`;
  $("#w-summary").querySelector("select[data-decide]").onchange = async ev => {
    const note = ev.target.value === "undecided" ? "" : (prompt(`Note for "${ev.target.value}" (optional):`, c.decision_note || "") ?? "");
    try { await api("/api/candidates/decide", {method: "POST", body: JSON.stringify({address: addr, decision: ev.target.value, note})}); toast("Saved"); loadWallet(addr); } catch (e) { toast(e.message, true); }
  };
  const qb = $("#w-summary").querySelector("button[data-queue]"); if (qb) qb.onclick = async () => { try { await api(`/api/candidates/${addr}/queue`, {method: "POST"}); toast("Queued"); loadWallet(addr); } catch (e) { toast(e.message, true); } };
  const ub = $("#w-summary").querySelector("button[data-unscreen]"); if (ub) ub.onclick = async () => { try { await api(`/api/candidates/${addr}/unscreen`, {method: "POST"}); toast("Reversed"); loadWallet(addr); } catch (e) { toast(e.message, true); } };

  // ---- More detail: every existing table and exact figure, unchanged
  let tv = null; try { tv = await api(`/api/candidates/${addr}/trades?limit=200`); } catch (e) {}
  const rep = c.report;
  $("#w-detail").innerHTML = `
    <h3>How it entered</h3>${whyText(c.why_entered)}<div class="small muted">queue priority ${c.priority} (order only, not quality) — ${esc(c.priority_reasons)}</div>
    <h3>Tier 1 · estimate from the exchange's weekly summary ${c.tier1_fetched_ms ? `<span class="muted small">(fetched ${ago(c.tier1_fetched_ms)})</span>` : ""}</h3>${metricsDl(c.tier1)}
    <h3>Tier 2 · from public trades ${c.tier2_computed_ms ? `<span class="muted small">(computed ${ago(c.tier2_computed_ms)})</span>` : ""}</h3>${metricsDl(c.tier2)}
    <h3>Approved monthly table</h3>${rep ? `<div class="scroll"><table><thead><tr><th>month</th><th>data</th><th>fills</th><th>complete trades</th><th>win %</th><th>net $</th><th>impact % (gain vs money at risk)</th><th>impact status</th><th>unrealised $</th><th>notes</th></tr></thead><tbody>` +
      rep.months.map(m => `<tr><td>${m.month}</td><td>${m.data_status}</td><td class="num">${m.fills}</td><td class="num">${m.trades}</td><td class="num">${m.win_rate == null ? "—" : pct(m.win_rate)}</td><td class="num">${money(m.net_pnl)}</td><td class="num">${m.impact_pct == null ? "—" : (m.impact_pct * 100).toFixed(2)}</td><td>${esc(m.impact_status)}</td><td class="num">${money(m.unrealised_pnl)}</td><td class="small muted">${esc((m.notes || []).join("; "))}</td></tr>`).join("") +
      `</tbody></table></div><div class="small muted">approved labels: repeatability ${esc(rep.repeatability?.label)}, early edge ${esc(rep.early_edge?.label)}, velocity ${esc(rep.velocity?.label)}; flags: ${(rep.flags || []).map(esc).join("; ") || "none"}; report computed ${ago(c.report_computed_ms)}</div>` : `<div class="muted">no approved report yet (full check not run)</div>`}
    ${tv ? `<h3>Trades</h3><div class="banner"><b>What these trades are:</b> ${esc(tv.banner.source)}, ${when(tv.banner.fills_from_ms)} → ${when(tv.banner.fills_to_ms)}, ${tv.banner.perp_fills} perp fills · lifetime history <b>${esc(tv.banner.completeness)}</b> · ${esc(tv.banner.scope)} · ${esc(tv.banner.reconciliation || "live reconciliation not recorded")} · <i>${esc(tv.banner.pnl_caption)}</i>
      <div class="small"><span class="pill ${tv.banner.fill_coverage.state === "complete" ? "ok" : tv.banner.fill_coverage.state === "incomplete" ? "warn" : ""}">${esc(tv.banner.fill_coverage.state.replace("_", " "))}</span> ${esc(tv.banner.fill_coverage.text)}${tv.banner.fill_coverage.covered_from_ms ? ` Queried ${when(tv.banner.fill_coverage.covered_from_ms === 0 ? tv.banner.fills_from_ms : tv.banner.fill_coverage.covered_from_ms)} → ${when(tv.banner.fill_coverage.covered_to_ms)}.` : ""}</div>${tv.banner.coverage_notes.length ? `<div class="small">${tv.banner.coverage_notes.map(esc).join(" · ")}</div>` : ""}</div>
      <h3>Complete trades (round trips)</h3><div class="scroll"><table><thead><tr><th>coin</th><th>direction</th><th>opened</th><th>closed</th><th>status</th><th>fills</th><th>realised $</th><th>fees $</th><th>net $</th><th></th></tr></thead><tbody>${tv.round_trips.slice(0, 300).map(r => `<tr><td>${esc(r.coin)}</td><td>${r.direction > 0 ? "long" : "short"}</td><td class="small">${when(r.open_ms)}</td><td class="small">${when(r.close_ms)}</td><td>${esc(r.status)}</td><td class="num">${r.fills}</td><td class="num">${money(r.closed_pnl)}</td><td class="num">${money(-r.fees)}</td><td class="num">${money(r.net_pnl)}</td><td class="small muted">${r.opened_before_data ? "opened before our data starts" : ""}</td></tr>`).join("")}</tbody></table></div>
      <h3>Open positions</h3>${tv.open_positions.length ? `<table><thead><tr><th>coin</th><th>size</th><th>average entry</th><th>mark</th></tr></thead><tbody>${tv.open_positions.map(p => `<tr><td>${esc(p.coin)}</td><td class="num">${p.size}</td><td class="num">${p.entry_known ? p.avg_entry : '<span class="muted">unknown (entry before data)</span>'}</td><td class="num">${p.mark ?? "—"}</td></tr>`).join("")}</tbody></table>` : `<div class="muted">none open</div>`}
      <h3>Raw fills <span class="muted small">showing ${tv.fills.length} of ${tv.fills_total}, newest first</span></h3><div class="scroll"><table><thead><tr><th>time</th><th>coin</th><th>dir</th><th>side</th><th>px</th><th>sz</th><th>startPosition</th><th>closedPnl</th><th>fee</th><th>tid</th></tr></thead><tbody>${tv.fills.map(f => `<tr><td class="small">${when(f.time_ms)}</td><td>${esc(f.coin)}</td><td>${esc(f.dir)}</td><td>${f.side}</td><td class="num">${f.px}</td><td class="num">${f.sz}</td><td class="num">${f.start_position}</td><td class="num">${money(f.closed_pnl)}</td><td class="num">${f.fee}</td><td class="small muted">${f.tid}</td></tr>`).join("")}</tbody></table></div>` : `<h3>Trades</h3><div class="muted">No public trades held for this address yet — they are fetched during the full check.</div>`}
    <h3>History</h3><div class="scroll"><table><thead><tr><th>time</th><th>kind</th><th>from</th><th>to</th><th>by</th><th>detail</th></tr></thead><tbody>${c.events.map(e => `<tr><td class="small">${when(e.time_ms)}</td><td>${esc(e.kind)}</td><td>${esc(e.from_value)}</td><td>${esc(e.to_value)}</td><td>${esc(e.actor)}</td><td class="small muted">${esc(e.detail)}</td></tr>`).join("")}</tbody></table></div>`;
}


// A wallet tracked since before discovery (added by hand): no candidate record, only its approved report.
function renderTrackedWallet(addr, w) {
  const rep = w.report || {}, r = rep.repeatability || {}, isum = rep.impact_summary || {};
  $("#w-summary").innerHTML = `<div class="lead">Tracked wallet <code>${esc(short(addr))}</code></div>
    <p>Added by hand before discovery existed; it is not a discovery. Figures come from its public trades.</p>
    <p>Net result over ${isum.active_months ?? "—"} active months: ${money(isum.total_net_pnl_usd)} · measured months (Impact %): <b>${r.calculable_months ?? 0}</b> of 6 needed · approved label: <b>${esc(r.label || "—")}</b> <span class="muted">(${esc(r.reason || "")})</span></p>
    <p class="muted small">Decisions (shortlist / watch / reject) are only available for wallets in the discovery pool; add this address on the Pool page to use them.</p>`;
  $("#w-detail").innerHTML = monthTable(rep) + `<div class="small muted">flags: ${(rep.flags || []).map(esc).join("; ") || "none"}; report computed ${ago(w.computed_ms)}</div>`;
}
function monthTable(rep) {
  if (!rep || !rep.months) return `<div class="muted">no approved report yet (full check not run)</div>`;
  return `<h3>Approved monthly table</h3><div class="scroll"><table><thead><tr><th>month</th><th>data</th><th>fills</th><th>complete trades</th><th>win %</th><th>net $</th><th>impact % (gain vs money at risk)</th><th>impact status</th><th>unrealised $</th><th>notes</th></tr></thead><tbody>` +
    rep.months.map(m => `<tr><td>${m.month}</td><td>${m.data_status}</td><td class="num">${m.fills}</td><td class="num">${m.trades}</td><td class="num">${m.win_rate == null ? "—" : pct(m.win_rate)}</td><td class="num">${money(m.net_pnl)}</td><td class="num">${m.impact_pct == null ? "—" : (m.impact_pct * 100).toFixed(2)}</td><td>${esc(m.impact_status)}</td><td class="num">${money(m.unrealised_pnl)}</td><td class="small muted">${esc((m.notes || []).join("; "))}</td></tr>`).join("") + `</tbody></table></div>`;
}

// ---- Wallet Manager -----------------------------------------------------------------------------
const IMPROVES = {collection: "Normal data collection", fix: "Code / data fix", decision: "Your decision", none: "Cannot improve"};
function mstrip(months) {
  if (!months || !months.length) return `<div class="muted small">no monthly results yet</div>`;
  const W = 360, H = 44, n = months.length, bw = Math.max(2, Math.floor(W / n) - 1);
  const max = Math.max(...months.map(m => Math.abs(m[1])), 1e-9), mid = H / 2;
  const bars = months.map(([mo, v, st, ip], i) => {
    const h = Math.max(1, Math.abs(v) / max * (mid - 2)), x = i * (W / n), y = v >= 0 ? mid - h : mid, measured = st === "ok" || st === "approximate";
    return `<rect class="bar ${v >= 0 ? "up" : "down"} ${measured ? "" : "faint"}" x="${x}" y="${y}" width="${bw}" height="${h}"><title>${esc(monthName(mo))}: ${esc(usd(v))}${measured ? ` · Impact ${(ip * 100).toFixed(2)}%${st === "approximate" ? " (approximate)" : ""}` : ` · not measurable (${esc(st)})`}</title></rect>`;
  }).join("");
  return `<svg class="strip" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="monthly results"><line class="axis" x1="0" x2="${W}" y1="${mid}" y2="${mid}"/>${bars}</svg>
    <div class="muted small">Solid bars = months with a measurable Impact %; faint = months that count in dollars only.</div>`;
}
function fitHtml(f) {
  const pill = f.status !== "ok" ? `<span class="pill">${esc(f.status === "pending_assets" ? "waiting for asset list" : f.status === "no_equity" ? "enter equity" : "no recent trades")}</span>`
    : `<span class="pill ${f.band === "most" ? "ok" : f.band === "about half" ? "warn" : "bad"}">${esc(f.band)} copyable</span>${f.small_sample ? `<span class="pill warn">small sample</span>` : ""}`;
  return `<h4>Equity fit ${pill}</h4><p>${esc(f.text)}</p><p class="muted small">${esc(f.caveat)}${f.status === "ok" ? ` Window: last ${f.window_days} days to ${when(f.to_ms)}; asset list from ${when(f.assets_fetched_ms)}.` : ""}</p>`;
}
function fitPill(f) {
  if (f.status === "ok") return `<span class="pill ${f.band === "most" ? "ok" : f.band === "about half" ? "warn" : "bad"}">${esc(f.band)} copyable</span>${f.small_sample ? `<span class="pill warn">small sample</span>` : ""}`;
  return `<span class="pill">${esc(f.status === "pending_assets" ? "pending asset list" : f.status === "no_equity" ? "enter equity" : "no recent trades")}</span>`;
}
function mrow(r, showRank) {
  const ev = r.evidence, cls = r.is_vault ? "vlt" : r.section === "recommended" ? "rec" : r.section === "promising" ? "prom" : r.section;
  const decide = r.candidate ? `<label class="small muted">My decision <select data-mdecide="${esc(r.address)}">${["undecided", "shortlisted", "watching", "rejected"].map(d => `<option ${r.decision === d ? "selected" : ""}>${d}</option>`).join("")}</select></label>` : `<span class="small muted">decisions available once it is in the pool</span>`;
  const months = Math.min(ev.calculable_months, 6);
  return `<article class="crow ${cls}">
    <div class="line">
      <div>${showRank && r.rank ? `<span class="rank">#${r.rank}${r.tied ? "=" : ""}</span> ` : ""}<b>${esc(r.title)}</b> <a href="#wallet/${esc(r.address)}"><code>${esc(short(r.address))}</code></a><div class="small muted">${esc(r.origin)}${r.legacy_unscoped ? ` · <span class="pill bad">unusable record</span>` : ""}</div></div>
      <div><span class="k">Net result (trades)</span><span class="v">${money(ev.net_total_usd)}</span><div class="small muted">${ev.median_pct != null ? `median Impact ${ev.median_pct >= 0 ? "+" : ""}${ev.median_pct.toFixed(2)}%/mo` : "no measurable month yet"}</div></div>
      <div><span class="k">Measured months</span><span class="v">${ev.calculable_months} of 6</span><div class="prog"><i style="width:${months / 6 * 100}%"></i></div><div class="small muted">${esc(ev.label || "")}</div></div>
      <div><span class="k">Equity fit</span>${fitPill(r.fit)}</div>
    </div>
    <p class="why1">${esc(r.reason.split(" Months that could not be measured")[0])}</p>
    ${r.vault_note ? `<div class="small" style="color:var(--c-vlt)">${esc(r.vault_note)}</div>` : ""}
    <details class="more"><summary>Details, evidence and actions</summary><div class="inner">
      <div><h4>Monthly results</h4>${mstrip(r.months)}${r.rank_note ? `<div class="small muted">${esc(r.rank_note)}</div>` : ""}</div>
      <div><h4>Repeatability (approved label)</h4><p class="small"><b>${esc(ev.label || "—")}</b> — ${esc(ev.label_reason || "")}${ev.approximate_months ? ` (${ev.approximate_months} approximate months)` : ""}${ev.positive_months != null && ev.calculable_months ? ` · positive in ${ev.positive_months} of ${ev.calculable_months}` : ""}</p>
        <h4>Evidence quality</h4>${ev.limitations.length ? `<ul class="small">${ev.limitations.map(x => `<li>${esc(x)}</li>`).join("")}</ul>` : `<p class="small">No limitations recorded.</p>`}${r.reason.includes(" Months that could not be measured") ? `<p class="small muted">Months that could not be measured${esc(r.reason.split(" Months that could not be measured")[1])}</p>` : ""}</div>
      <div><h4>Equity fit</h4><p class="small">${esc(r.fit.text)}</p><p class="muted small">${esc(r.fit.caveat)}${r.fit.status === "ok" ? ` Window: last ${r.fit.window_days} days to ${when(r.fit.to_ms)}; asset list from ${when(r.fit.assets_fetched_ms)}.` : ""}</p>
        <div class="foot">${decide} <a class="button tiny secondary" href="#wallet/${esc(r.address)}">Full evidence</a></div></div>
    </div></details>
  </article>`;
}
const HOW = {collection: ["⏳", "waiting for data"], fix: ["🔧", "needs a fix"], decision: ["✋", "your decision"], none: ["⛔", "cannot improve"]};
function stage(cls, n, title, drop, badge, pending) {
  const w = n == null ? 0 : Math.max(n > 0 ? 4 : 0, Math.min(100, n / stage.max * 100));
  return `<div class="stage ${cls} ${badge ? "block" : ""} ${pending ? "pend" : ""}">${badge ? `<span class="badge">${esc(badge)}</span>` : ""}<div class="n">${n == null ? "—" : n.toLocaleString()}</div><div class="t">${esc(title)}</div><div class="barw"><div class="bar" style="width:${w}%"></div></div><div class="d">${drop}</div></div>`;
}
async function loadManager() {
  const v = await api("/api/manager");
  const st = v.status, eq = v.equity, S = v.sections, V = v.vaults;
  $("#eq-value").textContent = eq.value == null ? "not entered" : "$" + Math.round(eq.value).toLocaleString();
  $("#equity-note").textContent = eq.value == null ? "" : `entered ${when(eq.time_ms)}${eq.history.length > 1 ? ` · ${eq.history.length} entries kept` : ""}`;
  $("#m-updated").textContent = `Evidence updated ${ago(st.evidence_updated_ms)} · ${st.tier2_cap_wallets != null ? `${st.tier2_cap_wallets} individual + ${st.tier2_cap_vaults} vault full checks a day` : `${st.tier2_cap} full checks a day`}`;
  const nV = V.would_qualify.length + V.promising.length + V.excluded.length + V.rejected.length;
  $("#dash-cards").innerHTML = [
    ["rec", "✅", S.recommended.length, "Recommended", "meet the approved bar (6 measured months, sustained)", "#m-recommended"],
    ["prom", "🟡", S.promising.length, "Promising", "individual wallets short of the bar", "#m-promising"],
    ["vlt", "🏦", nV, "Pooled vaults", `kept separate · ${st.vaults_would_qualify} would qualify · all blocked pending your vault-flow decision`, "#m-vaults"],
    ["exc", "⚪", S.excluded.length + S.rejected.length, "Excluded / rejected", `${S.excluded.length} ruled out or unusable · ${S.rejected.length} rejected by you`, "#m-excluded"],
  ].map(([c, ic, n, t, sub, href]) => `<div class="scard ${c}" data-go="${href}"><div class="t">${ic} ${esc(t)}</div><div class="n">${n}</div><div class="s">${esc(sub)}</div></div>`).join("");
  $("#dash-zero").innerHTML = S.recommended.length ? "" : `<div class="zero"><div class="big">0</div><div class="why"><b class="h">No wallet is recommended yet — none has ${st.bar_months} measured months.</b>
    The best so far has ${st.best_measured_months}. ${st.earliest_text ? `Earliest any could qualify: <b>${esc(st.earliest_text)}</b>, if it trades every month and its equity is read at each month start.` : ""} The bar has not been lowered to fill the list.</div>
    <div class="small">Measured month = a month with a reliable Impact %, which needs an equity reading within 6 h of the month start.</div></div>`;
  // funnel for individual wallets: found -> fully checked -> evidence-qualified -> fit your equity
  const found = st.candidates - (st.candidates - st.queued_individual - st.evaluated_individual) + st.hand_added;   // individual candidates + hand-added
  const foundInd = st.queued_individual + st.evaluated_individual + st.hand_added;
  stage.max = Math.max(foundInd, 1);
  const checked = st.individual_usable, qualified = S.recommended.length;
  const fitN = st.fit_suitable, fitPending = st.fit_suitable == null;
  const bottleneck = checked === 0 ? 1 : qualified === 0 ? 2 : fitPending ? 3 : (fitN === 0 ? 3 : null);
  $("#dash-funnel").innerHTML = `<div class="funnel">` +
    stage("", foundInd, "Found", `${st.queued_individual.toLocaleString()} waiting for a full check (≈${Math.ceil(st.queued_individual / Math.max(st.tier2_cap_wallets ?? st.tier2_cap, 1))} days at ${st.tier2_cap_wallets ?? st.tier2_cap}/day)`, bottleneck === 1 ? "bottleneck" : "") +
    stage("", checked, "Fully checked", `${st.evaluated_individual} via discovery · ${st.hand_added} added by hand`, bottleneck === 1 ? "bottleneck" : "") +
    stage("rec", qualified, "Evidence-qualified", `${checked - qualified} short of ${st.bar_months} measured months (best: ${st.best_measured_months})`, bottleneck === 2 ? "bottleneck" : "") +
    stage("rec", fitPending ? null : fitN, "Fit your equity", fitPending ? `pending: ${esc(st.fit_pending_reason || "")}` : qualified === 0 ? `nothing to assess until a wallet qualifies (fit is computed for all ${st.reports} reports; see each row)` : `${qualified - fitN} recommended but mostly too small to copy`, bottleneck === 3 ? "bottleneck" : "", fitPending) +
    `</div>`;
  $("#dash-funnel-vaults").innerHTML = `Pooled vaults (separate): ${st.queued_vault.toLocaleString()} waiting → <b>${st.vault_reports}</b> fully checked → <b>${st.vaults_would_qualify}</b> would qualify on evidence → recommendations <b>blocked</b> pending your vault-flow decision.`;
  // bottleneck tiles: the ones affecting someone, biggest first; everything in the table below
  window.__bottlenecks = Object.fromEntries(v.bottlenecks.map(b => [b.key, b.instruction]));
  const active = v.bottlenecks.filter(b => b.affected > 0 || b.improves_by === "decision").sort((a, b) => (b.improves_by === "decision") - (a.improves_by === "decision") || b.affected - a.affected).slice(0, 6);
  $("#dash-bott").innerHTML = active.map(b => `<div class="tile ${b.improves_by}" title="${esc(b.detail)}"><button type="button" class="copy" data-copy="${esc(b.key)}" title="Copy an instruction for Claude to investigate this blocker" aria-label="Copy investigation instruction for ${esc(b.short || b.blocker)}"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg><span class="done" hidden>Copied</span></button><div class="left"><div class="n">${b.affected.toLocaleString()}</div><div class="ic">${HOW[b.improves_by][0]}</div></div><div class="right"><div class="t">${esc(b.short || b.blocker)}</div><div class="how">${esc(HOW[b.improves_by][1])}</div><div class="m">${esc(b.missing)}</div></div></div>`).join("");
  $("#m-bottlenecks").innerHTML = `<table class="bott"><thead><tr><th>Blocker</th><th>Wallets affected</th><th>What is missing</th><th>How it improves</th><th>Next action</th></tr></thead><tbody>` +
    v.bottlenecks.map(b => `<tr><td><b>${esc(b.blocker)}</b><div class="small muted">${esc(b.detail)}</div></td><td class="num">${b.affected}</td><td>${esc(b.missing)}</td><td class="by"><span class="pill ${b.improves_by === "decision" ? "bad" : b.improves_by === "none" ? "" : b.improves_by === "fix" ? "warn" : "ok"}">${HOW[b.improves_by][0]} ${esc(HOW[b.improves_by][1])}</span></td><td class="small">${esc(b.action)}</td></tr>`).join("") + `</tbody></table>`;
  renderProvisional(v.provisional, st);
  $("#m-rec-count").textContent = S.recommended.length; $("#m-prom-count").textContent = S.promising.length;
  $("#m-exc-count").textContent = S.excluded.length; $("#m-rej-count").textContent = S.rejected.length; $("#m-vault-count").textContent = nV;
  $("#m-recommended").innerHTML = S.recommended.map(r => mrow(r, true)).join("") || `<div class="muted small">None yet — see the banner above for why.</div>`;
  $("#m-promising").innerHTML = S.promising.map(r => mrow(r, false)).join("") || `<div class="muted">None.</div>`;
  $("#m-vault-note").textContent = v.vault_note;
  $("#m-vaults").innerHTML = (V.would_qualify.length ? `<h3>Would qualify on evidence (blocked pending the vault-flow decision)</h3>` + V.would_qualify.map(r => mrow(r, true)).join("") : "") +
    `<h3>Not yet qualified</h3>` + (V.promising.map(r => mrow(r, false)).join("") || `<div class="muted">None.</div>`) +
    (V.excluded.length ? `<h3>Excluded</h3>` + V.excluded.map(r => mrow(r, false)).join("") : "") + (V.rejected.length ? `<h3>You rejected</h3>` + V.rejected.map(r => mrow(r, false)).join("") : "");
  $("#m-excluded").innerHTML = S.excluded.map(r => mrow(r, false)).join("") || `<div class="muted">None.</div>`;
  $("#m-rejected").innerHTML = S.rejected.map(r => mrow(r, false)).join("") || `<div class="muted">None.</div>`;
}
window.__bottlenecks = {};
async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return true; }
  catch (e) {                                                    // fallback: hidden textarea + execCommand
    const ta = document.createElement("textarea"); ta.value = text; ta.setAttribute("readonly", ""); ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select(); let ok = false; try { ok = document.execCommand("copy"); } catch (e2) {} ta.remove(); return ok;
  }
}
$("#dash-bott").addEventListener("click", async ev => {
  const btn = ev.target.closest("button.copy"); if (!btn) return;
  ev.stopPropagation();
  const text = window.__bottlenecks[btn.dataset.copy]; if (!text) return toast("Nothing to copy", true);
  const ok = await copyText(text);
  if (!ok) return toast("Copy failed - your browser blocked clipboard access", true);
  const d = btn.querySelector(".done"); d.hidden = false; btn.classList.add("copied");
  clearTimeout(btn._t); btn._t = setTimeout(() => { d.hidden = true; btn.classList.remove("copied"); }, 1600);
  toast("Copied: investigation instruction for \"" + (btn.closest(".tile").querySelector(".t").textContent) + "\"");
});
function renderProvisional(P, st) {
  $("#p-count").textContent = P.candidates.length; $("#p-poor-count").textContent = P.poor.length; $("#p-ins-count").textContent = P.insufficient.length;
  $("#p-label").textContent = P.label + ".";
  $("#p-note").innerHTML = `<b>${esc(P.label)}.</b> ${P.candidates.length} individual wallet${P.candidates.length === 1 ? "" : "s"} with enough completed months to be compared; ${P.poor.length} poor so far; ${P.insufficient.length} with insufficient data. Pooled vaults are not in this list. What could change it: ${P.what_could_change.map(esc).join("; ")}.`;
  const row = (a, i) => { const r = P.rows[a], e = r.provisional, f = r.fit;
    return `<tr><td class="rk">${e.rank ? "#" + e.rank : ""}</td><td><b>${esc(r.title)}</b> <a href="#wallet/${esc(a)}"><code>${esc(short(a))}</code></a><div class="small muted">${esc(r.origin)}</div></td>
      <td class="num">${e.span_days == null ? "—" : Math.round(e.span_days) + " d"}<div class="small muted">${esc(e.completeness || "")}</div></td>
      <td class="num">${e.fills_per_day == null ? "—" : Math.round(e.fills_per_day).toLocaleString()}/d<div class="small muted">${e.last_trade_days_ago == null ? "" : `last ${Math.round(e.last_trade_days_ago)} d ago`}</div></td>
      <td class="num">${e.active_months ? `${e.positive_months} / ${e.active_months}` : "—"}<div class="small muted">${e.positive_band ? esc(e.positive_band) + " positive" : ""}</div></td>
      <td class="num">${money(e.net_usd)}</td>
      <td class="num">${e.max_drawdown_usd == null ? "—" : usd(e.max_drawdown_usd)}<div class="small muted">${e.drawdown_ratio == null ? "" : pct(e.drawdown_ratio) + " of gains"}</div></td>
      <td class="num">${e.measured_months} / 6${e.median_impact_pct != null ? `<div class="small muted">median ${e.median_impact_pct >= 0 ? "+" : ""}${e.median_impact_pct.toFixed(2)}%</div>` : ""}</td>
      <td>${fitPill(f)}${e.typical_clip_usd != null ? `<div class="small muted">typical $${Math.round(e.typical_clip_usd).toLocaleString()}</div>` : ""}</td>
      <td class="why">${esc(e.rank_reason || e.why)}${e.risks.map(x => `<span class="risk">⚠ ${esc(x)}</span>`).join("")}</td></tr>`; };
  const head = `<table class="prov"><thead><tr><th></th><th>Wallet</th><th>History</th><th>Activity</th><th>Positive months</th><th>Net $ (completed)</th><th>Largest drop</th><th>Measured months</th><th>Equity fit</th><th>Why here · risks</th></tr></thead><tbody>`;
  $("#p-table").innerHTML = P.candidates.length ? head + P.candidates.map(row).join("") + `</tbody></table>` : `<div class="muted small">No individual wallet has 3 completed months and 60 days of history yet.</div>`;
  $("#p-poor").innerHTML = P.poor.length ? head + P.poor.map(row).join("") + `</tbody></table>` : `<div class="muted small">None.</div>`;
  $("#p-ins").innerHTML = P.insufficient.length ? head + P.insufficient.map(row).join("") + `</tbody></table>` : `<div class="muted small">None.</div>`;
}
$("#dash-cards").addEventListener("click", ev => { const c = ev.target.closest("[data-go]"); if (!c) return; const t = $(c.dataset.go); const d = t && t.closest("details"); if (d) d.open = true; t && t.scrollIntoView({behavior: "smooth", block: "start"}); });
$("#eq-change").onclick = () => { $("#equity-form").hidden = false; $("#eq-change").hidden = true; $("#equity-form input").focus(); };
$("#eq-cancel").onclick = () => { $("#equity-form").hidden = true; $("#eq-change").hidden = false; };
$("#equity-form").onsubmit = async ev => {
  ev.preventDefault();
  const value = new FormData(ev.target).get("value");
  if (!confirm(`Record your equity as $${Number(value).toLocaleString()}? This adds a dated entry (earlier entries are kept).`)) return;
  try { const r = await api("/api/equity", {method: "POST", body: JSON.stringify({value})}); ev.target.reset(); $("#eq-cancel").onclick(); toast(r.unchanged ? "Unchanged: that is already your current equity" : `Equity saved: $${Number(value).toLocaleString()}`); loadManager(); }
  catch (e) { toast(e.message, true); }
};
$("#view-manager").addEventListener("change", async ev => {
  const d = ev.target.closest("select[data-mdecide]"); if (!d) return;
  const note = d.value === "undecided" ? "" : (prompt(`Note for "${d.value}" (optional):`, "") ?? "");
  try { await api("/api/candidates/decide", {method: "POST", body: JSON.stringify({address: d.dataset.mdecide, decision: d.value, note})}); toast(`${short(d.dataset.mdecide)} → ${d.value}`); loadManager(); }
  catch (e) { toast(e.message, true); }
});

// ---- compare ------------------------------------------------------------------------------------
async function loadCompare() {
  const addrs = [...selected];
  if (!addrs.length) return ($("#cmp").innerHTML = `<div class="muted">Nothing selected — tick candidates on the Candidates tab.</div>`);
  const rows = await api("/api/candidates/compare?addresses=" + addrs.join(","));
  const lines = [
    ["What it is", r => `<b>${esc(r.summary.identity.title)}</b><div class="small muted">${esc(r.summary.identity.sentence)}</div>`],
    ["Performance", r => strip(r.summary.performance.series, r.summary.performance.basis === "estimate") + `<div class="small">${esc(r.summary.performance.basis_label)}</div>`],
    ["Net result", r => !r.summary.performance.series.length ? `<span class="muted">${esc(r.summary.performance.note || "")}</span>` : `${money(r.summary.performance.net_total)} over ${r.summary.performance.months_active} months`],
    ["Consistency", r => consistencyText(r.summary)],
    ["Concentration", r => concentrationText(r.summary)],
    ["Largest drop from a peak", r => usd(r.summary.dependability.max_drawdown_usd)],
    ["Evidence", r => `<ul class="limits small">${r.summary.evidence.points.map(x => `<li>${esc(x)}</li>`).join("")}</ul>`],
    ["Next", r => esc(r.summary.next_step.headline) + (r.summary.next_step.decision ? ` · ${esc(r.summary.next_step.decision)}` : "")],
  ];
  $("#cmp").innerHTML = `<table><thead><tr><th></th>${rows.map(r => `<th><a href="#wallet/${esc(r.address)}"><code>${esc(short(r.address))}</code></a></th>`).join("")}</tr></thead><tbody>` +
    lines.map(([label, fn]) => `<tr><th>${esc(label)}</th>${rows.map(r => `<td>${fn(r)}</td>`).join("")}</tr>`).join("") +
    `<tr><th>More detail</th>${rows.map(r => `<td><details><summary class="small">exact figures</summary>${metricsDl(r.tier2 || r.tier1)}</details></td>`).join("")}</tr></tbody></table>`;
}

// ---- runs ---------------------------------------------------------------------------------------
async function loadRuns() {
  const r = await api("/api/runs");
  const latest = r.pipeline_runs[0];
  $("#runs-plain").innerHTML = `Today: <b>${r.today.tier2_done}</b> full check${r.today.tier2_done === 1 ? "" : "s"} done and <b>${r.today.tier1_done}</b> quick check${r.today.tier1_done === 1 ? "" : "s"}.` +
    (latest ? ` Latest run: ${latest.detail.status === "crashed" ? "<b>crashed</b> (reconciled)" : latest.detail.status === "running" ? "<b>incomplete</b> (still running, or died before finishing - its slots are already counted)" : "completed"}, ${latest.detail.tier2 ?? 0} full checks, ${latest.detail.backlog?.queued ?? "—"} still waiting.` : "");
  $("#runs").innerHTML = `<h3>Pipeline runs (technical)</h3><div class="scroll"><table><thead><tr><th>started</th><th>status</th><th>runtime</th><th>tier 0</th><th>tier 1</th><th>tier 2</th><th>tier 2 by group (wallets / vaults)</th><th>skipped (no own trades)</th><th>failures</th><th>API weight</th><th>backlog</th><th>cap hit</th></tr></thead><tbody>` +
    r.pipeline_runs.map(x => `<tr><td class="small">${when(x.started_ms)}</td><td>${esc(x.detail.status || "ok")}</td><td class="num">${x.detail.runtime_s ?? "—"}s</td><td class="num">${x.detail.tier0 ?? "—"}</td><td class="num">${x.detail.tier1 ?? "—"}</td><td class="num">${x.detail.tier2 ?? "—"}</td><td class="num">${x.detail.tier2_by_group ? `${x.detail.tier2_by_group.wallets} / ${x.detail.tier2_by_group.vaults}${x.detail.tier2_caps ? ` of ${x.detail.tier2_caps.wallets} / ${x.detail.tier2_caps.vaults}` : ""}` : "—"}</td><td class="num">${x.detail.tier2_skipped_no_perp ?? 0}</td><td class="num">${x.failures}</td><td class="num">${x.api_weight}${x.detail.api_weight_partial ? " (partial: guards only)" : ""}</td><td class="small">${esc(JSON.stringify(x.detail.backlog || {}))}</td><td>${(x.detail.cap_hit || []).join(",")}</td></tr>`).join("") +
    `</tbody></table></div><h3>Stream runs (technical)</h3><div class="scroll"><table><thead><tr><th>started</th><th>ended</th><th>coins</th><th>frames</th><th>trades seen</th><th>sightings</th><th>reconnects</th><th>errors</th></tr></thead><tbody>` +
    r.stream_runs.map(x => `<tr><td class="small">${when(x.started_ms)}</td><td class="small">${when(x.ended_ms)}</td><td title="${esc(x.coins.join(", "))}">${x.coins.length}</td><td class="num">${x.frames}</td><td class="num">${x.trades}</td><td class="num">${x.sightings}</td><td class="num">${x.reconnects}</td><td class="small muted">${(x.errors || []).map(esc).join("<br>")}</td></tr>`).join("") + `</tbody></table></div>`;
}

route();
