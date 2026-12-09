"""Hypothesis factory: invariants, gates and the honest floor, on synthetic books."""
import json
import re
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from analysis.report import derive
from factory import run as fr
from factory.families import FAMILIES, LipQuote, Longshot, kalshi_taker_fee
from factory.paper import PER_CLUSTER_CAP, PER_MARKET_CAP, run_paper, size_intervals
from factory.propose import GridProposer
from factory.registry import (HOLDOUT_PENDING, KILLED, PASSED_BACKFILL, PROMOTED, SCREEN_ALIVE, Registry,
                              TamperError)
from factory.spec import Kill, Spec
from factory.stats import benjamini_hochberg, one_sided_p, quarter_kelly

T0 = pd.Timestamp("2026-10-01", tz="UTC")
BASE = {"max_spread_c": 100, "min_hours": 0, "max_ref_gap": 99, "require_organic": False, "min_price_c": 6,
        "max_prior_move_c": None, "utc_hours": "all", "yield_band": "all", "series_scope": "all"}


def book(events=10, days=2, step_min=15, drop_every=0, seed=0, start=T0):
    """Synthetic LIP snapshots: one market per event, quiet 50/49 books paying a noisy
    subsidy. drop_every=k makes the YES bid fall 5c on every k-th snapshot (an adverse fill)."""
    rng = np.random.default_rng(seed)
    n = int(days * 24 * 60 / step_min)
    rows = []
    for e in range(events):
        for i in range(n):
            y = 4500 if drop_every and i % drop_every == drop_every - 1 else 5000
            rows.append({"ts_ns": int((start + pd.Timedelta(minutes=step_min * i)).value), "ticker": f"KXT{e}-26-A",
                         "series_ticker": "KXT", "yes_best_e4": y, "no_best_e4": 4900, "implied_spread_e4": 100,
                         "remaining_seconds": 30 * 86400, "yes_ref_gap_ticks": 0, "no_ref_gap_ticks": 0,
                         "quote_size_e2": 100 * 100, "capital_cents": 99 * 100, "target_size_e2": 100 * 100,
                         "yes_depth_scoring_e2": 2e4, "no_depth_scoring_e2": 2e4, "yes_depth_total_e2": 2e4,
                         "no_depth_total_e2": 2e4, "subsidy_cents_per_hour": float(rng.uniform(1, 9))})
    return LipQuote.prepare(derive(pd.DataFrame(rows)))


# ---------- invariants ----------

def test_no_order_path_anywhere_in_factory():
    src = "\n".join(p.read_text() for p in Path("factory").glob("*.py"))
    for bad in ("POST", "DELETE", "/portfolio/orders", "create_order", "place_order", "amend_order", "batch_orders"):
        assert bad not in src, f"factory must not contain {bad!r}"
    assert not re.search(r"\b_request\(\s*['\"](?!GET)", src)


def test_spec_rejects_anything_outside_the_family_grid():
    with pytest.raises(ValueError):
        Spec("lip_quote", {**BASE, "max_spread_c": 7}, T0.isoformat())
    with pytest.raises(ValueError):
        Spec("lip_quote", {**BASE, "code": "__import__('os').system('x')"}, T0.isoformat())
    with pytest.raises(ValueError):
        Spec("not_a_family", {}, T0.isoformat())


def test_registry_is_append_only_and_detects_edits(tmp_path):
    p = tmp_path / "r.jsonl"
    reg = Registry(p)
    h = reg.register(Spec("lip_quote", BASE, T0.isoformat()))
    assert reg.register(Spec("lip_quote", BASE, (T0 + pd.Timedelta(days=1)).isoformat())) is None  # same rule
    reg.verdict(h, "screen", KILLED, "test")
    with pytest.raises(RuntimeError):
        reg.verdict(h, "screen", SCREEN_ALIVE, "resurrect")
    lines = p.read_text().splitlines()
    rec = json.loads(lines[0])
    rec["spec"]["params"]["max_spread_c"] = 1                      # quietly tighten the rule after the fact
    lines[0] = json.dumps(rec)
    p.write_text("\n".join(lines) + "\n")
    with pytest.raises(TamperError):
        Registry(p)


