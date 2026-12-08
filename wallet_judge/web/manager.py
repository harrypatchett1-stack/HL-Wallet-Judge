"""Wallet Manager: which wallets are worth following, why the rest are not yet, and what blocks them.

Everything here is PRESENTATION over stored, approved results:
- qualification comes from the approved repeatability label in each wallet's cached report (scoring untouched);
- ranking inside "Recommended" is the approved median monthly Impact % (the number the label itself rests on);
- equity fit re-runs the existing copy-sizing logic (same % of equity, $10 floor) in "today" mode against
  Harry's latest manual equity, over the last 90 days of opening trades, with the perp universe captured by the
  daily ingest - no API call is made here;
- the bottleneck table counts conditions already recorded in the reports and the candidate pool.
Nothing is imputed: a month without a calculable Impact % is dropped, never treated as zero.
"""
from __future__ import annotations

import time
from statistics import median
from typing import Optional

from ..copying.sizing import MyEquitySnapshots, SizingConfig, SourceEquityLookup, evaluate_copyability, summarize
from ..models import ROLE_LEADER, ROLE_VAULT, EquityPoint
from ..scoring.repeatability import RepeatabilityConfig
from ..store import Store
from ..trades import build_orders
from . import provisional as prov

DAY_MS = 86_400_000
WINDOW_DAYS = 90
SMALL_SAMPLE = 30                                   # warning only (same figure as the approved early-edge sample bar)
MIN_MONTHS = RepeatabilityConfig().min_months       # 6: the approved repeatability bar, read not redefined

RECOMMENDED, PROMISING, EXCLUDED, REJECTED = "recommended", "promising", "excluded", "rejected"
VAULT_DISCLAIMER = ("This is a pooled vault: the figures are the pooled account's results, not the manager's "
                    "personal record. Vault recommendations are blocked until the vault-flow rule is decided.")
FIT_CAVEAT = ("Equity fit only asks whether each recent trade would be large enough to copy at your equity. It does "
              "not account for how many positions would be open at once or for leverage.")
SHARE_BANDS = ((0.67, "most"), (0.40, "about half"), (0.0, "few"))   # the approved presentation bands, reused


def share_band(x: Optional[float]) -> Optional[str]:
    if x is None:
        return None
    for lo, label in SHARE_BANDS:
        if x >= lo:
            return label
    return "few"


def _month_add(month: str, n: int) -> str:
    y, m = int(month[:4]), int(month[5:7])
    m += n
    y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
    return f"{y:04d}-{m:02d}"


def _month_name(month: str) -> str:
    return time.strftime("%B %Y", time.strptime(month, "%Y-%m"))


def _kind(roles: set) -> str:
    if ROLE_VAULT in roles and ROLE_LEADER in roles:
        return "vault_and_leader"
    if ROLE_VAULT in roles:
        return "vault"
    if ROLE_LEADER in roles:
        return "vault_leader"
    return "wallet"


_TITLES = {"wallet": "Individual wallet", "vault": "Pooled vault", "vault_leader": "Wallet that runs a vault",
           "vault_and_leader": "Pooled vault that also runs other vaults"}

_EQUITY_REASON_KEYS = (("within 6h", "no_equity_point"), ("unclassified type", "unclassified_ledger"),
                       ("unclassifiable", "unclassifiable_ledger"), ("external flows", "flows_over_limit"))

_BLOCKER_TEXT = {
    "no_equity_point": "no account-value reading within 6 hours of the month start",
    "unclassified_ledger": "a money movement of a type the system has no approved rule for (vault deposits/withdrawals etc.)",
    "unclassifiable_ledger": "a transfer whose direction cannot be established (self-transfer)",
    "flows_over_limit": "deposits/withdrawals above 50% of starting equity (Impact % is undefined by rule)",
}
_SHORT_EXTRA = {"current_month": "This month's start equity unusable"}


def equity_reason_key(reason: str) -> str:
    for needle, key in _EQUITY_REASON_KEYS:
        if needle in (reason or ""):
            return key
    return "other"


