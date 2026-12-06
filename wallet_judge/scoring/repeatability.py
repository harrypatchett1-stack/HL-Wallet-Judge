"""Repeatability: a SCREENING FILTER over monthly Impact %, approved by Harry 2026-12-06.

Labels describe historical results only. They are not predictions or guarantees.
Six calculable months is the minimum descriptive sample, not proof.

Uses months whose Impact % is calculable (status ok or approximate) and that had at least one fill.
Labels, first match wins:
  1. insufficient      fewer than `min_months` calculable months
  2. negative          median <= 0 and total <= 0
  3. one_month_driven  best month > 50% of the sum of positive months, or mean excluding best <= 0
  4. volatile          worst month loses more than the median positive month gains
  5. sustained         positive-month ratio >= 0.67, median > 0, mean excluding best > 0
  6. mixed             everything else
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from statistics import mean, median
from typing import Optional, Sequence

DISCLAIMER = "Screening label describing historical results only; not a prediction or guarantee."


@dataclass
class RepeatabilityConfig:
    min_months: int = 6
    max_best_share: float = 0.5
    min_positive_ratio: float = 0.67
    window: Optional[int] = None       # None = all calculable months; else the last N


@dataclass
class Repeatability:
    label: str
    calculable_months: int
    positive_months: int
    positive_ratio: Optional[float]
    median_pct: Optional[float]
    total_pct: Optional[float]
    best_pct: Optional[float]
    worst_pct: Optional[float]
    best_share_of_positive: Optional[float]
    mean_ex_best_pct: Optional[float]
    median_positive_pct: Optional[float]
    approximate_months: int
    reason: str
    disclaimer: str = DISCLAIMER

    def to_dict(self) -> dict:
        return asdict(self)


def classify(values: Sequence[float], cfg: RepeatabilityConfig = RepeatabilityConfig(),
             approximate_months: int = 0) -> Repeatability:
    x = list(values)
    n = len(x)
    if n == 0:
        return Repeatability("insufficient", 0, 0, None, None, None, None, None, None, None, None,
                             approximate_months, "no months with calculable Impact %")
    pos = [v for v in x if v > 0]
    best, worst = max(x), min(x)
    rest = list(x)
    rest.remove(best)
    ex_best = mean(rest) if rest else None
    share = (best / sum(pos)) if pos and best > 0 else None
    med_pos = median(pos) if pos else None
    r = Repeatability("", n, len(pos), len(pos) / n, median(x), sum(x), best, worst, share, ex_best, med_pos,
                      approximate_months, "")

    if n < cfg.min_months:
        r.label, r.reason = "insufficient", f"{n} calculable month(s); minimum descriptive sample is {cfg.min_months}"
    elif r.median_pct <= 0 and r.total_pct <= 0:
        r.label, r.reason = "negative", f"median {r.median_pct:+.2f}%, total {r.total_pct:+.2f}%"
    elif (share is not None and share > cfg.max_best_share) or ex_best is None or ex_best <= 0:
        why = []
        if share is not None and share > cfg.max_best_share:
            why.append(f"best month is {share:.0%} of positive months")
        if ex_best is None or ex_best <= 0:
            why.append(f"average without best month {ex_best:+.2f}%" if ex_best is not None else "no other months")
        r.label, r.reason = "one_month_driven", "; ".join(why)
    elif med_pos is not None and worst < -med_pos:
        r.label, r.reason = "volatile", f"worst month {worst:+.2f}% vs median positive month {med_pos:+.2f}%"
    elif r.positive_ratio >= cfg.min_positive_ratio and r.median_pct > 0 and ex_best > 0:
        r.label, r.reason = "sustained", (f"{len(pos)}/{n} months positive, best month "
                                          f"{share:.0%} of positive months")
    else:
        r.label, r.reason = "mixed", f"{len(pos)}/{n} months positive"
    return r


def repeatability_from_months(months: Sequence[dict], cfg: RepeatabilityConfig = RepeatabilityConfig()) -> Repeatability:
    usable = [m for m in months if m["impact_pct"] is not None and m["fills"] > 0
              and m["impact_status"] in ("ok", "approximate")]
    if cfg.window:
        usable = usable[-cfg.window:]
    return classify([m["impact_pct"] for m in usable], cfg,
                    approximate_months=sum(1 for m in usable if m["impact_status"] == "approximate"))
