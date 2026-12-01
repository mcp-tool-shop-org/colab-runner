# colab-runner reference

The full behaviour of every command, for callers who need the detail. Start with the [README](../README.md).

### Option B: Attach to an already-open session (`run` / `stop`)

For callers that open a session separately, `run` takes it over and ends by stopping it:

```bash
colab new -s my-window            # caller's own step: open the session (plus the card's flags)
python -m colab_runner run --session my-window --out-dir runs/w1 --script /content/train.sh --wall-s 3600 --max-rate 13.5 --cap 15 --cleanup-bound-s 600
echo "exit $?"                    # 0 done and stopped; see the exit codes below
```

The figures are placeholders. Set `--max-rate` to the card's expected units per hour and `--cap` to the window's
budget in compute units (see Pricing).

`python -m colab_runner --help` lists every command; `launch --help`, `status --help`, and `run --help` list every flag.

## Using it from your project

**The session belongs to the caller.** The caller opens the Colab session and passes its name. Once `run` has written
`session_open.json` in the out dir, every exit tries to stop the session, and the marker is removed only after a confirmed stop.
- **A marker that stays** means the session may still be open: a stop that failed, or a `run` killed outright (`SIGKILL`, a lost
  local machine) before its cleanup ran. The caller then runs `python -m colab_runner stop --out-dir D`.
- **Before the marker exists** (a refusal or a usage error, both exit 1), the caller runs `colab stop -s S` itself.

**Required flags of `run`:** `--session S --out-dir D (--script P | --hold-s N) --wall-s N --max-rate R --cap C
--cleanup-bound-s N`.
- `--out-dir` must not exist yet, or be empty (`OUT_DIR_NOT_EMPTY` otherwise). A filesystem root is refused
  (`OUT_DIR_INVALID`): the quarantine is a sibling of the out dir, named from its resolved path. So is an out dir that
  cannot be created or listed.
- `--cleanup-bound-s` must be equal to or greater than the runner's own cleanup bound (`CLEANUP_BOUND_TOO_SMALL` otherwise). At the default
  call timeouts that bound is 466 s, or 986 s with `--resident` (`Runner.own_cleanup_bound_s`).
- Pass `--pre-open-rate` and `--pre-open-assignments` together, read just before the session opened, or neither. Without them
  the whole account rate is attributed to this window, so a neighbour session can trip the rate limit.
