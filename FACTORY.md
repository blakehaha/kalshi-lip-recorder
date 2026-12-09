# Hypothesis factory

*`factory/` · paper only · 2026-12-09*

The factory tests about 100 trading hypotheses a week and kills almost all of them. Each one is written down and hashed **before** the data that judges it exists. It has to survive an in-sample screen, then a holdout it has never seen, behind a false-discovery gate that counts every hypothesis ever tried. Only then does it get paper money.

**It cannot trade.** It has no order code, and the only network client in the repo (`lip/client.py`) can only send GET. `tests/test_factory.py::test_no_order_path_anywhere_in_factory` fails if anyone adds one.

## The loop

| Step | What happens | Kill rule |
|---|---|---|
| 1. Propose | A proposer picks parameter sets from a family's fixed grid. `grid` is seeded random sampling; `llm` asks Claude, under a JSON schema built from the grid. Neither writes code. | Anything outside the grid is rejected. |
| 2. Freeze | The spec (family, params, kill criteria, registration time) is hashed and appended to `registry.jsonl`. The log is append-only; an edited spec fails to load (`TamperError`). The same rule is never registered twice. | |
| 3. Screen (seconds) | Evaluate on data recorded **before** registration. | Fewer than 5 event-days, net ≤ 0 under either fill model, or more than 50% of net from one event. |
| 4. Holdout | Evaluate on data recorded **after** registration. Needs 380 independent event-days. | p fails Benjamini–Hochberg at q = 0.10 over **every** hypothesis in the log (dead ones count as p = 1), net ≤ 0 under either fill model, one event > 50%, or 60 days without enough sample. |
| 5. Paper | Quarter-Kelly from holdout returns, at most 15% of the paper bankroll per market and 25% per series at any moment. There is a daily loss stop. | Rolling 50-unit edge < 0. |
| 6. Digest | One line per run: tested / killed / holdout / paper / best alive. Appended to `digest.log`. | |

The screen verdict comes in seconds. A *promotion* takes as long as 380 independent event-days take to record; one market's 288 snapshots a day count once.

**Backfill vs live.** `--mode backfill --as-of <time>` replays the pipeline on old data, for testing. A human has already looked at that data (H1 was picked on it), so a backfill pass ends at `passed_backfill_only` and can never reach paper. Only `live` registrations promote.

**What the LLM sees.** In-sample screen results only: family, params, dead or alive and why. Holdout numbers never go back to a proposer (`test_proposer_context_holds_only_in_sample_screens`).

## Families

- **`lip_quote`** (43,200 grid points): quote target size at the best bid on both sides of a Liquidity Incentive Program market. P&L is the subsidy minus adverse fills, from `analysis/paper_quote.simulate`. A fill is inferred only when the best bid trades through our level. *Dump* pays the taker fee to exit at the new bid; *mark* values at the new mid. The grid adds four filters to the paper-quote rule: a quiet-book filter on the previous move, UTC hours, the yield band and the slow-series list.
- **`longshot`** (160 points): the favorite-longshot bias. Take one side with a taker order at the ask and hold to settlement, with the fee rounded up per order. It needs outcomes: `python -m factory settle` fetches them with read-only GETs into `settlements.csv`. Until then, the family is skipped.

New families go in `factory/families.py` as reviewed code with a fixed grid.

## Run

```bash
python -m factory run -v                                    # live: 100 grid hypotheses as of the newest snapshot
python -m factory run --data /var/lib/lip --n 15 -v         # on the VPS, daily (deploy/factory.timer)
python -m factory run --proposer llm                        # pip install anthropic; set FACTORY_MODEL and ANTHROPIC_API_KEY
python -m factory run --mode backfill --as-of 2026-09-24T12:00:00Z --state /tmp/bf -v
python -m factory settle                                    # outcomes for longshot (GET only)
python -m factory digest                                    # last digest line
```

State lives in `factory/state/` by default (`--state` to move it). Keep `registry.jsonl`: the dead hypotheses are the record.

## What the included data can and can't show

The repo's data covers 42 hours (2026-09-23 to 09-25). That holds at most a few hundred event-days in total, and nowhere near 380 on any holdout. So on the included data **nothing can be promoted, by design.** CI runs a backfill to prove the pipeline works end to end. The real test is live mode on the VPS recorder's data, over weeks.

**Honest floor:** if eight weeks of live runs produce zero survivors, the registry is the answer. Read it alongside the cost and fill math in [PAPER_QUOTE.md](PAPER_QUOTE.md). Don't loosen the gates to get a winner.

## Known limits

- Fills are inferred from 5-minute snapshots. A cancel looks like a fill, which is pessimistic, and fast quote-pulling isn't modeled.
- Event-day units aren't fully independent across events, for example several NFL ladders on one Sunday. BH plus the 50%-from-one-event rule soften this; they don't remove it.
- The `longshot` family uses each market's first qualifying snapshot. It is a placeholder for a real entry model.
