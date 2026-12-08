"""Durable, page-by-page fill collection with explicit coverage intervals (adopted from the Apex Wallet Judge
design, Harry 2026-12-08; scope: fill acquisition and completeness evidence only).

Why: the previous collector paged a wallet's whole history in memory and wrote it at the end, so a rate-limit
failure at page 11 of 41 lost everything already fetched, and "complete" was inferred from timestamps. Now every
successfully fetched page is written before the next is requested, and the time ranges that have been queried and
answered are recorded as merged, disjoint intervals in `fill_coverage`. A gap is then arithmetic - a hole between
intervals - not a guess about a quiet fortnight.

Mechanics (userFillsByTime returns up to PAGE rows ASCENDING from startTime, bounded by endTime):
- a page with fewer than PAGE rows is exhaustive over [cursor, end]            -> cover [cursor, end]
- a full page covers [cursor, newest] exhaustively; the next cursor is `newest` AGAIN (fills sharing the boundary
  millisecond may continue on the next page; the fills primary key absorbs the overlap)  -> cover [cursor, newest]
- a full page whose rows all share one millisecond cannot advance that way; the cursor is forced to newest + 1 and
  that is recorded as a truncation EVENT (rows beyond PAGE in that millisecond are unobtainable), never ignored,
  and coverage can never read complete while such an event stands.
- a page containing rows older than the cursor (a duplicate or malformed response) stops the pass without
  extending coverage; it is never treated as a truncation.
Resume: the next pass continues from the first hole (or the tail) of the stored intervals. A pass with no stored
intervals starts from 0, i.e. the exchange's OLDEST available fill, so legacy wallets are back-filled once, page by
page, resumably. The existing truncated / possibly_truncated / complete signals are untouched and still computed.
"""
from __future__ import annotations

import time
from typing import Callable, Optional

from .store import Store

PAGE = 2000


def merge(intervals: list) -> list:
    out: list[list[int]] = []
    for s, e in sorted((int(a), int(b)) for a, b in intervals):
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def gaps(intervals: list, end_ms: int) -> list:
    """Holes in coverage up to end_ms: a head gap if the first interval does not start at 0 (history before the
    first tracked range was never read from the exchange's oldest available fill), internal holes, and a tail gap."""
    iv = merge(intervals)
    out = []
    if not iv:
        return [[0, end_ms]]
    if iv[0][0] > 0:
        out.append([0, iv[0][0]])
    for (a, b), (c, d) in zip(iv, iv[1:]):
        out.append([b, c])
    if iv[-1][1] < end_ms:
        out.append([iv[-1][1], end_ms])
    return out


def next_window(intervals: list, end_ms: int) -> Optional[tuple[int, int]]:
    """The next range to query: the first gap, or None when coverage already reaches end_ms from 0."""
    g = gaps(intervals, end_ms)
    return (g[0][0], g[0][1]) if g else None


def is_complete(intervals: list, end_ms: int, tolerance_ms: int = 0) -> bool:
    """One interval from 0 (the oldest fill the exchange will serve) to at least end_ms - tolerance."""
    iv = merge(intervals)
    return len(iv) == 1 and iv[0][0] == 0 and iv[0][1] >= end_ms - tolerance_ms


def collect_fills(provider, store: Store, wallet: str, now_ms: Optional[int] = None, max_pages: Optional[int] = None,
                  page_max: int = PAGE, log: Callable[[str], None] = lambda m: None) -> dict:
    """Fetch and persist fills page by page until coverage reaches now_ms, an error stops the pass, or max_pages is
    spent. Safe to call again at any time: it resumes from the first hole and never duplicates fills."""
    wallet = wallet.lower()
    now_ms = now_ms or int(time.time() * 1000)
    intervals = store.fill_intervals(wallet)
    status, error, pages, new_fills, events = "complete", None, 0, 0, []
    first_available = None
    while True:
        if max_pages is not None and pages >= max_pages:
            status = "paused"; break
        win = next_window(intervals, now_ms)
        if win is None:
            break
        cursor, end = win
        try:
            if hasattr(provider, "fills_page"):
                fills, raw_n = provider.fills_page(wallet, cursor, end, page_max=page_max)
            else:   # a provider without paging (tests, other sources): one exhaustive read of the window
                fills, _ = provider.fills(wallet, start_ms=cursor, end_ms=end)
                raw_n = 0
        except Exception as e:  # noqa: BLE001 - rate limit, network: keep what is persisted, resume next pass
            status, error = "interrupted", f"{type(e).__name__}: {e}"
            log(f"{wallet[:10]} fills: interrupted after {pages} page(s) at {cursor}: {error}")
            break
        pages += 1
        if fills and min(f.time_ms for f in fills) < cursor:
            # A correct ascending page never contains rows before startTime. A duplicate or malformed response must
            # not be mistaken for a same-millisecond truncation, and must not extend coverage: stop, resume later.
            status, error = "interrupted", f"page outside the requested window (oldest row {min(f.time_ms for f in fills)} < cursor {cursor})"
            log(f"{wallet[:10]} fills: {error}; stopping without extending coverage")
            break
        before = store.db.execute("SELECT COUNT(*) FROM fills WHERE wallet=?", (wallet,)).fetchone()[0]
        store.put_fills(fills)
        after = store.db.execute("SELECT COUNT(*) FROM fills WHERE wallet=?", (wallet,)).fetchone()[0]
        new_fills += after - before
        if cursor == 0 and fills and first_available is None:
            first_available = min(f.time_ms for f in fills)
        if raw_n < page_max:
            covered_to = end
        else:
            newest = max(f.time_ms for f in fills) if fills else cursor
            if newest > cursor:
                covered_to = newest                       # next cursor = newest again; overlap is deduplicated
            else:
                covered_to = cursor                       # a full page inside ONE millisecond: cannot be paged further
                events.append({"time_ms": cursor, "kind": "same_ms_truncation",
                               "detail": f"{raw_n} fills share {cursor}; rows beyond the page in that millisecond are unobtainable"})
                store.add_fill_coverage_event(wallet, cursor, "same_ms_truncation", events[-1]["detail"])
                covered_to = cursor + 1                   # forced advance, recorded above
        store.add_fill_interval(wallet, cursor, max(covered_to, cursor))
        intervals = store.fill_intervals(wallet)
        log(f"{wallet[:10]} fills: page {pages}: {raw_n} rows, +{after - before} new, covered to {covered_to}")
    iv = store.fill_intervals(wallet)
    # Completeness is arithmetic over the intervals AND the absence of any recorded truncation: a millisecond whose
    # fills overflowed a page was NOT exhaustively answered, so coverage can never be complete while such an event
    # stands - even though the cursor was forced past it to let collection continue.
    truncations = store.fill_coverage_events(wallet)
    return {"status": status, "error": error, "pages": pages, "new_fills": new_fills, "intervals": iv,
            "gaps": gaps(iv, now_ms), "complete": is_complete(iv, now_ms) and not truncations,
            "first_available_ms": first_available, "truncation_events": events, "truncations_total": len(truncations)}