def test_proposer_context_holds_only_in_sample_screens(tmp_path):
    reg = Registry(tmp_path / "r.jsonl")
    h = reg.register(Spec("lip_quote", BASE, T0.isoformat()))
    reg.verdict(h, "screen", SCREEN_ALIVE, "ok", {"net_day_per_1k": 5})
    reg.verdict(h, "holdout", HOLDOUT_PENDING, "secret", {"net_day_per_1k": 999})
    ctx = fr.context(reg)
    assert ctx and "999" not in json.dumps(ctx) and "secret" not in json.dumps(ctx)


def test_grid_proposer_never_repeats_a_rule():
    taken = set()
    a = GridProposer(1).propose(50, ["lip_quote"], taken, T0.isoformat(), "live")
    b = GridProposer(1).propose(50, ["lip_quote"], taken, T0.isoformat(), "live")
    keys = [s.param_key for s in a + b]
    assert len(a) == len(b) == 50 and len(set(keys)) == 100


# ---------- math ----------

def test_kalshi_fee_rounds_up_per_order():
    assert kalshi_taker_fee(0.50, 100) == pytest.approx(1.75)
    assert kalshi_taker_fee(0.50, 1) == pytest.approx(0.02)       # 0.0175 -> 2 cents
    assert kalshi_taker_fee(0.03, 100) == pytest.approx(0.21)     # 0.2037 -> 21 cents


def test_benjamini_hochberg_counts_every_test():
    p = {"a": 0.001, "b": 0.02, "c": 0.04}
    assert benjamini_hochberg(p, 0.05) == {"a", "b", "c"}
    p.update({f"dead{i}": 1.0 for i in range(47)})                # 50 tests: only the strongest survives
    assert benjamini_hochberg(p, 0.05) == {"a"}


def test_small_samples_never_look_significant():
    assert one_sided_p(np.ones(29) + np.arange(29) * 0.01) == 1.0
    assert one_sided_p(np.random.default_rng(0).normal(1, 0.1, 400)) < 1e-6


def test_quarter_kelly_is_capped():
    assert quarter_kelly([0.5, 0.6, 0.55]) == PER_MARKET_CAP
    assert quarter_kelly([-0.1, -0.2]) == 0.0


# ---------- families ----------

def test_lip_quote_units_are_event_days():
    d = book(events=3, days=2)
    u = LipQuote.evaluate(d, BASE)
    assert len(u) == 3 * 2 and (u.net > 0).all() and (u.net == u.net_alt).all()


def test_lip_quote_adverse_fills_cost_money():
    u = LipQuote.evaluate(book(events=3, days=2, drop_every=4), BASE)
    assert u.net.sum() < 0                                         # 5c drop on 100 lots dwarfs the subsidy


def test_longshot_needs_settlements_and_pays_fees():
    d = book(events=4, days=1)
    d.loc[:, "no_best_e4"] = 9700                                   # YES ask 3c, NO ask 50c
    p = {"side": "buy_longshot", "threshold_c": 3, "min_hours": 1, "max_spread_c": 100}
    assert Longshot.evaluate(d, p, None).empty
    st = pd.DataFrame({"ticker": [f"KXT{e}-26-A" for e in range(4)], "result": ["no", "no", "no", "yes"]})
    u = Longshot.evaluate(d, p, st)
    fee = kalshi_taker_fee(0.03, 100) / 100
    assert u.net.sum() == pytest.approx(1 - 4 * (0.03 + fee))


# ---------- pipeline ----------

def _cycle(tmp_path, data, as_of, mode, spec_params, kill=Kill()):
    reg = Registry(tmp_path / "registry.jsonl")
    h = reg.register(Spec("lip_quote", spec_params, as_of.isoformat(), mode, kill=kill))
    fr.screen(reg, h, data[data.t < as_of], None)
    if reg.status(h) != KILLED:
        fr.holdout(reg, data, data.t.max(), None)
    return reg, h


def test_screen_kills_a_losing_rule(tmp_path):
    d = book(events=6, days=2, drop_every=4)
    reg, h = _cycle(tmp_path, d, T0 + pd.Timedelta(days=1), "live", BASE)
    assert reg.status(h) == KILLED and "net" in reg.last(h)["reason"]