# ---- per-wallet evidence --------------------------------------------------------------------------
def evidence_state(report: dict) -> dict:
    """What the approved report already says, counted. No new judgement."""
    rep = report.get("repeatability") or {}
    months = report.get("months") or []
    calc = rep.get("calculable_months") or 0
    blocked: dict[str, int] = {}
    for m in months:
        if m.get("impact_status") == "equity_unavailable":
            k = equity_reason_key(m.get("equity_reason") or "")
            blocked[k] = blocked.get(k, 0) + 1
    by_status = (report.get("impact_summary") or {}).get("months_by_impact_status") or {}
    needed = max(0, MIN_MONTHS - calc)
    earliest = None
    if needed and months:
        # `calc` (the approved repeatability count) already includes the current month when its start equity was
        # observed, so `needed` is the number of FUTURE completed months in either case: the earliest qualifying month
        # is cur + needed - assuming the wallet trades every month and its equity keeps being read at each month start.
        # (Before 2026-12-08 this subtracted one when the current month counted, which double-counted it.)
        cur = months[-1]
        earliest = _month_add(cur["month"], needed)
    flags = [f.split(":")[0] for f in report.get("flags") or []]
    cov = report.get("coverage") or {}
    cur_block = None
    if months and months[-1].get("impact_status") == "equity_unavailable":
        cur_block = equity_reason_key(months[-1].get("equity_reason") or "")
    return {
        "current_month_block": cur_block,
        "label": rep.get("label"), "label_reason": rep.get("reason"),
        "calculable_months": calc, "approximate_months": rep.get("approximate_months") or 0,
        "positive_months": rep.get("positive_months"), "positive_ratio": rep.get("positive_ratio"),
        "median_pct": rep.get("median_pct"), "best_pct": rep.get("best_pct"), "worst_pct": rep.get("worst_pct"),
        "months_needed": needed, "earliest_month": earliest,
        "earliest_text": (f"end of {_month_name(earliest)} at the earliest, if it trades every month and its equity "
                          f"is read at each month start" if earliest else None),
        "months_blocked": blocked, "months_by_status": by_status,
        "active_months": (report.get("impact_summary") or {}).get("active_months"),
        "net_total_usd": (report.get("impact_summary") or {}).get("total_net_pnl_usd"),
        "completeness": cov.get("completeness"), "flags": flags,
        "limitations": _limitations(cov.get("completeness"), flags, blocked, rep),
    }


def _limitations(completeness, flags, blocked, rep) -> list[str]:
    out = []
    if completeness == "truncated":
        out.append("Trade history is incomplete: the exchange did not return the oldest trades.")
    elif completeness == "possibly_truncated":
        out.append("Trade history may be incomplete: the earliest trade we hold is long after the account's first activity.")
    if "POSITIONS_DONT_RECONCILE" in flags:
        out.append("Positions rebuilt from its trades do not match the live account, so some trades are missing.")
    if "NO_FILLS" in flags:
        out.append("No trades held for this address.")
    if "SOURCE_EQUITY_OFTEN_STALE" in flags:
        out.append("The wallet's own equity reading was often stale when it traded.")
    if blocked.get("no_equity_point"):
        out.append(f"{blocked['no_equity_point']} month(s) cannot be measured: {_BLOCKER_TEXT['no_equity_point']}.")
    if blocked.get("unclassified_ledger"):
        out.append(f"{blocked['unclassified_ledger']} month(s) cannot be measured: {_BLOCKER_TEXT['unclassified_ledger']}.")
    if blocked.get("unclassifiable_ledger"):
        out.append(f"{blocked['unclassifiable_ledger']} month(s) cannot be measured: {_BLOCKER_TEXT['unclassifiable_ledger']}.")
    if blocked.get("flows_over_limit"):
        out.append(f"{blocked['flows_over_limit']} month(s) excluded by rule: {_BLOCKER_TEXT['flows_over_limit']}.")
    if (rep.get("approximate_months") or 0) > 0:
        out.append(f"{rep['approximate_months']} of the measured months are approximate (deposits/withdrawals between 10% and 50% of equity).")
    return out


# ---- equity fit (existing sizing logic, today mode, last 90 days, offline) ------------------------
def copy_fit(store: Store, wallet: str, equity: Optional[EquityPoint], now_ms: int, assets_fetched_ms: Optional[int],
             assets: dict, window_days: int = WINDOW_DAYS, use_cache: bool = True) -> dict:
    base = {"window_days": window_days, "from_ms": now_ms - window_days * DAY_MS, "to_ms": now_ms,
            "equity": equity.account_value if equity else None, "equity_ms": equity.time_ms if equity else None,
            "assets_fetched_ms": assets_fetched_ms, "caveat": FIT_CAVEAT}
    if equity is None:
        return {**base, "status": "no_equity", "text": "Enter your equity above to see what could be copied."}
    if not assets:
        return {**base, "status": "pending_assets",
                "text": "Waiting for the perp asset list, which the scheduled daily ingest captures; no fit is computed until then."}
    fills_last = store.last_time("fills", wallet)
    cached = store.copy_fit(wallet, equity.account_value, window_days) if use_cache else None
    if cached and cached[1].get("assets_fetched_ms") == assets_fetched_ms and cached[1].get("fills_last_ms") == fills_last \
            and cached[1].get("to_ms", 0) // DAY_MS == now_ms // DAY_MS:
        return cached[1]
    since = base["from_ms"]
    orders = [o for o in build_orders(store.fills_since(wallet, since)) if o.is_opening and o.first_ms >= since]
    cfg = SizingConfig()
    lookup = SourceEquityLookup(store.equity(wallet), store.ledger(wallet), cfg)
    evals = evaluate_copyability(orders, lookup, MyEquitySnapshots([equity], "today"), assets, cfg)
    s = summarize(evals)
    sized = [e.copy_notional for e in evals if e.copy_notional is not None]
    n, ok = s["entries"], s["copyable"]
    out = {**base, "status": "ok" if n else "no_recent_trades", "fills_last_ms": fills_last,
           "entries": n, "copyable": ok, "copyable_pct": s["copyable_pct"], "band": share_band(s["copyable_pct"]),
           "stale_copyable": s["copyable_with_stale_equity"],
           "stale_share": (s["copyable_with_stale_equity"] / ok) if ok else None,
           "small_sample": n < SMALL_SAMPLE, "not_copyable_by_reason": s["not_copyable_by_reason"],
           "typical_copy_usd": median(sized) if sized else None,
           "min_copy_usd": min(sized) if sized else None, "max_copy_usd": max(sized) if sized else None,
           "computed_ms": now_ms}
    out["text"] = _fit_text(out)
    store.put_copy_fit(wallet, equity.account_value, window_days, out, now_ms)
    return out


