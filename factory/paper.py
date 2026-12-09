"""Paper trading for promoted hypotheses. Simulation only: it scales the
family's simulated per-interval P&L by a position size and keeps score.
There is no order path here, and there is never going to be one.

Sizing: quarter-Kelly from the holdout's per-unit returns, capped at 15% of
the paper bankroll per market and 25% per correlated cluster (series) at any
moment. A daily loss limit stops new intervals for the rest of that UTC day.
Decay monitor: kill when the rolling mean of the last `window` units is < 0."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .stats import quarter_kelly

PER_MARKET_CAP = 0.15
PER_CLUSTER_CAP = 0.25


@dataclass
class PaperResult:
    pnl: float
    units: int
    days: int
    stopped_days: int
    rolling_edge: float | None
    decayed: bool
    kelly_f: float


def size_intervals(iv: pd.DataFrame, bankroll: float, f: float) -> pd.Series:
    """Dollar allocation per interval after per-market and per-cluster caps."""
    want = pd.Series(min(f, PER_MARKET_CAP) * bankroll, index=iv.index)
    want = np.minimum(want, iv.capital)                       # never more than the quote itself
    cluster = want.groupby([iv.t, iv.series]).transform("sum")
    scale = np.minimum(1.0, PER_CLUSTER_CAP * bankroll / cluster.where(cluster > 0, 1))
    alloc = want * scale
    total = alloc.groupby(iv.t).transform("sum")
    return alloc * np.minimum(1.0, bankroll / total.where(total > 0, 1))


def run_paper(iv: pd.DataFrame, holdout_units: pd.DataFrame, bankroll: float, daily_loss_limit: float,
              window: int) -> PaperResult:
    ret = (holdout_units.net / holdout_units.capital_days.where(holdout_units.capital_days > 0)).dropna()
    f = quarter_kelly(ret, cap=PER_MARKET_CAP)
    if iv.empty or f == 0:
        return PaperResult(0.0, 0, 0, 0, None, False, f)
    iv = iv.sort_values("t").copy()
    alloc = size_intervals(iv, bankroll, f)
    iv["pnl"] = iv.net_dump * (alloc / iv.capital.where(iv.capital > 0, np.inf))
    iv["day"] = iv.t.dt.strftime("%Y-%m-%d")
    kept, stopped = [], 0
    for _, d in iv.groupby("day", sort=True):
        cum = d.pnl.cumsum()
        hit = cum <= -daily_loss_limit
        if hit.any():
            stopped += 1
            d = d.loc[: hit.idxmax()]                       # include the interval that hit the limit, then stop
        kept.append(d)
    k = pd.concat(kept)
    units = k.groupby(["event", "day"]).pnl.sum()
    roll = float(units.tail(window).mean()) if len(units) >= window else None
    return PaperResult(round(float(k.pnl.sum()), 2), len(units), k.day.nunique(), stopped,
                       None if roll is None else round(roll, 4), roll is not None and roll < 0, round(f, 4))
