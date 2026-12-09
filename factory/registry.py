"""Append-only hypothesis log (JSON Lines). Nothing is ever rewritten or deleted.

Each line is either
  {"type": "register", "id": <spec hash>, "spec": {...}}
  {"type": "verdict",  "id": ..., "stage": ..., "status": ..., "reason": ..., "metrics": {...}, "at": ...}

Loading recomputes every spec's hash; a spec edited after registration no
longer matches its id and the whole load fails. That is the point."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .spec import Spec

# Status lifecycle. Terminal states never change again.
REGISTERED, SCREEN_ALIVE, HOLDOUT_PENDING = "registered", "screen_alive", "holdout_pending"
PROMOTED, PASSED_BACKFILL = "promoted_to_paper", "passed_backfill_only"
KILLED = "killed"
TERMINAL = {KILLED, PASSED_BACKFILL}


class TamperError(RuntimeError):
    pass


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Registry:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.specs: dict[str, Spec] = {}
        self.verdicts: dict[str, list[dict]] = {}
        if self.path.exists():
            for n, line in enumerate(self.path.read_text().splitlines(), 1):
                if not line.strip():
                    continue
                rec = json.loads(line)
                if rec["type"] == "register":
                    spec = Spec.from_dict(rec["spec"])
                    if spec.hash != rec["id"]:
                        raise TamperError(f"{self.path}:{n}: spec {rec['id']} was edited after registration")
                    self.specs[rec["id"]] = spec
                elif rec["type"] == "verdict":
                    if rec["id"] not in self.specs:
                        raise TamperError(f"{self.path}:{n}: verdict for unregistered id {rec['id']}")
                    self.verdicts.setdefault(rec["id"], []).append(rec)

    def _append(self, rec: dict) -> None:
        with self.path.open("a") as f:
            f.write(json.dumps(rec, sort_keys=True, default=str) + "\n")

    def keys(self) -> set[tuple[str, str]]:
        return {(s.param_key, s.mode) for s in self.specs.values()}

    def register(self, spec: Spec) -> str | None:
        """Register a frozen spec. Returns its id, or None if this exact rule is already in the log."""
        if (spec.param_key, spec.mode) in self.keys():
            return None
        h = spec.hash
        self.specs[h] = spec
        self._append({"type": "register", "id": h, "spec": spec.to_dict()})
        return h

    def verdict(self, hid: str, stage: str, status: str, reason: str = "", metrics: dict | None = None,
                at: str | None = None) -> None:
        if self.status(hid) in TERMINAL:
            raise RuntimeError(f"{hid} is already {self.status(hid)}; terminal states never change")
        rec = {"type": "verdict", "id": hid, "stage": stage, "status": status, "reason": reason,
               "metrics": metrics or {}, "at": at or utcnow()}
        self.verdicts.setdefault(hid, []).append(rec)
        self._append(rec)

    def status(self, hid: str) -> str:
        v = self.verdicts.get(hid)
        return v[-1]["status"] if v else REGISTERED

    def last(self, hid: str) -> dict:
        v = self.verdicts.get(hid)
        return v[-1] if v else {}

    def by_status(self, *statuses: str) -> list[str]:
        return [h for h in self.specs if self.status(h) in statuses]