def _fit_text(f: dict) -> str:
    e = f"${f['equity']:,.0f}"
    if not f["entries"]:
        return f"No opening trades in the last {f['window_days']} days, so nothing to size against {e}."
    pct = f["copyable_pct"] or 0.0
    t = (f"{f['band'].capitalize()} of its recent trades could be copied at {e}: {f['copyable']} of {f['entries']} "
         f"({pct:.0%}) would be at least $10")
    if f["typical_copy_usd"] is not None:
        t += f"; a typical copy would be about ${f['typical_copy_usd']:,.0f}"
    t += "."
    if f["small_sample"]:
        t += f" Only {f['entries']} trades in the window - too few to rely on."
    if f["stale_share"]:
        t += f" {f['stale_share']:.0%} of the copyable trades relied on a stale reading of the wallet's own equity."
    return t


# ---- rows and sections ----------------------------------------------------------------------------
def _row(store: Store, wallet: str, computed_ms: int, report: dict, candidate, equity, now_ms, assets_fetched_ms, assets,
         vault_addresses: set, added_ms: Optional[int]) -> dict:
    roles = set(candidate.role_set) if candidate else set()
    if wallet in vault_addresses:
        roles.add(ROLE_VAULT)
    kind = _kind(roles)
    t2 = store.tier2(wallet)
    legacy = bool(t2) and "scope" not in (t2.get("metrics") or {})
    ev = evidence_state(report)
    label = ev["label"]
    decision = candidate.decision if candidate else ""
    if decision == "rejected":
        section = REJECTED
    elif legacy:
        section = EXCLUDED
    elif label == "sustained":
        section = RECOMMENDED
    elif label in ("mixed", "insufficient"):
        section = PROMISING
    else:
        section = EXCLUDED
    origin = ("found by discovery" if candidate and store.sighting_summary(wallet).get("sources", []) != ["manual"]
              else "added by hand" if candidate else "tracked since before discovery (added by hand, not a discovery)")
    months = [(m["month"], round(m.get("net_pnl") or 0.0, 2), m.get("impact_status"), m.get("impact_pct"))
              for m in (report.get("months") or [])][-24:]
    row = {
        "address": wallet, "kind": kind, "title": _TITLES[kind], "is_vault": kind in ("vault", "vault_and_leader"),
        "origin": origin, "candidate": candidate is not None, "decision": decision or "undecided",
        "decision_note": candidate.decision_note if candidate else "", "status": candidate.status if candidate else None,
        "section": section, "legacy_unscoped": legacy, "report_computed_ms": computed_ms, "added_ms": added_ms,
        "discovered_ms": candidate.first_seen_ms if candidate else added_ms,
        "evidence": ev, "months": months,
        "fit": copy_fit(store, wallet, equity, now_ms, assets_fetched_ms, assets),
        "vault_note": VAULT_DISCLAIMER if kind in ("vault", "vault_and_leader") else None,
    }
    row["reason"] = _reason(row)
    row["provisional"] = prov.provisional_evidence(report, t2, store.coverage(wallet, "fills"), row["fit"], now_ms,
                                                   report.get("flags") or [])
    return row


