"""Horizontal multi-VM task sharding (`plan`, `run`, `merge`) for Google Colab Compute Units.

Splits embarrassingly parallel work across `1..W` concurrent Colab VMs (default `T4`, clamped to the
card's verified pool ceiling — e.g. `2 x T4` on a single Colab account) while keeping every
`colab-runner` budget cap, open lock, token scrub, `--dry`, `--local-cpu`, `--resume`, and
confirmed-stop guarantee intact.
"""

from __future__ import annotations

import json
import signal
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Optional

from colab_runner.cards import CardSpec, resolve_card, validate_card_and_shape
from colab_runner.colab_cli import Colab, cli_from_env, scrub
from colab_runner.errors import Refused
from colab_runner.launcher import launch_window
from colab_runner.manifest import WindowSpec
from colab_runner.runner import RunInterrupted, require_number, write_json_atomic

MAX_SHARDS = 1000


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def recommended_dtype_for_card(card_spec: CardSpec) -> str:
    """Return the safe default tensor dtype for `card_spec` (`fp16` on T4 sm_75, `bf16` on sm_80+/TPU, `fp32` on CPU)."""
    if card_spec.card_class == "cpu":
        return "fp32"
    if card_spec.cli_flag == "--tpu":
        return "bf16"
    major, _minor = card_spec.min_compute_cap
    return "bf16" if major >= 8 else "fp16"


def _validate_rel_output(rel_path: str) -> PurePosixPath:
    norm = rel_path.replace("\\", "/").strip()
    p = PurePosixPath(norm)
    if not norm or p.is_absolute() or ".." in p.parts or norm.startswith("-"):
        raise Refused("SHARD_OUTPUT_INVALID", "invalid relative shard output path: %r" % rel_path)
    return p


def _count_input_items(input_path: Path) -> int:
    if not input_path.is_file():
        raise Refused("SHARD_INPUT_INVALID", "shard input file does not exist: %s" % input_path)
    try:
        raw = input_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise Refused("SHARD_INPUT_INVALID", "could not read shard input %s (%s)" % (input_path, exc)) from None

    if input_path.suffix.lower() == ".json":
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise Refused("SHARD_INPUT_INVALID", "shard input JSON is malformed (%s)" % exc) from None
        if not isinstance(parsed, list) or len(parsed) == 0:
            raise Refused("SHARD_INPUT_INVALID", "shard input JSON must be a non-empty list")
        return len(parsed)

    lines = [line for line in raw.splitlines() if line.strip()]
    if not lines:
        raise Refused("SHARD_INPUT_INVALID", "shard input file has zero non-empty lines: %s" % input_path)
    return len(lines)