def test_too_little_holdout_stays_pending_never_promotes(tmp_path):
    d = book(events=10, days=4)
    reg, h = _cycle(tmp_path, d, T0 + pd.Timedelta(days=2), "live", BASE)
    assert reg.status(h) == HOLDOUT_PENDING                         # 20 units < 380: no verdict yet
    assert "20/380" in reg.last(h)["reason"]


def test_holdout_times_out_to_dead(tmp_path):
    d = book(events=5, days=4)
    reg, h = _cycle(tmp_path, d, T0 + pd.Timedelta(days=2), "live", BASE,
                    Kill(holdout_max_days=1))
    assert reg.status(h) == KILLED and "holdout units after" in reg.last(h)["reason"]


def test_full_gate_promotes_live_but_never_backfill(tmp_path):
    d = book(events=200, days=4)                                    # 200 events x 2 holdout days = 400 units
    split = T0 + pd.Timedelta(days=2)
    reg, h = _cycle(tmp_path / "live", d, split, "live", BASE)
    assert reg.status(h) == PROMOTED, reg.last(h)
    reg2, h2 = _cycle(tmp_path / "bf", d, split, "backfill", BASE)
    assert reg2.status(h2) == PASSED_BACKFILL


def test_bh_over_the_whole_log_can_kill_a_real_survivor(tmp_path):
    d = book(events=200, days=4)
    split = T0 + pd.Timedelta(days=2)
    reg = Registry(tmp_path / "registry.jsonl")
    h = reg.register(Spec("lip_quote", BASE, split.isoformat()))
    fr.screen(reg, h, d[d.t < split], None)
    assert reg.status(h) == SCREEN_ALIVE
    # make the holdout barely positive and noisy: p is weak
    rng = np.random.default_rng(3)
    d2 = d.copy()
    later = d2.t >= split
    d2.loc[later, "subsidy_cents_per_hour"] = rng.normal(0.02, 5, later.sum())
    for i in range(400):                                            # 400 dead hypotheses already in the log
        reg.register(Spec("lip_quote", {**BASE, "min_price_c": [6, 10, 20][i % 3], "min_hours": [0, 2, 4, 8, 24][i // 3 % 5],
                                       "max_ref_gap": [0, 1, 2, 99][i // 15 % 4], "utc_hours": ["all", "13-24", "0-13"][i // 60 % 3],
                                       "yield_band": ["all", "low", "high"][i // 180 % 3]}, split.isoformat()))
    fr.holdout(reg, d2, d2.t.max(), None)
    assert reg.status(h) == KILLED


# ---------- paper ----------

def test_paper_sizing_respects_market_and_cluster_caps():
    iv = pd.DataFrame({"t": [T0] * 4, "series": ["A", "A", "A", "B"], "capital": [1e6] * 4})
    alloc = size_intervals(iv, 1000, 0.5)
    assert (alloc <= PER_MARKET_CAP * 1000 + 1e-9).all()
    assert alloc[iv.series == "A"].sum() <= PER_CLUSTER_CAP * 1000 + 1e-9


def test_paper_decay_monitor_kills():
    d = book(events=60, days=2, drop_every=4)
    iv = LipQuote.paper_frame(d, BASE)
    hold = pd.DataFrame({"net": [1.0, 1.2, 0.8, 1.1], "capital_days": [10.0] * 4, "event": list("abcd")})
    r = run_paper(iv, hold, bankroll=1000, daily_loss_limit=1e9, window=50)
    assert r.decayed and r.rolling_edge < 0


def test_paper_daily_loss_limit_stops_the_day():
    d = book(events=60, days=2, drop_every=4)
    iv = LipQuote.paper_frame(d, BASE)
    hold = pd.DataFrame({"net": [1.0, 1.2, 0.8, 1.1], "capital_days": [10.0] * 4, "event": list("abcd")})
    capped = run_paper(iv, hold, bankroll=1000, daily_loss_limit=5, window=50)
    free = run_paper(iv, hold, bankroll=1000, daily_loss_limit=1e9, window=50)
    assert capped.stopped_days == 2 and capped.pnl > free.pnl
