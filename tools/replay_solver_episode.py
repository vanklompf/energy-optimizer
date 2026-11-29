"""Replay the last captured solver-timeout inputs offline, with no HA/service startup."""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from pathlib import Path

from energy_optimizer.mode_optimiser import (
    ModeIntervalInput,
    ModeOptimiserParams,
    optimise_modes_bounded,
)


def load_snapshot(path: Path) -> dict:
    with sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True) as connection:
        row = connection.execute(
            "SELECT payload FROM operational_state WHERE key = 'solver_replay'"
        ).fetchone()
    if row is None:
        raise ValueError("no solver timeout snapshot available")
    return json.loads(row[0])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path, help="offline SQLite copy (opened read-only)")
    args = parser.parse_args()
    snapshot = load_snapshot(args.database)
    params = dict(snapshot["params"])
    # Older snapshots recorded the retired stored-energy reward model.
    for key in ("ev_lower_band_ac_kwh", "ev_efficiency", "ev_full_value_pln_kwh",
                "ev_early_value_pln_kwh_hour"):
        params.pop(key, None)
    result = asyncio.run(optimise_modes_bounded(
        [ModeIntervalInput(**value) for value in snapshot["intervals"]],
        snapshot["soc_start_kwh"], ModeOptimiserParams(**params),
    ))
    print(json.dumps({"source_run_id": snapshot["run_id"], "status": result.status,
                      "solve_ms": result.solve_ms, "diagnostics": result.diagnostics}, indent=2))


if __name__ == "__main__":
    main()
