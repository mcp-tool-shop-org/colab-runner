# Worked example: quiet setup + per-unit progress

Two job-contract patterns (see [`docs/reference.md`](../../docs/reference.md), "What the job must write") that
every real job eventually needs:

1. **A long, quiet setup step.** A venv sync or a multi-GB model download can print nothing to stdout for far
   longer than `--setup-stall-s` (default 600 s); colab-runner only ends `setup_stall` when `setup.log` stops
   *growing* while `phase.txt` reads `setup`. `quiet_setup.sh` wraps the quiet command with a background
   heartbeat ticker that appends a timestamped line to `$CR_OUT_DIR/setup.log` every
   `QUIET_SETUP_HEARTBEAT_S` seconds, and a `trap ... EXIT` that kills and reaps the ticker the moment the
   quiet command returns, so it never leaks past setup and never outlives this script.
2. **Per-unit progress for one growing JSONL file.** `run_units.py` emits one JSON line per unit into
   `results.jsonl`. Every line starts with the same constant field (`"schema_version": 1`), so pointing
   `CR_PROGRESS_GLOB` at `results.jsonl` itself would never show progress: colab-runner's progress counter
   (`cr_first_int` in `colab_runner/vm/lib.py`) reads the whole file and returns the *first* integer it finds,
   which is that constant `1`, forever. Instead, `run_units.py` writes one small marker file per finished
   unit, `$CR_OUT_DIR/progress/unit_NNNN`, each holding `1`. `CR_PROGRESS_GLOB` (set here to
   `progress/unit_*`; the default `<out>/progress/*` would also match) sums the first integer of every
   matching file, so that sum is the number of finished units -- a counter that moves on every unit.

Synthetic inputs only (`quiet_setup.sh`, `run_units.py`); the quiet step is a short `sleep` standing in for a
real quiet command, and the "units" are a short `sleep` standing in for real per-unit work. Both are
controlled by the environment variables below so the example runs in seconds, unchanged in shape from a
run that takes hours.

| Variable | Default | Meaning |
| --- | --- | --- |
| `QUIET_SETUP_SECONDS` | `1` | How long the quiet setup command runs before returning. |
| `QUIET_SETUP_HEARTBEAT_S` | `0.2` | Seconds between heartbeat lines appended to `setup.log` during setup. |
| `UNIT_COUNT` | `5` | How many units `run_units.py` processes. |
| `UNIT_DELAY_S` | `0.05` | Seconds of synthetic work per unit. |

## Plan only (zero `colab` calls)

```bash
python -m colab_runner launch --spec examples/quiet_setup_per_unit/colab-window.toml --out-dir runs/qs-dry --dry
```

## Offline CPU dry run (zero `colab` calls)

Runs the full staging, VM cell loop (`start.py`, `poll.py`, `lib.py`), the quiet-setup ticker, the per-unit
progress loop, output copy-back, and `outcome.json` booking record locally:

```bash
python -m colab_runner launch --spec examples/quiet_setup_per_unit/colab-window.toml --out-dir runs/qs-cpu --local-cpu
python -m colab_runner status --out-dir runs/qs-cpu
```

`runs/qs-cpu/salvage/setup.log` (or the VM-local copy under `_local_vm_content`) shows the heartbeat lines
appended while the quiet command ran, and `runs/qs-cpu/collected/results.jsonl` holds one JSON line per unit.
