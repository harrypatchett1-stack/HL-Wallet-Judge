"""Early edge v3: delayed-copy proxy on 5m candles. Approved by Harry 2026-12-06.

Separate from Impact, repeatability and velocity. Never used as a penalty while data is insufficient.

Entries   opening/adding orders; entries in the same coin+direction within 1h of a cluster's first entry
          are merged into it. d = +1 long, -1 short. t0 = first fill.
Copy in   C0  = close of the first 5m candle closing at or after t0   (0-5 min delay PROXY only; it does not
          model slippage, queueing, or delays beyond 5 min)
Exit ref  C60 = 5m close exactly 60 min after C0's close
Gross     d * (C60 - C0) / C0, bps
Net est.  gross - 9 bps (two base-tier taker fees ONLY; excludes slippage, funding, extra delay)
Success   gross > 0. Hit rate = successes / eligible entries.
Labels    insufficient_data              < 30 eligible entries (neutral)
          positive_delayed_entry_edge    hit >= 55% AND median gross > 0 AND median net > 0
          not_positive_after_fees        hit >= 55% AND median gross > 0 AND median net <= 0
          no_delayed_entry_edge          everything else
Context   run-up = d * (wallet fill price - 5m close at or before t0 - 60m) / that close
          delay cost = wallet's own 60m return from its fill price - copy gross (not part of the label)
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from statistics import median
from typing import Optional, Sequence

from ..models import Candle
from ..trades import Order, _opening_size

BAR5 = 5 * 60_000
HOUR = 3_600_000
LIMITATION = ("Hyperliquid serves only the latest 5000 5m candles (~17 days). History beyond that exists only "
              "where Wallet Judge has collected candles itself on earlier runs.")
COST_NOTE = "9 bps = two base-tier taker fees (0.045% each) only; excludes slippage, funding and extra copy delay."


@dataclass
class EdgeConfig:
    min_entries: int = 30
    min_hit_rate: float = 0.55
    fee_bps: float = 9.0
    merge_window_ms: int = HOUR
    horizon_ms: int = HOUR


@dataclass
class EdgeEntry:
    coin: str
    direction: int
    t0_ms: int
    wallet_px: float
    copy_px: Optional[float]
    exit_px: Optional[float]
    gross_bps: Optional[float]
    net_bps: Optional[float]
    runup_bps: Optional[float]
    delay_cost_bps: Optional[float]
    eligible: bool
    reason: str = ""


@dataclass
class EdgeResult:
    label: str
    eligible_entries: int
    total_entries: int
    hit_rate: Optional[float]
    median_gross_bps: Optional[float]
    median_net_bps: Optional[float]
    median_runup_bps: Optional[float]
    median_delay_cost_bps: Optional[float]
    window_start_ms: Optional[int]
    window_end_ms: Optional[int]
    window_days: Optional[float]
    reason: str
    limitation: str = LIMITATION
    cost_note: str = COST_NOTE
    delay_note: str = "Copy entry = first 5m close at/after the wallet's entry: a 0-5 minute delay proxy only."
    entries: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def merge_entries(orders: Sequence[Order], window_ms: int = HOUR) -> list[Order]:
    out, anchor = [], {}
    for o in sorted((o for o in orders if o.is_opening), key=lambda o: o.first_ms):
        key = (o.coin, o.direction)
        a = anchor.get(key)
        if a is not None and o.first_ms - a.first_ms <= window_ms:
            continue
        anchor[key] = o
        out.append(o)
    return out


def _vwap_open(o: Order) -> float:
    return o.opening_notional / sum(_opening_size(f) for f in o.fills)


def evaluate_entry(o: Order, closes: dict[int, float], cfg: EdgeConfig) -> EdgeEntry:
    """closes: 5m candle CLOSE time (open + 5m) -> close price, for o.coin."""
    t0, d, p = o.first_ms, o.direction, _vwap_open(o)
    c0_t = -(-t0 // BAR5) * BAR5                     # first 5m close at or after t0
    c0, c60 = closes.get(c0_t), closes.get(c0_t + cfg.horizon_ms)
    pre = closes.get(((t0 - HOUR) // BAR5) * BAR5)   # last 5m close at or before t0 - 60m
    runup = d * (p - pre) / pre * 1e4 if pre else None
    if c0 is None or c60 is None:
        return EdgeEntry(o.coin, d, t0, p, c0, c60, None, None, runup, None, False, "no 5m candle data")
    gross = d * (c60 - c0) / c0 * 1e4
    own = d * (c60 - p) / p * 1e4
    return EdgeEntry(o.coin, d, t0, p, c0, c60, gross, gross - cfg.fee_bps, runup, own - gross, True)


def early_edge(orders: Sequence[Order], candles_5m: dict[str, Sequence[Candle]],
               cfg: EdgeConfig = EdgeConfig()) -> EdgeResult:
    closes = {coin: {c.open_ms + BAR5: c.c for c in cs} for coin, cs in candles_5m.items()}
    entries = [evaluate_entry(o, closes.get(o.coin, {}), cfg) for o in merge_entries(orders, cfg.merge_window_ms)]
    el = [e for e in entries if e.eligible]
    n = len(el)
    times = [c.open_ms for cs in candles_5m.values() for c in cs]
    ws, we = (min(times), max(times) + BAR5) if times else (None, None)
    med = lambda xs: median(xs) if xs else None
    hit = (sum(1 for e in el if e.gross_bps > 0) / n) if n else None
    mg, mn = med([e.gross_bps for e in el]), med([e.net_bps for e in el])
    res = EdgeResult("", n, len(entries), hit, mg, mn, med([e.runup_bps for e in el if e.runup_bps is not None]),
                     med([e.delay_cost_bps for e in el]), ws, we, (we - ws) / 86_400_000 if ws else None, "",
                     entries=[asdict(e) for e in entries])
    if n < cfg.min_entries:
        res.label, res.reason = "insufficient_data", f"{n} eligible entries; {cfg.min_entries} required"
    elif hit < cfg.min_hit_rate or mg <= 0:
        res.label = "no_delayed_entry_edge"
        res.reason = f"hit rate {hit:.0%} (need {cfg.min_hit_rate:.0%}), median gross {mg:+.1f} bps (need > 0)"
    elif mn <= 0:
        res.label = "not_positive_after_fees"
        res.reason = f"median gross {mg:+.1f} bps but median after est. fees {mn:+.1f} bps"
    else:
        res.label = "positive_delayed_entry_edge"
        res.reason = f"hit rate {hit:.0%}, median gross {mg:+.1f} bps, after est. fees {mn:+.1f} bps"
    return res
