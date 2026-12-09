"""Hypothesis factory: propose -> freeze -> screen -> holdout -> paper -> digest.

Hard invariants (enforced in code and tests, not just docs):
  * PAPER ONLY. Nothing in this package can place, size or send a live order.
    It imports no order code, and lip.client can only send GET.
  * A proposer (grid or LLM) only fills in parameters for a fixed family
    template. It never writes executable code and never sees holdout data.
  * Every spec is hashed when registered. The registry is append-only; an edited
    spec is detected and refused. Dead hypotheses stay in the log forever.
  * Only specs registered in mode "live" can reach paper trading. Backfill runs
    evaluate on data a human has already looked at, so they can never promote.
"""