def _reason(r: dict) -> str:
    ev, s = r["evidence"], r["section"]
    if r["legacy_unscoped"]:
        return ("Unusable: an older full-check record from before the current rules. It is not a discovery and is not "
                "used as evidence until re-checked under the current rules.")
    if s == REJECTED:
        return "You rejected this wallet" + (f": {r['decision_note']}" if r["decision_note"] else ".")
    if s == RECOMMENDED:
        return (f"Meets the approved bar: a sustained pattern over {ev['calculable_months']} measured months "
                f"({ev['positive_months']} positive), median monthly Impact {ev['median_pct']:+.2f}%. {ev['label_reason']}.")
    if s == PROMISING:
        if ev["label"] == "insufficient":
            t = f"Not yet recommendable: {ev['calculable_months']} of {MIN_MONTHS} measured months so far."
            if ev["earliest_text"]:
                t += f" Could qualify by the {ev['earliest_text']}."
            missing = [f"{n} month(s): {_BLOCKER_TEXT.get(k, k)}" for k, n in ev["months_blocked"].items()]
            if missing:
                t += " Months that could not be measured - " + "; ".join(missing) + "."
            return t
        return (f"Not recommendable yet: the pattern is mixed over {ev['calculable_months']} measured months "
                f"({ev['label_reason']}). It would need a sustained pattern to qualify.")
    return {"negative": "Excluded: results are negative over the measured months",
            "volatile": "Excluded: a single bad month outweighs the typical good month",
            "one_month_driven": "Excluded: the results depend on one month"}.get(ev["label"], "Excluded") + \
        (f" ({ev['label_reason']})." if ev.get("label_reason") else ".")


def rank_recommended(rows: list[dict]) -> list[dict]:
    """Order by the approved median monthly Impact %. Equal at one decimal place = tie (joint rank); within a tie the
    wallet with more measured months is listed first and says so. No further tiebreak is invented."""
    rows = sorted(rows, key=lambda r: (-round(r["evidence"]["median_pct"], 1), -r["evidence"]["calculable_months"],
                                       r.get("discovered_ms") or 0))
    rank, prev = 0, None
    for i, r in enumerate(rows):
        key = round(r["evidence"]["median_pct"], 1)
        if key != prev:
            rank = i + 1
        r["rank"] = rank
        r["tied"] = any(round(o["evidence"]["median_pct"], 1) == key for o in rows if o is not r)
        r["rank_note"] = (f"#{rank}: median monthly Impact {r['evidence']['median_pct']:+.2f}% over "
                          f"{r['evidence']['calculable_months']} measured months" +
                          (f" ({r['evidence']['approximate_months']} approximate)" if r["evidence"]["approximate_months"] else ""))
        if r["tied"]:
            r["rank_note"] += "; tied on median - listed by number of measured months (more first)"
        prev = key
    return rows


def order_promising(rows: list[dict]) -> list[dict]:
    """Closest to the bar first: measured months, then positive share among them, then order of discovery."""
    return sorted(rows, key=lambda r: (-r["evidence"]["calculable_months"], -(r["evidence"]["positive_ratio"] or -1.0),
                                       r.get("discovered_ms") or 0))


