"""Frozen hypothesis specs. A spec is the full rule plus its kill criteria,
written down before any data it will be judged on exists."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field

from .families import FAMILIES


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=list)


@dataclass(frozen=True)
class Kill:
    screen_min_units: int = 5           # independent event-days needed in-sample to screen at all
    holdout_min_units: int = 380        # independent event-days needed on holdout before a verdict
    holdout_max_days: int = 60          # no verdict by then -> dead (insufficient sample)
    max_top_event_share: float = 0.5    # no single event may supply more than this share of net
    fdr_q: float = 0.10                 # Benjamini-Hochberg level across every hypothesis ever tested
    decay_window: int = 50              # paper: rolling units for the decay monitor


@dataclass(frozen=True)
class Spec:
    family: str
    params: dict
    registered_at: str                  # ISO UTC. Holdout = data recorded at or after this instant.
    mode: str = "live"                  # "live" | "backfill" (backfill can never promote)
    proposer: str = "grid"
    rationale: str = ""
    kill: Kill = field(default_factory=Kill)

    def __post_init__(self):
        if self.family not in FAMILIES:
            raise ValueError(f"unknown family {self.family!r}")
        if self.mode not in ("live", "backfill"):
            raise ValueError("mode must be live or backfill")
        FAMILIES[self.family].validate(self.params)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["params"] = json.loads(canonical(self.params))
        return d

    @property
    def hash(self) -> str:
        return hashlib.sha256(canonical(self.to_dict()).encode()).hexdigest()[:16]

    @property
    def param_key(self) -> str:
        """Identity of the rule itself (family + params), ignoring when/how it was proposed."""
        return hashlib.sha256(canonical([self.family, self.params]).encode()).hexdigest()[:16]

    @classmethod
    def from_dict(cls, d: dict) -> "Spec":
        d = dict(d)
        d["kill"] = Kill(**d.get("kill", {}))
        return cls(**d)