- Pass a distinct `--job` (default `job`) for each step sharing a `--content` directory. How a reused `--job` is refused:
  - Every run has its own run id, `CR_RUN_ID`, a fresh one each time. The name is reserved: `--env CR_RUN_ID=…` (or
    `CR_RUN_ID` in `Runner.run(env=...)`) is refused (`RUN_ID_RESERVED`), since one id reused across steps would turn
    this refusal off between them.
  - The VM writes the run id to `<job>.run_id` before the job starts. The job's status file and every poll record carry it.
  - The job's files are `<job>.pid`, `.status.json`, `.run.out`, `.poll.json` and `.run_id`. If any of them is there under
    another run id (or under none), the step ends `start_failed` with `JOB_ALREADY_EXISTS`. That holds whether the other job's process is
    alive or dead, and with or without a status file.
  - A refused step touches none of the other run's files, never kills its job, and still stops its own session. In
    `--resident` mode the refusal goes to `<job>.refused.json`, never to `<job>.poll.json`.
  - The runner takes only records that carry its own run id. A record another run left under the same `--job` (step 1's
    final `<job>.poll.json`, say) never ends a step. In `--resident` mode, if only another run's records appear within
    `--setup-stall-s`, the step ends `start_failed` with `JOB_ALREADY_EXISTS`. Without `--resident`, such a record counts as
    a failed poll.
  - A trip before any record was seen (the wall, say, while another run's job holds the `--job`) still kills nothing:
    the kill cell answers `CR_NOT_OURS`, and then the other run's `<job>.run.out` is not collected either.
  - A retried start of the same run (one whose reply was lost) is not refused.
- In `--resident` mode, a non-finite or non-positive `CR_RESIDENT_MAX_S` passed via `--env` is refused up front
  (`RESIDENT_MAX_INVALID`, exit 1).

**Exit codes** (the org convention), for `launch`, `run`, and `stop --out-dir D`:

| Exit | Meaning | `launch` / `run` | `stop` |
| --- | --- | --- | --- |
| 0 | ok | `done` (and all declared outputs collected), and the stop confirmed | a confirmed stop, or nothing to stop |
| 1 | user error | a refusal (`REFUSED: …`) or a usage error, before the session marker was written | a marker that names no session (`SESSION_MARKER_INVALID`), or a usage error |
| 2 | runtime error | any end other than `done` — including `partial` (missing or refused declared outputs), `failed`, trips, or `RUN_ERROR` | a stop that was not confirmed, or `STOP_ERROR` |
| 3 | partial success | `done` (with all declared outputs collected), but `colab stop` was not confirmed: `session_open.json` remains in `--out-dir` | (not used) |

On exit 3 the job's outputs are in the out dir, and the session must still be stopped with `python -m colab_runner stop --out-dir D` (which removes `session_open.json` once stop confirms).

A refusal after the marker is not an exit 1. A reused `--job`, for one, ends exit 2: the runner owned the session by
then, so it stopped it, and the last line is `RUN_END reason=start_failed … code=JOB_ALREADY_EXISTS` with a hint naming
`--job` on stderr. No `REFUSED:` line is written.

**Refusals and errors** have a code, a message and a hint, and every line is scrubbed:
- A refusal writes `REFUSED: CODE: message` as the first line on stderr, then `hint: …` (what to change).
- An error during a run writes `RUN_ERROR: CODE: message`, then `hint: …`. The code is the error's own
  (`BINARY_DOWNLOAD_TOKEN`, `QUARANTINE_ESCAPE`), or `UNEXPECTED_ERROR` with the exception's type in the message. `stop` writes `STOP_ERROR: …`
  the same way.
- A run that ends on a named refusal after the marker (`JOB_ALREADY_EXISTS`, `BINARY_DOWNLOAD_TOKEN`,
  `QUARANTINE_ESCAPE`) records it in
  `runner_result.json` as `refusal: {code, message, hint, retryable}`. `retryable` is false for every refusal of the
  caller's input: the same call fails the same way again.
- Every code and its hint is in `colab_runner/errors.py` (`CODES`).

**Log levels** (`run` and `stop`): `--quiet` writes only the end lines (`RUN_END`, `STOP_END` or `STOP_NOTHING`, and a
refusal or an error with its hint). The default adds the runner's log on stderr. `--verbose` adds one line per poll. `--debug` adds an error's
traceback. A token is scrubbed at every level, the traceback included.

**How a run ends:** `done`, `failed` (non-zero exit), `oom`, `wall`, `cap`, `setup_stall`, `progress_stall`, `dead`,
`unreachable`, `start_failed`, `interrupted` or `error`.
- Every end but `error` writes `RUN_END reason=… rc=… stopped=…` as the last line on stdout, with ` code=CODE` added when
  the run ended on a named refusal. A hint follows on stderr for such a refusal, and for a stop that was not confirmed.
- An `error` end writes `RUN_ERROR: …` on stderr and no `RUN_END` line; when `session_open.json` is still in the out dir,
  the hint for a stop that was not confirmed follows. A refusal or a usage error (exit 1) writes to stderr only.
- `runner_result.json` in the out dir records every end after the marker was written, `error` included. A binary download
  refused during cleanup turns the end into `error` and keeps the end it replaced in `prior_reason` (and in the detail).

**What `run` writes in the out dir** (`--job` defaults to `job`, `--content` to `/content`):
- `session_open.json` while the session may be open;
- `runner_result.json`, the run's end. Its `quarantined` lists each binary download quarantined during the run, and a
  quarantine from a later `Runner.download` through the same `Runner` rewrites the file with it;
- `<job>.run.out`, the job's log (appears only once the job has written log lines, or once `--resident` has collected it);
- when `--resident` is set, `<job>.poll.json` (the job's latest poll record, as the runner downloaded it) and `<job>.refused.json`, this run's
  own refusal record, when its refused resident cell wrote one (a `JOB_ALREADY_EXISTS` that only timed out on another
  run's records has none);
- `stop_confirmed.json` after a confirmed stop, or `stop_pending.json` after a failed one.

**The `colab` command** is `colab` unless `COLAB_RUNNER_CLI` names another command line. It is split with `shlex.split`,
which uses POSIX quoting: on Windows, write the path with forward slashes or quote it (`"C:\tools\colab.exe"`), since an
unquoted backslash is dropped. One that cannot be split (an unclosed quote) is refused (`CLI_INVALID`, exit 1).

**What the job must write, so the stall guards can see it.** Paths are on the VM; the out dir is `CR_OUT_DIR`, by default
`<content>/<job>_out`.
- `phase.txt`: absent, empty or `setup` while installing, anything else once running. Once the job leaves setup,
  colab-runner keeps the last known phase on an empty or missing read of `phase.txt` and never returns to setup; if
  `phase.txt` reads `setup` again after a run phase, colab-runner resets the setup stall clock. Jobs started with
  `--hold-s` skip the setup phase.
- `setup.log`: during setup, a run whose `setup.log` stops growing for `--setup-stall-s` (default 600) ends `setup_stall`.
- **Progress:** after setup, a run ends `progress_stall` when nothing it can see moves for `--progress-stall-s` (default 900).
  What it sees is the sum of the first integer in each file matching `CR_PROGRESS_GLOB` (default `<out>/progress/*`), the count
  of files matching `CR_UNITS_GLOB`, and the hold heartbeats.
- A run with no good poll for `--unreachable-polls` polls in a row (default 10), or for `--unreachable-s` (default 1800), ends
  `unreachable`.

**Write `phase.txt` atomically.** The kit writes `phase.txt`; colab-runner reads it. Rewriting `phase.txt` in place
(for example `echo run > phase.txt`) truncates the file first, so colab-runner can read an empty file. Write the new phase
to a temporary file in the same directory, then rename the temporary file to `phase.txt`:

```bash
printf 'run\n' > "$CR_OUT_DIR/phase.tmp" && mv "$CR_OUT_DIR/phase.tmp" "$CR_OUT_DIR/phase.txt"
```

```python
import os
from pathlib import Path

out = Path(os.environ["CR_OUT_DIR"])
tmp = out / "phase.tmp"
tmp.write_text("run\n", encoding="utf-8")
os.replace(tmp, out / "phase.txt")
```

**Worked examples:**
- `examples/quiet_setup_per_unit/` wraps a long, silent setup command (a venv sync, a model download) with a background
  heartbeat ticker that keeps `setup.log` growing, stopped cleanly by a `trap ... EXIT` the moment the quiet command
  returns; and shows per-unit progress for a payload whose native output is one growing JSONL file (so its first
  integer never moves): one small marker file per finished unit under `$CR_OUT_DIR/progress/unit_NNNN`, each holding
  `1`, so `CR_PROGRESS_GLOB`'s sum of first integers moves on every unit instead of stalling on the JSONL file's
  constant leading field.
- `examples/tpu_v6e_batched_eval/` targets Colab `V6E1` (`shape = "standard"`, `max_rate = 4.5`) with persistent XLA /
  vLLM compilation cache env vars (`JAX_COMPILATION_CACHE_DIR`, `VLLM_CACHE_ROOT`), power-of-2 prompt-length bucketing,
  and a non-fatal `tpu-info` duty-cycle probe (runnable offline via `--local-cpu`).
- `examples/l4_perturbation_hardening/` targets Colab `L4` (`shape = "standard"`, `max_rate = 2.5`) with paired
  GSM-NoOp and parametric perturbations scored via continuous log-prob margins (runnable offline via `--local-cpu`).
- `examples/repo_repro_audit/` targets Colab `L4` (`shape = "standard"`, `max_rate = 2.5`) or `A100` (`40 GB`) for
  test-verified open-weight bug-reproducer auditing: deterministically slices hotspot modules (honoring
  `atlas/structure.json` untested files), runs a baseline test gate, generates candidate failing tests with an
  Apache-2.0 coder model, and discards passing, mocking, unused-target, or broken-harness candidates inside an
  isolated credential-scrubbed scratch tree so only verified failing repros return home (runnable offline via `--local-cpu`).
- `examples/multi_pool_queue.toml` demonstrates a multi-pool queue combining `V6E1`, `L4`, and a non-comparative `G4`
  job with opt-in `A100` fallback, `min_balance`, and per-card capacity backoff.

**Secrets & binary-safe download scrub.** Pass a secret as `--env NAME`, with NAME set in the caller's environment. `--env NAME=VALUE`
puts the value in the runner's own command line. Values reach the VM inside the uploaded notebook cell file, never as arguments to the `colab` CLI.
Every CLI output line and error line is scrubbed with the vendored library's `scrub_colab_tokens` and stripped of local home directory paths (`~`). Downloaded files and
directories (including partial transfers) are classified by content only (a NUL byte or failed strict UTF-8 decode is binary):
- Text files are scrubbed in place with `scrub_colab_tokens`.
- Clean binary files are left byte-identical. Unreadable files are removed.
- **The binary rule.** A binary file is scanned with byte twins of the library's token patterns.
  - On UTF-8 the twins match exactly what the text patterns match on the decoded text. Every character Python's `\s` matches
    counts as a space, `\x1c`-`\x1f`, NBSP, NEL and EM SPACE included.
  - The one difference is next to a non-ASCII letter, where the `hf_` twin matches and the text pattern does not. So the
    binary rule can catch more than the text rule, never less.
  - One rule is stricter than text: in a binary, `Bearer` counts only when the value after it is token-shaped. That means
    at least 20 characters of `[A-Za-z0-9._-]`, using at least two of lower case, upper case and digits.
  - So a render whose prompt says `Flame Bearer of the North` comes through byte-identical. A real bearer token (an OAuth
    access token, a JWT, a Hugging Face token) is caught.
  - Text files keep the library's patterns unchanged: the same prose in a text file still becomes `Bearer [REDACTED] the
    North`.
- **A hit is never rewritten.**
  - The file is moved unchanged to quarantine, logged and named in `runner_result.json` (`quarantined`) by path and pattern
    name only.
  - The download is refused with `BinaryDownloadRefused` (`BINARY_DOWNLOAD_TOKEN`). That ends `Runner.run` as `error` (CLI
    exit 2), and the session is still stopped.
- **A directory download** is scrubbed of tokens file by file, and one failure never stops the rest: a hit whose move to quarantine
  fails is removed, and a subdirectory that cannot be listed is noted. At the end, `QuarantineEscape` raises first if triggered;
  otherwise any binary token hit still raises `BinaryDownloadRefused` (`BINARY_DOWNLOAD_TOKEN`, with `failures` and `removed`
  attached) so a quarantine move failure cannot downgrade a token hit into `partial`, and any other `OSError` raises first.
  Only regular files are read. A symlink, to a file or to a directory, is unlinked, never
  followed, and any other entry that is not a regular file or a directory (a FIFO, a socket, a device) is unlinked, never
  read.
- **Where the quarantine is.**
  - Through `Runner` (and so `run`), it is the sibling directory `<out-dir>.quarantine/`. It is outside `--out-dir`, so
    neither `salvage` nor out-dir bundling picks it up.
  - A bare `Colab.download` or `scrub_local` with no `quarantine_dir` moves the file to a new folder
    `colab-runner-quarantine-*` under the system temp dir (`tempfile.gettempdir()`). It never lands next to the file, so
    never inside the folder the file was downloaded into. Its path is in `BinaryDownloadRefused.quarantined`. Pass
    `Colab(quarantine_dir=...)` to choose the place.
  - Every quarantine path is resolved and checked to stay inside its quarantine folder before the move. A file that
    would land outside it is removed instead, and the download fails with `QuarantineEscape` (`QUARANTINE_ESCAPE`).
  - colab-runner never deletes a quarantine. **The caller must delete it and must never ship it.**

**Salvage** is a Python-API hook only: `Runner.run(..., salvage=callable)` runs it on every end but `done`, before the stop. The
CLI has no salvage.

**Pricing & three stop reasons.** A running paid window stops for only three reasons: (a) **cap** (`own_rate x elapsed >= ceiling`),
(b) **wall** (`--wall-s`), or (c) **dead job** (`dead` after `dead_confirm` polls, `setup_stall`, `progress_stall`, or
`unreachable`). Mid-run `colab usage` parse failures, missing `Active assignments` counts, rates below catalog floor, and
mid-run rate drift are logged rather than killing the window; `--max-rate` is enforced against the session's rate only at
open (`RATE_ABOVE_MAX`), and optional `--min-balance` / `min_balance` is checked strictly pre-open before `colab new`
(`BALANCE_BELOW_FLOOR`, `0.0` spend; unparseable `colab usage` logs a warning and continues). The account balance is
recorded and never prices the window.

**VM hardware gate & host telemetry (`vm_card.json`).** Every window captures real host `vcpus` and `ram_gib` into
`vm_card.json` (on GPU, TPU, and CPU):
- **GPU (`T4`, `L4`, `G4`, `A100`, `A100_80GB`):** verifies GPU model tokens, VRAM floor, and compute capability via
  `nvidia-smi`; failures exit `42` (`CARD_CHECK_FAIL_RC`) and record `status = "card_mismatch"` (`CARD_MISMATCH`).
- **TPU (`V5E1`, `V6E1`):** verifies a live TPU device is attached (via `/dev/accel*`, numeric `/dev/vfio/[0-9]*`,
  `TPU_NAME`/`COLAB_TPU_ADDR`/`TPU_ACCELERATOR_TYPE`/`PJRT_DEVICE=TPU`, `tpu-info`, or a JAX fallback probe) and checks
  for chip-generation mismatches instead of silently passing with `min_vram_mib = 0`; missing or mismatched TPU hardware
  exits `42` and records `status = "card_mismatch"` (`CARD_MISMATCH`).
- **CPU (`CPU` and `--local-cpu`):** records host `vcpus` and `ram_gib` into `<out-dir>/vm_card.json`.

## Platform requirement (`PLATFORM_UNSUPPORTED`)

`launch` and `queue run` refuse native Windows (`sys.platform == "win32"`) before opening directories or writing state
files with exit code 1 (`REFUSED: PLATFORM_UNSUPPORTED: colab-runner runs on Linux or WSL`). Run `colab-runner` on Linux
or inside WSL.

## Continuous work (`purpose`, `line`, `queue`)

A `line` is a short label that groups related runs (for example `feature-eval` or `canary`) inside `outcome.json` and `QUEUE_END`.

- **Purpose, line, and strict specs:** optional `purpose` (falls back to `description`, and is required non-empty for
  every queued job) and `line` (falls back to `study`). The runner distinguishes only sealed (`[inputs.sealed]` plus
  `--allow-sealed`) versus unsealed inputs; per-window `--cap` and `--wall-s` are the only limits. Unknown spec keys
  or tables (in window or queue manifests) are refused upfront with `SPEC_INVALID`.
- **Unattended queues (`queue validate` / `queue run`):** declare `[[jobs]]` in a TOML/JSON queue manifest with per-job
  `spec`, `purpose`, `line`, `cap`, `max_rate`, and `wall_s`. `queue validate` verifies every spec. `queue run` shares
  `launch`'s per-user state directory and `open.lock` by default (override with `state_dir` / `--state-dir` and
  `out_root` / `--out-root`), respects account/card pool ceilings through `launch_window` (`POOL_CEILING_REACHED`
  classifies as `refused-capacity`), enforces single card per study (`CARD_MIX_REFUSED`), isolates per-job failures
  (stopping & recording before advancing to the next job, halting only if a session stop cannot be confirmed or the
  pre-open balance floor trips), and writes `queue_state.json` plus `QUEUE_END`.
- **Multi-pool resilience & resume (`[queue]` / CLI flags):**
  - `capacity_retries` (`--capacity-retries`) and `capacity_backoff_s` (`--capacity-backoff-s`): retry pre-open
    `refused-capacity` (`503`/`412`/`POOL_CEILING_REACHED`, `0.0` spend) with per-pool exponential cooldown so a `G4`
    503 never blocks `L4`, `A100`, `V5E1`, or `V6E1` jobs in the same queue. Prior refusal receipts are preserved under
    `<out-dir>.attempts/attempt-NN` so retries never collide with `OUT_DIR_NOT_EMPTY`.
  - `--resume`: skip jobs whose `<out-dir>/outcome.json` already has `status == "done"` and
    `session_stopped_confirmed == true` (halting with `STOP_NOT_CONFIRMED` if any job still has `session_open.json` or
    `stop_pending.json`), archiving prior confirmed-stopped non-done attempts before retrying them.
  - `min_balance` (`--min-balance`): strictly pre-open account balance floor checked before `colab new` (never mid-run).
    When `colab usage` is parseable and `< min_balance`, refuses with `BALANCE_BELOW_FLOOR` (`0.0` spend) and halts
    launching new jobs; when `colab usage` is unparseable, logs a warning and continues.
  - **Opt-in non-comparative fallback (`comparative = false` + `[[jobs.fallback]]`):** declare `card`, `shape`,
    `max_rate`, and optional `after_refusals` (default `1`), `cap`, and `wall_s` to route non-comparative volume jobs
    after pre-open capacity refusals on the primary card. Both primary and fallback targets are checked upfront during
    `queue validate` against `SpendGuard` (`CAP_TOO_SMALL_FOR_CLEANUP`) so higher-rate fallbacks (e.g. `L4` → `A100`)
    declare a cap that clears `cleanup_bound_s` before launch. Any fallback on a job where `comparative` is omitted or
    `true` is refused upfront with `FALLBACK_COMPARATIVE_REFUSED`, multi-job shared studies with GPU fallback are
    refused with `CARD_MIX_REFUSED`, and sealed specs refuse unauthorized fallback cards with
    `SEALED_DESTINATION_REFUSED`. Effective card, cap, wall, and fallback reason are recorded in both `queue_state.json`
    and `outcome.json`.

## Chunked output download (`outputs.download_parts`)

Declared `outputs.collect` and `outputs.salvage` paths support streaming directory tars and multi-part downloads
bounded by `cleanup_bound_s`:

- **Direct file download first + streaming directory `.tar.partNNNN` slices:** direct single-file downloads always run
  first (any failed partial transfer is unlinked before fallback). Missing or directory outputs fall back to a VM tar
  cell whose timeout scales with `outputs.download_parts`, streaming directory files into `.tar.part0000`... slices of
  at most `256 MiB` (`268435456` bytes). Archives with more parts than
  `outputs.download_parts` are refused upfront with `OUTPUT_PARTS_EXCEEDED`; otherwise parts stage beside
  `collected/` or `salvage/`, verify per-part SHA-256 digests, reassemble, and pass through `filter="data"` extraction
  and binary-safe local token scrubbing (`OUTPUT_TAR_CORRUPT` discards the parts on a mismatch or corrupt header;
  `OUTPUT_DOWNLOAD_FAILED` records a failed transfer or local I/O error; only extracted binary token hits are
  quarantined to `<out-dir>.quarantine`).
- **Cleanup reserve scaling:** set `outputs.download_parts` (positive integer, default `1`) so both the tar cell
  timeout and part download slots in `cleanup_outputs_bound_s` scale cleanly inside `--cap`.

## Publishing your outputs

Nothing publishes unless a person or a job runs `hf upload`. After a window finishes and its session is stopped, create a private repo and upload `<out-dir>/collected` with the Hugging Face CLI:

```bash
hf repos create <id> --private
hf upload <id> <out-dir>/collected
```