# ---- bottlenecks ----------------------------------------------------------------------------------
def bottlenecks(store: Store, rows: list[dict], tier2_cap: int, now_ms: int, cap_wallets: Optional[int] = None) -> list[dict]:
    """Each blocker: wallets affected, what is missing, how it improves, next action. Counts are live; the
    'improves_by' and 'action' texts are fixed per blocker."""
    by_status = {r[0]: r[1] for r in store.db.execute("SELECT status, COUNT(*) FROM candidates GROUP BY status")}
    queued_ind = store.db.execute("SELECT COUNT(*) FROM candidates WHERE status='queued' AND COALESCE(roles,'') NOT LIKE '%vault%'").fetchone()[0]
    queued = by_status.get("queued", 0)
    evaluated_ind = store.db.execute("SELECT COUNT(*) FROM candidates WHERE status='evaluated' AND COALESCE(roles,'') NOT LIKE '%vault%'").fetchone()[0]
    reported = [r for r in rows if not r["legacy_unscoped"]]
    wallets_ind = [r for r in reported if not r["is_vault"]]

    def affected(key):
        ws = [r for r in reported if r["evidence"]["months_blocked"].get(key)]
        return len(ws), sum(r["evidence"]["months_blocked"][key] for r in ws)

    no_eq_w, no_eq_m = affected("no_equity_point")
    uncl_w, uncl_m = affected("unclassified_ledger")
    self_w, self_m = affected("unclassifiable_ledger")
    flow_w, flow_m = affected("flows_over_limit")
    short = [r for r in reported if r["evidence"]["months_needed"] > 0]
    earliest = sorted(r["evidence"]["earliest_month"] for r in short if r["evidence"]["earliest_month"])
    trunc = sum(1 for r in reported if r["evidence"]["completeness"] == "truncated")
    maybe = sum(1 for r in reported if r["evidence"]["completeness"] == "possibly_truncated")
    recon = sum(1 for r in reported if "POSITIONS_DONT_RECONCILE" in r["evidence"]["flags"])
    fits = [r["fit"] for r in reported]
    pending = sum(1 for f in fits if f["status"] == "pending_assets")
    too_small = sum(1 for f in fits if f["status"] == "ok" and f["entries"] and f["copyable_pct"] == 0
                    and set(f["not_copyable_by_reason"]) <= {"below $10 minimum"})
    legacy = sum(1 for r in rows if r["legacy_unscoped"])
    cur = _current_month_coverage(reported)
    per_day = cap_wallets if cap_wallets is not None else tier2_cap          # individual-wallet slots per day
    days = (queued_ind / per_day) if per_day else None
    out = [
        {"key": "not_checked", "blocker": "Not fully checked yet", "affected": queued,
         "detail": f"{queued_ind} individual wallets and {queued - queued_ind} vault-related addresses are waiting; "
                   f"{by_status.get('no_perp_fills', 0)} cannot be checked (no trades of their own).",
         "missing": "Trade-based (Tier 2) evidence", "improves_by": "collection",
         "action": (f"At {per_day} individual-wallet full checks a day the queue takes about {days:.0f} days. "
                    f"Raising the cap is a decision for you.") if days is not None else ""},
        {"key": "no_individual_tier2", "blocker": "No individual wallet has reached a full check through discovery",
         # affected = the individual wallets waiting behind the vaults, not the (zero) checked ones
         "affected": queued_ind if evaluated_ind == 0 else 0,
         "detail": f"{evaluated_ind} individual wallets fully checked via discovery; the "
                   f"{len(wallets_ind)} individual wallets with reports were added by hand.",
         "missing": "Any trade-based evidence on a person's wallet", "improves_by": "collection",
         "action": "Approved 2026-12-08: 15 of the daily slots are reserved for individual wallets from the next pipeline cycle (not yet run)."},
        {"key": "no_equity_point", "blocker": "No equity reading within 6 hours of the month start", "affected": no_eq_w,
         "detail": f"{no_eq_m} months across {no_eq_w} wallets cannot be measured.",
         "missing": "An observed account value at each month start (the Impact % denominator)", "improves_by": "collection",
         "action": "The daily job now records equity every 2 hours for every tracked wallet, so each new month becomes measurable. Nothing can recover past months."},
        {"key": "unclassified_ledger", "blocker": "Vault deposits/withdrawals have no approved rule", "affected": uncl_w,
         "detail": f"{uncl_m} months across {uncl_w} wallets (almost all vaults) are blocked by vaultDeposit / vaultWithdraw / vaultLeaderCommission events.",
         "missing": "A decision on how these movements affect account equity", "improves_by": "decision",
         "action": "Raw ledger payloads are captured from the next scheduled ingest (approved 2026-12-08, evidence only). "
                   "A classification rule still needs your decision; vaults stay blocked until then."},
        {"key": "unclassifiable_ledger", "blocker": "Self-transfers whose direction is unknown", "affected": self_w,
         "detail": f"{self_m} months across {self_w} wallets.", "missing": "The self-send rule (prepared in commit ee7437a, held)",
         "improves_by": "fix", "action": "Decide whether to push/adopt the held self-send rule."},
        {"key": "short_history", "blocker": f"Fewer than {MIN_MONTHS} measured months", "affected": len(short),
         "detail": (f"Earliest any wallet could reach the bar: end of {_month_name(earliest[0])}." if earliest else ""),
         "missing": "Time: one more measured month per calendar month at best", "improves_by": "collection",
         "action": "None - this is the cost of the approved definition."},
        {"key": "flows_over_limit", "blocker": "Deposits/withdrawals above 50% of equity", "affected": flow_w,
         "detail": f"{flow_m} months across {flow_w} wallets.", "missing": "Nothing - Impact % is undefined by rule for such months",
         "improves_by": "none", "action": "No action."},
        {"key": "truncated", "blocker": "Incomplete trade history", "affected": trunc + maybe,
         "detail": f"{trunc} truncated, {maybe} possibly truncated.", "missing": "Older trades the exchange never returned",
         "improves_by": "none", "action": "Shown as a limitation on each wallet; not a gate."},
        {"key": "reconcile", "blocker": "Positions rebuilt from trades do not match the live account", "affected": recon,
         "detail": "Some trades are missing from what the exchange returns.", "missing": "The missing trades",
         "improves_by": "none", "action": "Shown as a risk line on each wallet."},
        {"key": "fit_pending", "blocker": "Equity fit waiting for the asset list", "affected": pending,
         "detail": "The perp asset list is captured by the scheduled daily ingest; no manual fetch is made.",
         "missing": "One scheduled ingest run", "improves_by": "collection", "action": "Wait for the next 09:00 ingest."},
        {"key": "fit_too_small", "blocker": "Trades too small to copy at your equity", "affected": too_small,
         "detail": "Every recent trade would be under $10 at your equity (typically very large accounts).",
         "missing": "Larger equity", "improves_by": "none", "action": "Shown as 'does not fit' on the wallet."},
        {"key": "current_month", "blocker": "This month's start equity not usable", "affected": cur["blocked"],
         "detail": (f"{cur['ok']} of {cur['total']} tracked wallets have a usable reading for {cur['month'] or 'the current month'}; "
                    f"blocked: " + ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in cur["by_reason"].items())) if cur["total"] else "no reports yet",
         "missing": "An equity reading within 6 h of the month start, with every money movement classified",
         "improves_by": "collection" if cur["by_reason"].get("no_equity_point") else "decision",
         "action": "The daily ingest records 2-hourly equity (7-day exchange window) for every tracked wallet; a missed day is "
                   "recovered by the next run, a missed week is not. Vault-event months need the vault-flow decision."},
        {"key": "legacy", "blocker": "Older records from before the current rules", "affected": legacy,
         "detail": "Marked unusable; not presented as discoveries.", "missing": "A re-check under the current rules",
         "improves_by": "decision", "action": "Re-queue for a full check, or leave excluded."},
    ]
    for b in out:
        b["short"] = {**_SHORT, **_SHORT_EXTRA}[b["key"]]   # tile label; the full name and detail stay in the table
        b["instruction"] = bottleneck_instruction(b, now_ms)
    return out


