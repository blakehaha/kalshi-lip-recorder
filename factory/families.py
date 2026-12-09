"""Hypothesis families. Each family is a fixed, reviewed code template; a
hypothesis only chooses its parameters from the family's grid. That keeps the
proposer (grid or LLM) from ever writing code that runs.

evaluate() returns one row per *independent unit*: an event-day. Markets of
the same event on the same day move together, so they count once.
Columns: unit, event, day, net (pessimistic $), net_alt (optimistic $),
capital_days ($-days at risk), n (intervals or entries).
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from analysis.paper_quote import H1_SLOW, MAX_GAP_MIN, Rule, pairs, simulate  # noqa: E402

UNIT_COLS = ["unit", "event", "day", "net", "net_alt", "capital_days", "n"]


def kalshi_taker_fee(price: float | np.ndarray, contracts: float | np.ndarray = 1.0):
    """Kalshi taker fee: 0.07 * C * P * (1 - P), rounded UP to the cent per order."""
    raw = 0.07 * np.asarray(contracts) * np.asarray(price) * (1 - np.asarray(price))
    return np.ceil(np.round(raw * 100, 9)) / 100


def _units(frame: pd.DataFrame, net: str, net_alt: str, cap_days: pd.Series) -> pd.DataFrame:
    if frame.empty:
        return pd.DataFrame(columns=UNIT_COLS)
    f = frame.assign(day=frame.t.dt.strftime("%Y-%m-%d"), _cap=cap_days)
    g = f.groupby(["event", "day"])
    u = pd.DataFrame({"net": g[net].sum(), "net_alt": g[net_alt].sum(), "capital_days": g._cap.sum(),
                      "n": g.size()}).reset_index()
    u["unit"] = u.event + "|" + u.day
    return u[UNIT_COLS]


class Family:
    name = ""
    grid: dict = {}
    needs = "snapshots"

    @classmethod
    def validate(cls, params: dict) -> None:
        if set(params) != set(cls.grid):
            raise ValueError(f"{cls.name}: params must be exactly {sorted(cls.grid)}, got {sorted(params)}")
        for k, v in params.items():
            if v not in cls.grid[k]:
                raise ValueError(f"{cls.name}: {k}={v!r} not in {cls.grid[k]}")

    @classmethod
    def size(cls) -> int:
        return math.prod(len(v) for v in cls.grid.values())


SLOW_SERIES = H1_SLOW.series


class LipQuote(Family):
    """Quote target size at the best bid on both sides of an LIP market.
    P&L = subsidy minus adverse fills (analysis.paper_quote.simulate): a fill is
    inferred only when the best bid trades through our level; 'dump' pays the
    taker fee to exit at the new bid, 'mark' values at the new mid."""
    name = "lip_quote"
    grid = {
        "max_spread_c": [1, 2, 3, 5, 100],
        "min_hours": [0, 2, 4, 8, 24],
        "max_ref_gap": [0, 1, 2, 99],
        "require_organic": [False, True],
        "min_price_c": [6, 10, 20],
        "max_prior_move_c": [None, 0, 1, 2],     # skip if mid moved more than this since the last snapshot
        "utc_hours": ["all", "13-24", "0-13"],   # US daytime vs overnight
        "yield_band": ["all", "low", "high"],    # low: < $20/day per $1k, high: >= $20
        "series_scope": ["all", "slow"],         # slow = the H1 multi-day series list
    }

    @staticmethod
    def prepare(df: pd.DataFrame) -> pd.DataFrame:
        d = df.sort_values(["ticker", "ts_ns"]).copy()
        g = d.groupby("ticker")
        prev_gap_min = (d.ts_ns - g.ts_ns.shift(1)) / 6e10
        d["prior_move"] = (d.mid - g.mid.shift(1)).abs().where(prev_gap_min <= MAX_GAP_MIN)
        return pairs(d)

    @classmethod
    def mask(cls, d: pd.DataFrame, p: dict) -> pd.Series:
        rule = Rule(max_spread_c=p["max_spread_c"], min_hours=p["min_hours"], max_ref_gap=p["max_ref_gap"],
                    require_organic=p["require_organic"], min_price_c=p["min_price_c"],
                    series=SLOW_SERIES if p["series_scope"] == "slow" else ())
        m = rule.mask(d)
        if p["max_prior_move_c"] is not None:
            m &= d.prior_move.notna() & (d.prior_move <= p["max_prior_move_c"])
        if p["utc_hours"] != "all":
            lo, hi = map(int, p["utc_hours"].split("-"))
            m &= d.t.dt.hour.between(lo, hi - 1)
        if p["yield_band"] == "low":
            m &= d.yield_day_k < 20
        elif p["yield_band"] == "high":
            m &= d.yield_day_k >= 20
        return m

    @classmethod
    def intervals(cls, prepared: pd.DataFrame, p: dict) -> pd.DataFrame:
        return simulate(prepared[cls.mask(prepared, p)])

    @classmethod
    def paper_frame(cls, prepared: pd.DataFrame, p: dict, settlements=None) -> pd.DataFrame:
        return cls.intervals(prepared, p)

    @classmethod
    def evaluate(cls, prepared: pd.DataFrame, p: dict, settlements=None) -> pd.DataFrame:
        s = cls.intervals(prepared, p)
        return _units(s, "net_dump", "net_mark", s.capital * s.gap_h / 24)


class Longshot(Family):
    """Favorite-longshot bias: take one side with a taker order at the ask and
    hold to settlement. 'buy_favorite' buys the side priced >= 100 - X cents;
    'buy_longshot' buys the side priced <= X. One entry per market (its first
    qualifying snapshot). Needs settled outcomes (python -m factory settle)."""
    name = "longshot"
    needs = "settlements"
    grid = {
        "side": ["buy_favorite", "buy_longshot"],
        "threshold_c": [3, 5, 10, 15, 20],
        "min_hours": [1, 4, 24, 72],
        "max_spread_c": [1, 2, 5, 100],
    }

    @classmethod
    def entries(cls, df: pd.DataFrame, p: dict, settlements: pd.DataFrame | None) -> pd.DataFrame:
        if settlements is None or settlements.empty:
            return pd.DataFrame()
        res = settlements.set_index("ticker").result
        d = df[df.ticker.isin(res.index) & ~df.one_sided].copy()
        yes_ask, no_ask = (1e4 - d.no_best_e4) / 1e4, (1e4 - d.yes_best_e4) / 1e4   # integer math: no 0.0300000001
        x = p["threshold_c"] / 100
        if p["side"] == "buy_favorite":
            take_yes = yes_ask >= 1 - x
            take_no = no_ask >= 1 - x
        else:
            take_yes = yes_ask <= x
            take_no = no_ask <= x
        ok = ((d.implied_spread_e4 / 100 <= p["max_spread_c"]) & (d.remaining_seconds >= p["min_hours"] * 3600)
              & (take_yes | take_no) & (yes_ask > 0) & (yes_ask < 1))
        d = d[ok].assign(buy_yes=take_yes[ok], price=np.where(take_yes[ok], yes_ask[ok], no_ask[ok]))
        d = d.sort_values("ts_ns").groupby("ticker").head(1)
        won = np.where(d.buy_yes, d.ticker.map(res) == "yes", d.ticker.map(res) == "no")
        fee = kalshi_taker_fee(d.price, 100) / 100        # per contract, on a 100-lot order
        d["net"] = np.where(won, 1.0, 0.0) - d.price - fee
        return d

    @classmethod
    def paper_frame(cls, df: pd.DataFrame, p: dict, settlements=None) -> pd.DataFrame:
        e = cls.entries(df, p, settlements)
        if e.empty:
            return pd.DataFrame(columns=["t", "event", "series", "capital", "net_dump"])
        return pd.DataFrame({"t": e.t, "event": e.event, "series": e.series_ticker,
                             "capital": e.price * 100, "net_dump": e.net * 100})   # a 100-lot per entry

    @classmethod
    def evaluate(cls, df: pd.DataFrame, p: dict, settlements=None) -> pd.DataFrame:
        e = cls.entries(df, p, settlements)
        if e.empty:
            return pd.DataFrame(columns=UNIT_COLS)
        held_days = (e.remaining_seconds / 86400).clip(lower=1 / 24)
        return _units(e.assign(net_alt=e.net), "net", "net_alt", e.price * held_days)


FAMILIES: dict[str, type[Family]] = {f.name: f for f in (LipQuote, Longshot)}