def plan_shards(
    spec_path: Path | str,
    out_dir: Path | str,
    *,
    shards: int = 2,
    workers: Optional[int] = None,
    card: Optional[str] = "T4",
    shape: Optional[str] = None,
    cap: Optional[float] = None,
    max_rate: Optional[float] = None,
    wall_s: Optional[float] = None,
    input_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Validate and materialize a deterministic horizontal shard plan (`shard_plan.json`) at $0.00."""
    require_number("SHARD_COUNT_INVALID", "shards", shards, low=1, inclusive=True, integer=True)
    if int(shards) > MAX_SHARDS:
        raise Refused("SHARD_COUNT_INVALID", "--shards must be <= %d (got %d)" % (MAX_SHARDS, int(shards)))

    spec = WindowSpec.from_file(spec_path)
    eff_card_name = card or spec.card or "T4"
    card_spec = resolve_card(eff_card_name)
    default_shape = (
        None
        if card_spec.card_class == "cpu" or not card_spec.shapes
        else ("standard" if "standard" in card_spec.shapes else card_spec.shapes[0])
    )
    eff_shape_in = shape if shape is not None else (spec.shape if spec.card == card_spec.name else default_shape)
    card_spec, eff_shape = validate_card_and_shape(card_spec.name, eff_shape_in)

    if workers is not None:
        require_number("SHARD_WORKERS_INVALID", "workers", workers, low=1, inclusive=True, integer=True)
        eff_workers = min(int(workers), int(shards), max(1, card_spec.pool_ceiling))
    else:
        eff_workers = min(int(shards), max(1, card_spec.pool_ceiling))

    total_items: Optional[int] = None
    if input_path is not None:
        total_items = _count_input_items(Path(input_path))

    total_cap = float(cap) if cap is not None else float(spec.cap)
    require_number("CAP_INVALID", "cap", total_cap, low=0.0, inclusive=False)
    cap_per_shard = round(total_cap / int(shards), 6)

    eff_max_rate = float(max_rate) if max_rate is not None else (
        float(spec.max_rate) if spec.max_rate is not None else float(card_spec.min_rate)
    )
    require_number("MAX_RATE_INVALID", "max_rate", eff_max_rate, low=0.0, inclusive=False)

    eff_wall_s = float(wall_s) if wall_s is not None else float(spec.wall_s)
    require_number("WALL_INVALID", "wall_s", eff_wall_s, low=0.0, inclusive=False)

    dtype = recommended_dtype_for_card(card_spec)
    out_root = Path(out_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    shard_entries: list[dict[str, Any]] = []
    for idx in range(int(shards)):
        item_count = None
        if total_items is not None:
            # Exact round-robin slice count for `idx` across `shards`
            item_count = (total_items - idx + int(shards) - 1) // int(shards) if idx < total_items else 0
        shard_id = "shard_%02d" % idx
        shard_entries.append({
            "shard_index": idx,
            "shard_total": int(shards),
            "shard_id": shard_id,
            "out_dir": str(out_root / "shards" / shard_id),
            "item_count": item_count,
            "env": [
                "COLAB_SHARD_INDEX=%d" % idx,
                "COLAB_SHARD_TOTAL=%d" % int(shards),
                "COLAB_SHARD_DTYPE=%s" % dtype,
            ],
        })

    plan: dict[str, Any] = {
        "schema_version": 1,
        "created_at": _utc_now(),
        "spec_path": str(Path(spec_path).resolve()),
        "out_dir": str(out_root),
        "card": card_spec.name,
        "shape": eff_shape,
        "recommended_dtype": dtype,
        "pool_ceiling": card_spec.pool_ceiling,
        "shards_total": int(shards),
        "workers": eff_workers,
        "total_items": total_items,
        "total_cap": total_cap,
        "cap_per_shard": cap_per_shard,
        "max_rate": eff_max_rate,
        "wall_s": eff_wall_s,
        "shards": shard_entries,
    }
    write_json_atomic(out_root / "shard_plan.json", plan)
    return plan


def merge_shard_outputs(
    out_dir: Path | str,
    rel_output: str,
    *,
    dest_path: Optional[Path | str] = None,
    allow_partial: bool = False,
) -> dict[str, Any]:
    """Deterministically merge `shards/shard_XX/collected/<rel_output>` across shards (.jsonl, .json list, or text)."""
    rel = _validate_rel_output(rel_output)
    out_root = Path(out_dir).resolve()
    plan_file = out_root / "shard_plan.json"
    if not plan_file.is_file():
        raise Refused("STATUS_DIR_MISSING", "shard_plan.json not found in %s" % out_root)
    plan = json.loads(plan_file.read_text(encoding="utf-8"))

    target = Path(dest_path).resolve() if dest_path else (out_root / "merged" / Path(*rel.parts))
    target.parent.mkdir(parents=True, exist_ok=True)

    is_json_array = target.suffix.lower() == ".json"
    merged_list: list[Any] = []
    merged_lines: list[str] = []
    missing_shards: list[str] = []
    included_shards: list[str] = []

    for entry in plan.get("shards", []):
        shard_id = str(entry["shard_id"])
        shard_dir = Path(entry["out_dir"])
        outcome_file = shard_dir / "outcome.json"
        done_ok = False
        if outcome_file.is_file():
            try:
                rec = json.loads(outcome_file.read_text(encoding="utf-8"))
                done_ok = isinstance(rec, dict) and rec.get("status") == "done" and rec.get("session_stopped_confirmed") is True
            except (OSError, ValueError):
                done_ok = False

        src = shard_dir / "collected" / Path(*rel.parts)
        if not done_ok or not src.is_file():
            missing_shards.append(shard_id)
            continue

        text = scrub(src.read_text(encoding="utf-8"))
        if is_json_array:
            try:
                parsed = json.loads(text)
            except ValueError as exc:
                raise Refused(
                    "SHARD_INPUT_INVALID",
                    "shard %s output %s is not valid JSON (%s)" % (shard_id, src, exc),
                ) from None
            if isinstance(parsed, list):
                merged_list.extend(parsed)
            else:
                merged_list.append(parsed)
        else:
            for line in text.splitlines():
                if line.strip():
                    merged_lines.append(line)
        included_shards.append(shard_id)

    if missing_shards and not allow_partial:
        raise Refused(
            "SHARD_MERGE_INCOMPLETE",
            "cannot merge %s: incomplete or missing shards %s" % (rel_output, ", ".join(missing_shards)),
        )

    if is_json_array:
        write_json_atomic(target, merged_list)
        record_count = len(merged_list)
    else:
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(("\n".join(merged_lines) + ("\n" if merged_lines else "")), encoding="utf-8")
        tmp.replace(target)
        record_count = len(merged_lines)

    return {
        "dest": str(target),
        "included_shards": included_shards,
        "missing_shards": missing_shards,
        "record_count": record_count,
    }


def _shard_already_done(shard_out_dir: Path) -> Optional[dict[str, Any]]:
    outcome_file = shard_out_dir / "outcome.json"
    if not outcome_file.is_file():
        return None
    try:
        rec = json.loads(outcome_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(rec, dict) and rec.get("status") == "done" and rec.get("session_stopped_confirmed") is True:
        return rec
    return None


def _archive_failed_shard_dir(out_root: Path, shard_id: str, shard_out: Path) -> Optional[Path]:
    """Archive a non-empty unfinished shard directory so `--resume` can relaunch it cleanly."""
    if not shard_out.is_dir() or not any(shard_out.iterdir()):
        return None
    if (shard_out / "session_open.json").exists() or (shard_out / "stop_pending.json").exists():
        raise Refused(
            "SHARD_STOP_UNCONFIRMED",
            "cannot resume %s: unconfirmed session marker in %s; run stop --out-dir first" % (shard_id, shard_out),
        )
    archive_root = out_root / "attempts"
    archive_root.mkdir(parents=True, exist_ok=True)
    attempt_idx = 1
    while (dest := archive_root / ("%s.attempt_%02d" % (shard_id, attempt_idx))).exists():
        attempt_idx += 1
    shard_out.rename(dest)
    return dest


def run_shards(
    spec_path: Path | str,
    out_dir: Path | str,
    *,
    shards: int = 2,
    workers: Optional[int] = None,
    card: Optional[str] = "T4",
    shape: Optional[str] = None,
    cap: Optional[float] = None,
    max_rate: Optional[float] = None,
    wall_s: Optional[float] = None,
    input_path: Optional[Path | str] = None,
    extra_env: Optional[list[str]] = None,
    dry: bool = False,
    local_cpu: bool = False,
    resume: bool = False,
    min_balance: Optional[float] = None,
    allow_sealed: bool = False,
    merge_output: Optional[str] = None,
    state_dir: Optional[Path | str] = None,
    colab_factory: Optional[Callable[[], Colab]] = None,
    log: Callable[[str], None] = lambda _m: None,
    trace: Callable[[str], None] = lambda _m: None,
    stop_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    """Plan and run `shards` horizontal Colab windows in parallel across up to `workers` VMs (e.g. 2x T4)."""
    if merge_output is not None:
        _validate_rel_output(merge_output)

    plan = plan_shards(
        spec_path,
        out_dir,
        shards=shards,
        workers=workers,
        card=card,
        shape=shape,
        cap=cap,
        max_rate=max_rate,
        wall_s=wall_s,
        input_path=input_path,
    )
    out_root = Path(plan["out_dir"])
    eff_state_dir = Path(state_dir).resolve() if state_dir else (out_root / "state")
    eff_state_dir.mkdir(parents=True, exist_ok=True)

    caller_env = list(extra_env or [])
    eff_stop = stop_event if stop_event is not None else threading.Event()
    sig_state: dict[str, Optional[int]] = {"signum": None}
    old_handlers: dict[Any, Any] = {}

    def _on_signal(signum, _frame) -> None:
        if sig_state["signum"] is None:
            sig_state["signum"] = signum
        eff_stop.set()

    def _record_from_exception(entry: dict[str, Any], shard_out: Path, *, status: str, exit_code: int, err: str) -> dict[str, Any]:
        spend_ccu = 0.0
        outcome_file = shard_out / "outcome.json"
        if outcome_file.is_file():
            try:
                rec = json.loads(outcome_file.read_text(encoding="utf-8"))
                if isinstance(rec, dict):
                    spend_ccu = float(rec.get("spend_ccu") or 0.0)
                    stopped_ok = bool(rec.get("session_stopped_confirmed"))
                else:
                    stopped_ok = not (shard_out / "session_open.json").is_file() and not (shard_out / "stop_pending.json").is_file()
            except (OSError, ValueError):
                stopped_ok = not (shard_out / "session_open.json").is_file() and not (shard_out / "stop_pending.json").is_file()
        else:
            stopped_ok = not (shard_out / "session_open.json").is_file() and not (shard_out / "stop_pending.json").is_file()
        return {
            "shard_id": str(entry["shard_id"]),
            "shard_index": entry["shard_index"],
            "status": status,
            "resumed": False,
            "spend_ccu": spend_ccu,
            "session_stopped_confirmed": stopped_ok,
            "exit_code": exit_code,
            "error": err,
            "out_dir": str(shard_out),
        }

    def _run_one(entry: dict[str, Any]) -> dict[str, Any]:
        shard_id = str(entry["shard_id"])
        shard_out = Path(entry["out_dir"])

        if eff_stop.is_set():
            return {
                "shard_id": shard_id,
                "shard_index": entry["shard_index"],
                "status": "interrupted",
                "resumed": False,
                "spend_ccu": 0.0,
                "session_stopped_confirmed": True,
                "exit_code": 130,
                "error": "interrupted before launch",
                "out_dir": str(shard_out),
            }

        if resume and not dry:
            prev = _shard_already_done(shard_out)
            if prev is not None:
                log("shard: resuming %s (already done, spend_ccu=%s)" % (shard_id, prev.get("spend_ccu", 0.0)))
                return {
                    "shard_id": shard_id,
                    "shard_index": entry["shard_index"],
                    "status": "done",
                    "resumed": True,
                    "spend_ccu": float(prev.get("spend_ccu") or 0.0),
                    "session_stopped_confirmed": True,
                    "exit_code": 0,
                    "out_dir": str(shard_out),
                }
            try:
                archived = _archive_failed_shard_dir(out_root, shard_id, shard_out)
            except Refused as exc:
                return {
                    "shard_id": shard_id,
                    "shard_index": entry["shard_index"],
                    "status": "refused",
                    "resumed": False,
                    "spend_ccu": 0.0,
                    "session_stopped_confirmed": False,
                    "exit_code": 1,
                    "error": "%s: %s" % (exc.code, exc.message),
                    "out_dir": str(shard_out),
                }
            if archived is not None:
                log("shard: archived unfinished %s to %s before resume" % (shard_id, archived))

        client = None
        if not dry and not local_cpu:
            client = colab_factory() if colab_factory is not None else cli_from_env()

        merged_env = list(entry["env"]) + caller_env
        try:
            res = launch_window(
                plan["spec_path"],
                shard_out,
                card=plan["card"],
                shape=plan["shape"],
                cap=plan["cap_per_shard"],
                max_rate=plan["max_rate"],
                wall_s=plan["wall_s"],
                extra_env=merged_env,
                dry=dry,
                local_cpu=local_cpu,
                allow_sealed=allow_sealed,
                state_dir=eff_state_dir,
                min_balance=min_balance,
                colab=client,
                log=log,
                trace=trace,
                stop_event=eff_stop,
            )
            if dry:
                return {
                    "shard_id": shard_id,
                    "shard_index": entry["shard_index"],
                    "status": "dry_run",
                    "resumed": False,
                    "spend_ccu": 0.0,
                    "session_stopped_confirmed": True,
                    "exit_code": 0,
                    "out_dir": str(shard_out),
                }
            return {
                "shard_id": shard_id,
                "shard_index": entry["shard_index"],
                "status": res.get("status", "error"),
                "resumed": False,
                "spend_ccu": float(res.get("spend_ccu") or 0.0),
                "session_stopped_confirmed": bool(res.get("session_stopped_confirmed")),
                "exit_code": int(res.get("exit_code", 2)),
                "out_dir": str(shard_out),
            }
        except Refused as exc:
            return {
                "shard_id": shard_id,
                "shard_index": entry["shard_index"],
                "status": "refused",
                "resumed": False,
                "spend_ccu": 0.0,
                "session_stopped_confirmed": True,
                "exit_code": 1,
                "error": "%s: %s" % (exc.code, exc.message),
                "out_dir": str(shard_out),
            }
        except (RunInterrupted, KeyboardInterrupt) as exc:
            eff_stop.set()
            return _record_from_exception(
                entry, shard_out, status="interrupted", exit_code=130,
                err="%s: %s" % (type(exc).__name__, scrub(str(exc))),
            )
        except Exception as exc:  # noqa: BLE001 — isolate per-shard worker failure into shard_summary.json
            return _record_from_exception(
                entry, shard_out, status="error", exit_code=2,
                err="%s: %s" % (type(exc).__name__, scrub(str(exc))),
            )

    results: list[dict[str, Any]] = []
    max_workers = max(1, int(plan["workers"]))
    if threading.current_thread() is threading.main_thread():
        sigs: list[signal.Signals] = [signal.SIGINT, signal.SIGTERM]
        if hasattr(signal, "SIGHUP"):
            sigs.append(signal.SIGHUP)
        for s in sigs:
            old_handlers[s] = signal.signal(s, _on_signal)
    try:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(_run_one, entry): entry for entry in plan["shards"]}
            for fut in as_completed(futs):
                entry = futs[fut]
                try:
                    results.append(fut.result())
                except Exception as exc:  # noqa: BLE001 — isolate future error into shard_summary.json
                    results.append(
                        _record_from_exception(
                            entry, Path(entry["out_dir"]), status="error", exit_code=2,
                            err="%s: %s" % (type(exc).__name__, scrub(str(exc))),
                        )
                    )
    finally:
        for s, prev in old_handlers.items():
            signal.signal(s, prev)

    results.sort(key=lambda r: int(r["shard_index"]))
    done_count = sum(1 for r in results if r["status"] in ("done", "dry_run"))
    resumed_count = sum(1 for r in results if r.get("resumed"))
    spend_total = round(sum(float(r.get("spend_ccu") or 0.0) for r in results), 6)
    all_stopped = all(bool(r.get("session_stopped_confirmed")) for r in results)

    merged_info: Optional[dict[str, Any]] = None
    if merge_output is not None and not dry and done_count == len(results) and all_stopped:
        merged_info = merge_shard_outputs(out_root, merge_output)

    all_ok = done_count == len(results) and all_stopped
    summary: dict[str, Any] = {
        "schema_version": 1,
        "finished_at": _utc_now(),
        "card": plan["card"],
        "shape": plan["shape"],
        "recommended_dtype": plan["recommended_dtype"],
        "shards_total": len(results),
        "workers": max_workers,
        "done": done_count,
        "failed": len(results) - done_count,
        "resumed_count": resumed_count,
        "spend_ccu_total": spend_total,
        "all_stopped_confirmed": all_stopped,
        "interrupted": bool(eff_stop.is_set()),
        "interrupted_signal": sig_state["signum"],
        "merged": merged_info,
        "exit_code": 0 if all_ok else (130 if eff_stop.is_set() and all_stopped else 2),
        "shards": results,
    }
    write_json_atomic(out_root / "shard_summary.json", summary)
    return summary


__all__ = [
    "MAX_SHARDS",
    "merge_shard_outputs",
    "plan_shards",
    "recommended_dtype_for_card",
    "run_shards",
]
