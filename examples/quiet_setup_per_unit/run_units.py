"""Worked example driver for the "run" phase: per-unit progress for one growing JSONL output file.

The payload here is a classic trap: `results.jsonl` grows one line per unit, but every line starts with the
same constant field (`"schema_version": 1`). Point `CR_PROGRESS_GLOB` at `results.jsonl` itself and
`cr_first_int` (colab_runner/vm/lib.py) reads the whole file, finds the *first* integer in it (`1`, from
`schema_version`), and never sees it change, however many lines are appended -- the run ends `progress_stall`
even though it is making unit-by-unit progress.

The fix matches colab-runner's exact progress contract (`CR_PROGRESS_GLOB`, default `<out>/progress/*`,
docs/reference.md "What the job must write"): write one small per-unit progress file per finished unit,
`$CR_OUT_DIR/progress/unit_NNNN`, each holding the single digit `1`. The runner sums the first integer of
every file matching the glob, so that sum is the count of finished units -- a number that moves on every
unit, independent of what `results.jsonl` itself contains. The marker files also make the run resumable: a
restarted job can skip any unit whose marker already exists.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _write_unit_progress(out_dir: Path, unit: int) -> None:
    """One small marker file per finished unit; its first (and only) integer is always `1`.

    `CR_PROGRESS_GLOB` (default `<out>/progress/*`) sums the first integer of every file it matches, so the
    sum across all `progress/unit_*` files is the count of finished units -- a counter the runner can see
    move, never the constant leading integer inside `results.jsonl`.
    """
    prog_dir = out_dir / "progress"
    prog_dir.mkdir(parents=True, exist_ok=True)
    target = prog_dir / f"unit_{unit:04d}"
    tmp = prog_dir / f"unit_{unit:04d}.tmp"
    tmp.write_text("1\n", encoding="utf-8")
    os.replace(tmp, target)


def run(work_dir: Path, out_dir: Path, *, unit_count: int, unit_delay_s: float) -> int:
    results_path = work_dir / "results.jsonl"
    # Append mode: results.jsonl is the one growing native-output file. Every line's leading integer
    # (schema_version) stays 1 forever -- see the module docstring for why that can never drive progress.
    with results_path.open("a", encoding="utf-8") as fh:
        for unit in range(1, unit_count + 1):
            time.sleep(unit_delay_s)  # stands in for the unit's own (short) work
            record = {
                "schema_version": 1,
                "unit": unit,
                "ok": True,
                "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "note": "synthetic per-unit payload",
            }
            fh.write(json.dumps(record) + "\n")
            fh.flush()
            _write_unit_progress(out_dir, unit)
            print(f"[unit] {unit}/{unit_count} done", flush=True)
    return unit_count


def main() -> int:
    work_dir = Path(os.environ.get("CR_WORK_DIR") or ".").resolve()
    out_dir = Path(os.environ.get("CR_OUT_DIR") or (work_dir / "out")).resolve()
    unit_count = _env_int("UNIT_COUNT", 5)
    unit_delay_s = _env_float("UNIT_DELAY_S", 0.05)
    done = run(work_dir, out_dir, unit_count=unit_count, unit_delay_s=unit_delay_s)
    print(f"[run] finished {done} units", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
