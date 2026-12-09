"""Statistics for the gate. Deliberately simple and conservative."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd


def one_sided_p(x: np.ndarray | pd.Series) -> float:
    """p-value for H0: mean <= 0 vs H1: mean > 0, t-statistic with a normal tail.
    Fewer than 30 units or zero variance returns 1.0: not enough to claim anything."""
    x = np.asarray(x, dtype=float)
    n = len(x)
    if n < 30:
        return 1.0
    sd = x.std(ddof=1)
    if not np.isfinite(sd) or sd == 0:
        return 1.0
    t = x.mean() / (sd / math.sqrt(n))
    return 0.5 * math.erfc(t / math.sqrt(2))


def benjamini_hochberg(pvals: dict[str, float], q: float) -> set[str]:
    """Ids that survive BH at level q. m counts EVERY hypothesis passed in."""
    items = sorted(pvals.items(), key=lambda kv: kv[1])
    m = len(items)
    cutoff = 0
    for i, (_, p) in enumerate(items, 1):
        if p <= q * i / m:
            cutoff = i
    return {h for h, _ in items[:cutoff]}


def top_event_share(units: pd.DataFrame) -> float:
    """Share of total positive net that comes from the single best event."""
    total = units.net.sum()
    if total <= 0:
        return 1.0
    return float(units.groupby("event").net.sum().max() / total)


def per_1k_day(units: pd.DataFrame, col: str = "net") -> float:
    cap = units.capital_days.sum()
    return float(units[col].sum() / cap * 1000) if cap > 0 else 0.0


def quarter_kelly(returns: np.ndarray | pd.Series, cap: float = 0.15) -> float:
    """Quarter of the Kelly fraction mean/var for per-$ returns, clipped to [0, cap]."""
    r = np.asarray(returns, dtype=float)
    if len(r) < 2 or r.var(ddof=1) == 0:
        return 0.0
    return float(np.clip(0.25 * r.mean() / r.var(ddof=1), 0.0, cap))