# Where to look, per blocker: the code, stored evidence and logs that actually bear on it. Used only to build the
# copy-to-Claude instruction; nothing here is executed.
_POINTERS = {
    "not_checked": ["wallet_judge/discovery/pipeline.py (run_pipeline: Tier-2 loop, caps, _due)", "wallet_judge/config.py (WJ_TIER2_DAILY_CAP)",
                    "tables: candidates (status, priority, next_due_ms), run_log (kind tier2, cap_hit, backlog)",
                    "docs/proposals/2026-12-08-tier2-slot-allocation.md (approved for review only, not implemented)"],
    "no_individual_tier2": ["wallet_judge/discovery/pipeline.py (compute_priority, Tier-2 selection order)",
                            "tables: candidates (roles, priority, priority_reasons), candidate_events (guard/status rows)",
                            "docs/proposals/2026-12-08-tier2-slot-allocation.md"],
    "no_equity_point": ["wallet_judge/scoring/impact.py (EquityConfig: observed value within 6h of month start)",
                        "table: equity (series perpAllTime weekly / perpWeek 2h / snapshot; basis)", "scripts/daily_ingest.sh and ~/Library/Logs/hl-wallet-judge/ingest.log",
                        "report_cache months[].equity_reason"],
    "unclassified_ledger": ["wallet_judge/providers/hyperliquid.py (classify_perp_flow returns None for vault* kinds)",
                            "table: ledger (kind, usdc, perp_flow) - vaultWithdraw rows carry no usdc amount", "docs/proposals/2026-12-08-vault-flows.md",
                            "HANDOFF.md open item 2"],
    "unclassifiable_ledger": ["wallet_judge/providers/hyperliquid.py (self-send boundary rule)", "held commit ee7437a (self-send rule + equity-basis guard, unpushed)",
                              "report_cache months[].equity_reason 'unclassifiable ledger event'"],
    "short_history": ["wallet_judge/scoring/repeatability.py (RepeatabilityConfig.min_months = 6 - approved, do not change)",
                      "report_cache repeatability.calculable_months, months[].impact_status", "wallet_judge/web/manager.py (evidence_state earliest_month)"],
    "flows_over_limit": ["wallet_judge/scoring/impact.py (max_flow_ratio 0.50, approx_flow_ratio 0.10 - approved)", "report_cache months[].equity_reason"],
    "truncated": ["wallet_judge/ingest.py (completeness: complete / possibly_truncated / truncated)", "table: coverage (kind fills)", "HANDOFF.md live findings"],
    "reconcile": ["wallet_judge/diagnose.py and wallet_judge/trades.py (order_fills, positions_at)", "tables: live_positions, fills; coverage notes 'positions reconciliation'"],
    "fit_pending": ["wallet_judge/report.py (compute_reports -> store.put_asset_universe)", "table: asset_universe (fetched_ms)",
                    "~/Library/Logs/hl-wallet-judge/ingest.log (report cache stage)", "wallet_judge/web/manager.py (copy_fit)"],
    "fit_too_small": ["wallet_judge/copying/sizing.py (same_pct_equity, min_trade_usd = 10 - approved)", "tables: copy_fit_cache, my_equity",
                      "wallet_judge/web/manager.py (copy_fit, 90-day window)"],
    "legacy": ["table: tier2_metrics (records without a 'scope' key are pre-scope)", "wallet_judge/web/api.py / manager.py legacy detection",
               "candidate 0x2b804617 (Systemic leader) history in candidate_events"],
    "current_month": ["wallet_judge/scoring/impact.py (V_start within 6h of month start)", "table: equity (perpWeek 2h points, snapshot rows, basis)",
                      "~/Library/Logs/hl-wallet-judge/ingest.log (did the daily run cover every tracked wallet?)", "report_cache months[-1].equity_reason"],
}


