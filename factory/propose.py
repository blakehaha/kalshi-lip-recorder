"""Proposers fill in parameters for a family template. They never write code.

GridProposer  deterministic, seeded sample of untested grid points.
LLMProposer   asks Claude for parameter sets, constrained by a JSON schema
              built from the family grid, given ONLY in-sample screen results.
              It needs the `anthropic` package and two env vars:
              ANTHROPIC_API_KEY (or another SDK credential) and FACTORY_MODEL
              (the Claude model ID to use). Anything it returns that doesn't
              validate is dropped and the grid fills the gap.
"""
from __future__ import annotations

import itertools
import json
import os
import random

from .families import FAMILIES
from .spec import Spec


def _grid_points(family: str):
    g = FAMILIES[family].grid
    for vals in itertools.product(*g.values()):
        yield dict(zip(g, vals))


class GridProposer:
    name = "grid"

    def __init__(self, seed: int = 0):
        self.seed = seed

    def propose(self, n: int, families: list[str], taken: set[str], registered_at: str, mode: str,
                context: list[dict] | None = None) -> list[Spec]:
        rng = random.Random(f"{self.seed}|{registered_at}")
        out: list[Spec] = []
        quotas = [n // len(families) + (1 if i < n % len(families) else 0) for i in range(len(families))]
        for fam, k in zip(families, quotas):
            pts = list(_grid_points(fam))
            rng.shuffle(pts)
            got = 0
            for p in pts:
                if got >= k:
                    break
                s = Spec(fam, p, registered_at, mode, proposer=self.name)
                if s.param_key not in taken:
                    taken.add(s.param_key)
                    out.append(s)
                    got += 1
        return out


def _json_schema(family: str) -> dict:
    props = {k: {"enum": list(v)} for k, v in FAMILIES[family].grid.items()}
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


class LLMProposer:
    name = "llm"

    def __init__(self, fallback: GridProposer | None = None, max_tokens: int = 16000):
        self.model = os.environ.get("FACTORY_MODEL")
        if not self.model:
            raise SystemExit("set FACTORY_MODEL to the Claude model ID the proposer should use")
        import anthropic  # optional dependency: pip install anthropic
        self.anthropic = anthropic
        self.client = anthropic.Anthropic()
        self.fallback = fallback or GridProposer()
        self.max_tokens = max_tokens

    def _ask(self, family: str, n: int, context: list[dict]) -> list[dict]:
        fam = FAMILIES[family]
        schema = {"type": "object", "additionalProperties": False, "required": ["hypotheses"],
                  "properties": {"hypotheses": {"type": "array", "items": {
                      "type": "object", "additionalProperties": False, "required": ["params", "rationale"],
                      "properties": {"params": _json_schema(family), "rationale": {"type": "string"}}}}}}
        prompt = (
            f"You propose trading hypotheses for a paper-only research loop. Family `{family}`:\n"
            f"{fam.__doc__}\n\nEach hypothesis is one parameter set from this grid: {json.dumps(fam.grid)}\n\n"
            "In-sample screen results so far (dead and alive; you never see holdout data):\n"
            f"{json.dumps(context[-60:], default=str)}\n\n"
            f"Propose {n} NEW parameter sets that test distinct structural explanations, not small "
            "perturbations of a lucky survivor. Give a one-sentence rationale each. Most will die; that is fine.")
        try:
            r = self.client.messages.create(
                model=self.model, max_tokens=self.max_tokens,
                messages=[{"role": "user", "content": prompt}],
                output_config={"format": {"type": "json_schema", "schema": schema}},
            )
        except self.anthropic.APIStatusError as e:
            print(f"llm proposer: API error {e.status_code}; using grid")
            return []
        except self.anthropic.APIConnectionError:
            print("llm proposer: connection error; using grid")
            return []
        if r.stop_reason == "refusal":
            print("llm proposer: declined; using grid")
            return []
        text = next((b.text for b in r.content if b.type == "text"), "")
        try:
            return json.loads(text).get("hypotheses", [])
        except json.JSONDecodeError:
            return []

    def propose(self, n: int, families: list[str], taken: set[str], registered_at: str, mode: str,
                context: list[dict] | None = None) -> list[Spec]:
        out: list[Spec] = []
        for fam in families:
            for h in self._ask(fam, max(1, n // len(families)), context or []):
                try:
                    s = Spec(fam, h["params"], registered_at, mode, proposer=self.name,
                             rationale=str(h.get("rationale", ""))[:300])
                except (ValueError, KeyError, TypeError):
                    continue
                if s.param_key not in taken and len(out) < n:
                    taken.add(s.param_key)
                    out.append(s)
        if len(out) < n:
            out += self.fallback.propose(n - len(out), families, taken, registered_at, mode)
        return out
