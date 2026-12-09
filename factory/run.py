"""One factory cycle: propose -> register (frozen) -> screen -> holdout gate -> paper -> digest.

    python -m factory run                                  # live mode, as of now, 100 grid hypotheses
    python -m factory run --proposer llm                   # Claude proposes (needs FACTORY_MODEL)
    python -m factory run --mode backfill --as-of 2026-09-25 --state /tmp/bf   # dry run on old data
    python -m factory settle                               # fetch outcomes (read-only GETs)
    python -m factory digest

Time is data time: "now" is the newest snapshot loaded, so a backfill run
behaves the same as a live run would have on that day.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from analysis.report import ROOT, load  # noqa: E402

from .families import FAMILIES, LipQuote  # noqa: E402
from .paper import run_paper  # noqa: E402
from .propose import GridProposer, LLMProposer  # noqa: E402
from .registry import (HOLDOUT_PENDING, KILLED, PASSED_BACKFILL, PROMOTED, SCREEN_ALIVE,  # noqa: E402
                       Registry)
from .stats import benjamini_hochberg, one_sided_p, per_1k_day, top_event_share  # noqa: E402

STATE = Path(__file__).resolve().parent / "state"


def _settlements(state: Path) -> pd.DataFrame | None:
    f = state / "settlements.csv"
    return pd.read_csv(f) if f.exists() else None


def _metrics(u: pd.DataFrame) -> dict:
    if u.empty:
        return {"units": 0}
    return {"units": int(len(u)), "events": int(u.event.nunique()), "net_$": round(float(u.net.sum()), 2),
            "net_alt_$": round(float(u.net_alt.sum()), 2), "net_day_per_1k": round(per_1k_day(u), 2),
            "net_alt_day_per_1k": round(per_1k_day(u, "net_alt"), 2),
            "top_event_share": round(top_event_share(u), 3), "p": round(one_sided_p(u.net), 5)}


def screen(reg: Registry, hid: str, ins: pd.DataFrame, settle) -> None:
    s = reg.specs[hid]
    fam = FAMILIES[s.family]
    if fam.needs == "settlements" and settle is None:
        reg.verdict(hid, "screen", KILLED, "no settlement data; run `python -m factory settle` first")
        return
    u = fam.evaluate(ins, s.params, settle)
    m = _metrics(u)
    k = s.kill
    if m["units"] < k.screen_min_units:
        why = f"only {m['units']} in-sample units (< {k.screen_min_units})"
    elif m["net_$"] <= 0 or m["net_alt_$"] <= 0:
        why = f"in-sample net {m['net_$']:+} pessimistic / {m['net_alt_$']:+} optimistic"
    elif m["top_event_share"] > k.max_top_event_share:
        why = f"{m['top_event_share']:.0%} of net from one event"
    else:
        reg.verdict(hid, "screen", SCREEN_ALIVE, "positive in-sample under both fill models", m)
        return
    reg.verdict(hid, "screen", KILLED, why, m)


def holdout(reg: Registry, data: pd.DataFrame, now: pd.Timestamp, settle) -> None:
    """Judge every screen survivor on data recorded after it was registered.
    BH runs over every hypothesis in the log; a dead one counts with p = 1."""
    pending = reg.by_status(SCREEN_ALIVE, HOLDOUT_PENDING)
    units, pvals = {}, {h: 1.0 for h in reg.specs}
    for h in pending:
        s = reg.specs[h]
        u = FAMILIES[s.family].evaluate(data[data.t >= pd.Timestamp(s.registered_at)], s.params, settle)
        units[h] = u
        if len(u) >= s.kill.holdout_min_units:
            pvals[h] = one_sided_p(u.net)
    q = min((reg.specs[h].kill.fdr_q for h in pending), default=0.10)
    survivors = benjamini_hochberg(pvals, q)
    for h in pending:
        s, u = reg.specs[h], units[h]
        m = _metrics(u)
        age_days = (now - pd.Timestamp(s.registered_at)).total_seconds() / 86400
        if m["units"] < s.kill.holdout_min_units:
            if age_days > s.kill.holdout_max_days:
                reg.verdict(h, "holdout", KILLED, f"only {m['units']} holdout units after "
                            f"{s.kill.holdout_max_days} days (need {s.kill.holdout_min_units})", m, at=str(now))
            elif reg.status(h) == SCREEN_ALIVE or reg.last(h).get("metrics", {}).get("units") != m["units"]:
                reg.verdict(h, "holdout", HOLDOUT_PENDING,
                            f"{m['units']}/{s.kill.holdout_min_units} holdout units", m, at=str(now))
            continue
        m["bh_m"] = len(pvals)
        if h not in survivors:
            reg.verdict(h, "holdout", KILLED, f"p={m['p']} fails BH at q={q} over {len(pvals)} tests", m, at=str(now))
        elif m["net_$"] <= 0 or m["net_alt_$"] <= 0:
            reg.verdict(h, "holdout", KILLED, "holdout net not positive under both fill models", m, at=str(now))
        elif m["top_event_share"] > s.kill.max_top_event_share:
            reg.verdict(h, "holdout", KILLED, "holdout net concentrated in one event", m, at=str(now))
        elif s.mode == "backfill":
            reg.verdict(h, "holdout", PASSED_BACKFILL, "passed, but on data already seen; register live", m, at=str(now))
        else:
            reg.verdict(h, "holdout", PROMOTED, "passed every gate; paper only", m, at=str(now))


def paper(reg: Registry, data: pd.DataFrame, now: pd.Timestamp, settle, bankroll: float, loss_limit: float) -> dict:
    out = {}
    for h in reg.by_status(PROMOTED):
        s = reg.specs[h]
        promoted_at = pd.Timestamp(next(v["at"] for v in reg.verdicts[h] if v["status"] == PROMOTED))
        fam = FAMILIES[s.family]
        hold = fam.evaluate(data[(data.t >= pd.Timestamp(s.registered_at)) & (data.t < promoted_at)], s.params, settle)
        iv = fam.paper_frame(data[data.t >= promoted_at], s.params, settle)
        r = run_paper(iv, hold, bankroll, loss_limit, s.kill.decay_window)
        out[h] = r.__dict__
        if r.decayed:
            reg.verdict(h, "paper", KILLED, f"rolling {s.kill.decay_window}-unit edge {r.rolling_edge} < 0",
                        r.__dict__, at=str(now))
    return out


def context(reg: Registry) -> list[dict]:
    """In-sample screen results only. Holdout numbers never go back to a proposer."""
    rows = []
    for h, s in reg.specs.items():
        scr = next((v for v in reg.verdicts.get(h, []) if v["stage"] == "screen"), None)
        if scr:
            rows.append({"family": s.family, "params": s.params, "screen": scr["status"], "reason": scr["reason"],
                         "net_day_per_1k": scr["metrics"].get("net_day_per_1k")})
    return rows


def digest(reg: Registry, now, paper_res: dict | None = None) -> str:
    st = [reg.status(h) for h in reg.specs]
    c = lambda x: sum(1 for v in st if v == x)
    alive = reg.by_status(SCREEN_ALIVE, HOLDOUT_PENDING, PROMOTED)
    best = max(alive, key=lambda h: reg.last(h).get("metrics", {}).get("net_day_per_1k", float("-inf")), default=None)
    best_s = (f"best alive {reg.last(best)['metrics'].get('net_day_per_1k'):+}/day per $1k "
              f"({best}, {reg.last(best)['metrics'].get('units', 0)} units)") if best else "no survivors"
    pnl = sum(r["pnl"] for r in (paper_res or {}).values())
    return (f"{pd.Timestamp(now):%Y-%m-%d %H:%M} | tested {len(st)} | killed {c(KILLED)} | "
            f"holdout {c(SCREEN_ALIVE) + c(HOLDOUT_PENDING)} | paper {c(PROMOTED)} (P&L ${pnl:+.2f}) | "
            f"backfill-pass {c(PASSED_BACKFILL)} | {best_s}")


def cmd_run(a) -> None:
    state = Path(a.state)
    reg = Registry(state / "registry.jsonl")
    data = LipQuote.prepare(load(a.data))
    now = data.t.max()
    as_of = now
    if a.as_of:
        as_of = pd.Timestamp(a.as_of)
        as_of = as_of.tz_localize("UTC") if as_of.tzinfo is None else as_of.tz_convert("UTC")
    if a.mode == "live" and a.as_of:
        sys.exit("live mode registers as of the newest data; --as-of is for backfill only")
    if a.mode == "backfill" and not a.as_of:
        sys.exit("backfill needs --as-of: the instant the hypotheses are pretended to be registered")
    settle = _settlements(state)
    fams = [f for f in a.families.split(",") if FAMILIES[f].needs != "settlements" or settle is not None]

    taken = {s.param_key for s in reg.specs.values() if s.mode == a.mode}
    prop = LLMProposer(GridProposer(a.seed)) if a.proposer == "llm" else GridProposer(a.seed)
    specs = prop.propose(a.n, fams, taken, as_of.isoformat(), a.mode, context(reg))
    ins = data[data.t < as_of]
    new = [h for h in (reg.register(s) for s in specs) if h]
    for h in new:
        screen(reg, h, ins, settle)
    holdout(reg, data, now if a.mode == "live" else data.t.max(), settle)
    pr = paper(reg, data, now, settle, a.bankroll, a.daily_loss_limit)

    line = digest(reg, now, pr)
    print(line)
    with (state / "digest.log").open("a") as f:
        f.write(line + "\n")
    if a.verbose:
        alive = reg.by_status(SCREEN_ALIVE, HOLDOUT_PENDING, PROMOTED, PASSED_BACKFILL)
        for h in alive:
            print(f"  {h} {reg.status(h):20s} {json.dumps(reg.specs[h].params)} {reg.last(h)['reason']}")
        def bucket(r: str) -> str:
            if "in-sample units" in r or "holdout units" in r:
                return "too few independent event-days"
            if " net " in f" {r} " or r.startswith("in-sample net") or "net not positive" in r:
                return "lost money under a fill model"
            if "one event" in r:
                return "profit came from one event"
            return r[:50]
        reasons = pd.Series([bucket(reg.last(h)["reason"]) for h in reg.by_status(KILLED)]).value_counts()
        for r, n in reasons.items():
            print(f"  killed x{n}: {r}")


def cmd_settle(a) -> None:
    """Fetch settled outcomes for every ticker in the data. GET only (lip.client.KalshiRO)."""
    from lip.client import KalshiRO
    state = Path(a.state)
    state.mkdir(parents=True, exist_ok=True)
    f = state / "settlements.csv"
    have = pd.read_csv(f) if f.exists() else pd.DataFrame(columns=["ticker", "result", "status"])
    done = set(have[have.result.isin(["yes", "no"])].ticker)
    tickers = sorted(set(load(a.data).ticker) - done)
    c, rows = KalshiRO(), []
    for t in tickers:
        try:
            m = c.get(f"/markets/{t}").get("market", {})
        except Exception as e:  # network or 404: skip, retry next time
            print(f"  {t}: {e}")
            continue
        rows.append({"ticker": t, "result": m.get("result") or "", "status": m.get("status") or ""})
    out = pd.concat([have[have.ticker.isin(done)], pd.DataFrame(rows)], ignore_index=True)
    out.to_csv(f, index=False)
    print(f"{len(out)} tickers, {out.result.isin(['yes', 'no']).sum()} settled -> {f}")


def cmd_digest(a) -> None:
    f = Path(a.state) / "digest.log"
    print(f.read_text().splitlines()[-1] if f.exists() else "no runs yet")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="python -m factory")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--data", default=str(ROOT / "data"))
    r.add_argument("--state", default=str(STATE))
    r.add_argument("--n", type=int, default=100)
    r.add_argument("--proposer", choices=["grid", "llm"], default="grid")
    r.add_argument("--mode", choices=["live", "backfill"], default="live")
    r.add_argument("--as-of")
    r.add_argument("--families", default="lip_quote,longshot")
    r.add_argument("--seed", type=int, default=0)
    r.add_argument("--bankroll", type=float, default=1000.0, help="paper bankroll, $")
    r.add_argument("--daily-loss-limit", type=float, default=50.0, help="paper daily stop, $")
    r.add_argument("-v", "--verbose", action="store_true")
    r.set_defaults(fn=cmd_run)
    s = sub.add_parser("settle")
    s.add_argument("--data", default=str(ROOT / "data"))
    s.add_argument("--state", default=str(STATE))
    s.set_defaults(fn=cmd_settle)
    d = sub.add_parser("digest")
    d.add_argument("--state", default=str(STATE))
    d.set_defaults(fn=cmd_digest)
    a = ap.parse_args(argv)
    a.fn(a)