def _current_month_coverage(rows: list[dict]) -> dict:
    """Monitoring: for each tracked wallet with a report, is the CURRENT month's start equity usable? Read from the
    stored month status - nothing is recomputed or backfilled."""
    out = {"total": 0, "ok": 0, "blocked": 0, "by_reason": {}, "month": None}
    for r in rows:
        if not r.get("months"):
            continue
        m = r["months"][-1]                      # (month, net, impact_status, impact_pct)
        out["total"] += 1; out["month"] = m[0]
        if m[2] in ("ok", "approximate", "no_trades"):
            out["ok"] += 1
        else:
            out["blocked"] += 1
            k = r["evidence"]["current_month_block"] or m[2]
            out["by_reason"][k] = out["by_reason"].get(k, 0) + 1
    return out


def bottleneck_instruction(b: dict, now_ms: Optional[int] = None) -> str:
    """A ready-to-paste instruction for Claude about ONE blocker, built from the live figures on the tile."""
    day = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime((now_ms or int(time.time() * 1000)) / 1000))
    how = {"collection": "waiting for data (normal collection)", "fix": "needs a code/data fix", "decision": "needs Harry's decision",
           "none": "cannot improve with current data"}.get(b["improves_by"], b["improves_by"])
    where = "\n".join(f"  - {p}" for p in _POINTERS.get(b["key"], []))
    return (
        f"Wallet Finder bottleneck investigation: \"{b['blocker']}\" (key: {b['key']})\n"
        f"Snapshot {day}: {b['affected']} wallets affected. {b['detail']}\n"
        f"What is missing: {b['missing']}\n"
        f"Current classification: {how}. Recorded next action: {b['action']}\n"
        f"Start from:\n{where}\n\n"
        "Please:\n"
        "1. Investigate this blocker using the relevant code, the stored evidence in wallet_judge.sqlite and the ingest/pipeline logs. "
        "Work read-only; do not run ingestion or make Hyperliquid API calls.\n"
        "2. Identify the root cause. Separate confirmed facts (with the query, file or log line that shows them) from hypotheses.\n"
        "3. Recommend the smallest safe fix or next action, with its expected impact on this count and its risks.\n"
        "4. Do not change scoring definitions, approved thresholds, pipeline behaviour, or any live data without my explicit approval.\n"
        "5. Report your findings and wait for my approval before making any change outside the already approved scope."
    )


_SHORT = {'not_checked': 'Waiting for a full check', 'no_individual_tier2': 'Full-check slots all going to vaults', 'no_equity_point': 'No month-start equity reading', 'unclassified_ledger': 'Vault money movements: no rule yet', 'unclassifiable_ledger': 'Self-transfer direction unknown', 'short_history': 'Under 6 measured months', 'flows_over_limit': 'Flows over 50% of equity', 'truncated': 'Incomplete trade history', 'reconcile': 'Some trades missing', 'fit_pending': 'Equity fit awaiting asset list', 'fit_too_small': 'Trades too small for your equity', 'legacy': 'Old record, unusable'}


# ---- the view -------------------------------------------------------------------------------------
def set_equity(store: Store, value, now_ms: Optional[int] = None) -> dict:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError("equity must be a number") from None
    if not (v > 0) or v > 1e9:
        raise ValueError("equity must be a positive dollar amount")
    now_ms = now_ms or int(time.time() * 1000)
    pts = store.my_equity()
    if pts and abs(pts[-1].account_value - v) < 0.005:
        # Same amount as the current entry: nothing to record. Guards against an accidental re-submit creating a
        # duplicate audit row (observed 2026-12-08 05:56 UTC). The existing rows are never touched.
        return {**equity_state(store), "unchanged": True}
    store.add_my_equity(now_ms, v, "manual (web)")            # appends a dated row; earlier rows are kept
    return {**equity_state(store), "unchanged": False}


def equity_state(store: Store) -> dict:
    pts = store.my_equity()
    latest = pts[-1] if pts else None
    return {"value": latest.account_value if latest else None, "time_ms": latest.time_ms if latest else None,
            "history": [{"time_ms": p.time_ms, "value": p.account_value, "note": p.series} for p in pts[-10:]]}


def manager_view(store: Store, now_ms: Optional[int] = None, tier2_cap: int = 20, cap_wallets: Optional[int] = None,
                 cap_vaults: Optional[int] = None) -> dict:
    now_ms = now_ms or int(time.time() * 1000)
    eq = store.my_equity()
    equity = eq[-1] if eq else None
    assets_ms, assets = store.asset_universe()
    vaults = store.vault_addresses()
    added = {w: t for w, t in store.db.execute("SELECT wallet, added_ms FROM wallets")}
    rows = [_row(store, w, t, rep, store.candidate(w), equity, now_ms, assets_ms, assets, vaults, added.get(w))
            for w, (t, rep) in sorted(store.report_cache_all().items())]
    ind = [r for r in rows if not r["is_vault"]]
    vault_rows = [r for r in rows if r["is_vault"]]
    provisional = prov.provisional_view([r for r in ind if not r["legacy_unscoped"] and r["section"] != REJECTED])
    sections = {
        "recommended": rank_recommended([r for r in ind if r["section"] == RECOMMENDED]),
        "promising": order_promising([r for r in ind if r["section"] == PROMISING]),
        "excluded": [r for r in ind if r["section"] == EXCLUDED],
        "rejected": [r for r in ind if r["section"] == REJECTED],
    }
    vault_sections = {
        "would_qualify": rank_recommended([r for r in vault_rows if r["section"] == RECOMMENDED]),
        "promising": order_promising([r for r in vault_rows if r["section"] == PROMISING]),
        "excluded": [r for r in vault_rows if r["section"] == EXCLUDED],
        "rejected": [r for r in vault_rows if r["section"] == REJECTED],
    }
    by_status = {r[0]: r[1] for r in store.db.execute("SELECT status, COUNT(*) FROM candidates GROUP BY status")}
    total = sum(by_status.values())
    evaluated_ind = store.db.execute("SELECT COUNT(*) FROM candidates WHERE status='evaluated' AND COALESCE(roles,'') NOT LIKE '%vault%'").fetchone()[0]
    queued_ind = store.db.execute("SELECT COUNT(*) FROM candidates WHERE status='queued' AND COALESCE(roles,'') NOT LIKE '%vault%'").fetchone()[0]
    last_report = max((r["report_computed_ms"] for r in rows), default=None)
    # dashboard figures (all derived from the rows above; nothing new is measured)
    usable_ind = [r for r in ind if not r["legacy_unscoped"] and r["section"] != REJECTED]
    best = max((r["evidence"]["calculable_months"] for r in usable_ind), default=0)
    earliest = min((r["evidence"]["earliest_month"] for r in sections["promising"] if r["evidence"]["earliest_month"]), default=None)
    rec = sections["recommended"]
    fit_known = [r for r in rec if r["fit"]["status"] == "ok"]
    return {
        "now_ms": now_ms, "equity": equity_state(store),
        "status": {"candidates": total, "queued": by_status.get("queued", 0), "evaluated": by_status.get("evaluated", 0),
                   "evaluated_individual": evaluated_ind, "no_perp_fills": by_status.get("no_perp_fills", 0),
                   "queued_individual": queued_ind, "queued_vault": by_status.get("queued", 0) - queued_ind,
                   "reports": len(rows), "individual_reports": len(ind), "vault_reports": len(vault_rows),
                   "individual_usable": len(usable_ind),
                   "hand_added": sum(1 for r in ind if not r["candidate"]),
                   "recommended": len(rec), "bar_months": MIN_MONTHS,
                   "best_measured_months": best, "earliest_month": earliest,
                   "earliest_text": f"end of {_month_name(earliest)}" if earliest else None,
                   # "fit" = recommended AND most of its recent trades copyable at the entered equity (approved band)
                   "fit_suitable": sum(1 for r in fit_known if r["fit"]["band"] == "most") if (assets and equity) else None,
                   "fit_pending_reason": (None if (assets and equity) else
                                          "no equity entered" if not equity else "asset list arrives with the next scheduled ingest"),
                   "vaults_would_qualify": len(vault_sections["would_qualify"]),
                   "evidence_updated_ms": last_report, "tier2_cap": tier2_cap,
                   "tier2_cap_wallets": cap_wallets, "tier2_cap_vaults": cap_vaults,
                   "asset_universe_ms": assets_ms, "fit_ready": bool(assets)},
        "sections": sections, "vaults": vault_sections, "vault_note": VAULT_DISCLAIMER, "fit_caveat": FIT_CAVEAT,
        "provisional": {**provisional, "candidates": [r["address"] for r in provisional["candidates"]],
                        "poor": [r["address"] for r in provisional["poor"]], "insufficient": [r["address"] for r in provisional["insufficient"]],
                        "rows": {r["address"]: {k: r[k] for k in ("address", "title", "origin", "candidate", "decision", "provisional", "fit")}
                                 for r in provisional["candidates"] + provisional["poor"] + provisional["insufficient"]}},
        "bottlenecks": bottlenecks(store, rows, tier2_cap, now_ms, cap_wallets),
    }
