"""Continuous work engine: unattended multi-pool queue, per-card backoff, resume, and four-way outcome buckets."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import threading
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional

from colab_runner.cards import pool_key_for_card, resolve_card, validate_card_and_shape
from colab_runner.colab_cli import Colab, cli_from_env, scrub
from colab_runner.errors import Refused
from colab_runner.manifest import WindowSpec, _reject_unknown_keys
from colab_runner.runner import RunInterrupted, Runner, require_number, write_json_atomic

OUTCOME_BUCKETS = ("done", "failed-ours", "failed-Google", "refused-capacity")
QUEUE_JOB_ID_RE = re.compile(r"[A-Za-z0-9_-]+")
DEFAULT_CAPACITY_BACKOFF_S = 60.0
_MAX_BACKOFF_EXP = 4


def _utc_now() -> str:
    return datetime.now(timezone.utc).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def classify_window_outcome(outcome: Mapping[str, Any]) -> str:
    """Classify any finished window outcome into `done`, `failed-ours`, `failed-Google`, or `refused-capacity`."""
    status = str(outcome.get("status") or "")
    if status == "done":
        return "done"
    refusal = outcome.get("refusal") or {}
    code = str(refusal.get("code") or "")
    msg = str(refusal.get("message") or "").lower()
    opened = bool(outcome.get("opened"))
    if not opened and (
        code == "POOL_CEILING_REACHED"
        or (code == "SESSION_OPEN_FAILED" and any(
            k in msg for k in ("capacity", "unavailable", "503", "412", "exhausted", "quota", "cannot assign", "refused")
        ))
    ):
        return "refused-capacity"
    if status in ("unreachable", "shape_mismatch", "card_mismatch") or (
        code in ("SESSION_OPEN_FAILED", "UPLOAD_FAILED", "SESSIONS_READ_FAILED")
        and any(k in msg for k in ("500", "502", "503", "504", "service", "internal error", "connection", "reset", "timed out", "timeout"))
    ):
        return "failed-Google"
    return "failed-ours"


@dataclass(frozen=True)
class FallbackTarget:
    """One opt-in fallback card tier for an explicitly non-comparative (`comparative = false`) queued job."""

    card: str
    shape: Optional[str]
    max_rate: float
    after_refusals: int = 1
    cap: Optional[float] = None
    wall_s: Optional[float] = None


@dataclass(frozen=True)
class QueueJobSpec:
    """One queued Colab window with validated purpose, line of work, cap, wall, and output directory."""

    job_id: str
    spec_path: Path
    spec: WindowSpec
    purpose: str
    line: str
    card: str
    shape: Optional[str]
    max_rate: float
    cap: float
    wall_s: float
    out_dir: Path
    env: tuple[str, ...] = ()
    allow_sealed: bool = False
    comparative: bool = True
    fallbacks: tuple[FallbackTarget, ...] = ()
    explicit_out_dir: bool = False


@dataclass(frozen=True)
class QueueSpec:
    """Validated file-backed multi-job queue ready for unattended execution."""

    queue_path: Path
    out_root: Path
    state_dir: Optional[Path]
    default_line: str
    jobs: tuple[QueueJobSpec, ...]
    capacity_retries: int = 0
    capacity_backoff_s: float = DEFAULT_CAPACITY_BACKOFF_S
    min_balance: Optional[float] = None

    @classmethod
    def from_file(cls, path: Path | str) -> "QueueSpec":
        """Load and validate a `.toml` or `.json` queue manifest, enforcing purpose and single-card-per-study rules."""
        qp = Path(path)
        if not qp.is_file():
            raise Refused("SPEC_NOT_FOUND", "queue spec does not exist: %s" % qp)
        raw_text = qp.read_text(encoding="utf-8")
        try:
            data = json.loads(raw_text) if qp.suffix.lower() == ".json" else tomllib.loads(raw_text)
        except (ValueError, tomllib.TOMLDecodeError) as exc:
            raise Refused("SPEC_INVALID", "could not parse queue %s (%s)" % (qp, exc)) from None
        if not isinstance(data, dict) or data.get("schema_version", 1) != 1:
            raise Refused("SPEC_INVALID", "queue manifest must have schema_version = 1")
        if "publish" in data:
            raise Refused("SPEC_INVALID", "[publish] was removed; delete it; publish with `hf upload`")
        _reject_unknown_keys(
            data,
            frozenset({
                "schema_version", "queue", "out_root", "state_dir", "line",
                "capacity_retries", "capacity_backoff_s", "min_balance", "jobs",
            }),
            "queue top-level",
        )
        qtbl = data.get("queue", {})
        if not isinstance(qtbl, Mapping):
            raise Refused("SPEC_INVALID", "queue section [queue] must be a table/object")
        _reject_unknown_keys(
            qtbl,
            frozenset({"out_root", "state_dir", "line", "capacity_retries", "capacity_backoff_s", "min_balance"}),
            "[queue]",
        )
        base_dir = qp.resolve().parent
        raw_root = str(qtbl.get("out_root") or data.get("out_root") or "queue_runs").strip()
        out_root = (base_dir / raw_root) if not Path(raw_root).is_absolute() else Path(raw_root)
        raw_state_val = qtbl.get("state_dir") if "state_dir" in qtbl else data.get("state_dir")
        if raw_state_val is not None:
            if not isinstance(raw_state_val, str) or not raw_state_val.strip():
                raise Refused("SPEC_INVALID", "queue state_dir must be a non-empty string")
            s_raw = raw_state_val.strip()
            state_dir: Optional[Path] = (
                (base_dir / s_raw) if not Path(s_raw).is_absolute() else Path(s_raw)
            ).resolve()
        else:
            state_dir = None
        default_line = str(qtbl.get("line") or data.get("line") or "").strip()

        raw_retries = qtbl["capacity_retries"] if "capacity_retries" in qtbl else data.get("capacity_retries", 0)
        require_number("SPEC_INVALID", "queue.capacity_retries", raw_retries, low=0, inclusive=True, integer=True)
        capacity_retries = int(raw_retries)

        raw_backoff = (
            qtbl["capacity_backoff_s"]
            if "capacity_backoff_s" in qtbl
            else data.get("capacity_backoff_s", DEFAULT_CAPACITY_BACKOFF_S)
        )
        require_number("SPEC_INVALID", "queue.capacity_backoff_s", raw_backoff, low=0.0, inclusive=True)
        capacity_backoff_s = float(raw_backoff)

        raw_min_bal = qtbl["min_balance"] if "min_balance" in qtbl else data.get("min_balance")
        if raw_min_bal is not None:
            require_number("SPEC_INVALID", "queue.min_balance", raw_min_bal, low=0.0, inclusive=True)
            min_balance: Optional[float] = float(raw_min_bal)
        else:
            min_balance = None

        raw_jobs = data.get("jobs")
        if not isinstance(raw_jobs, list) or not raw_jobs:
            raise Refused("SPEC_INVALID", "queue manifest must declare at least one [[jobs]] entry")

        jobs: list[QueueJobSpec] = []
        seen_ids: set[str] = set()
        seen_dirs: set[Path] = set()
        for idx, entry in enumerate(raw_jobs):
            if not isinstance(entry, Mapping):
                raise Refused("SPEC_INVALID", "jobs[%d] must be a table/object" % idx)
            _reject_unknown_keys(
                entry,
                frozenset({
                    "id", "spec", "purpose", "line", "card", "shape",
                    "max_rate", "cap", "wall_s", "out_dir", "env", "allow_sealed",
                    "comparative", "fallback",
                }),
                "jobs[%d]" % idx,
            )
            job_id = str(entry.get("id") or ("job-%d" % (idx + 1))).strip()
            if not QUEUE_JOB_ID_RE.fullmatch(job_id) or job_id in seen_ids:
                raise Refused("SPEC_INVALID", "jobs[%d].id must be a unique [A-Za-z0-9_-]+ name" % idx)
            seen_ids.add(job_id)

            raw_spec = entry.get("spec")
            if not isinstance(raw_spec, str) or not raw_spec.strip():
                raise Refused("SPEC_INVALID", "jobs[%d].spec is required" % idx)
            sp = (base_dir / raw_spec.strip()) if not Path(raw_spec.strip()).is_absolute() else Path(raw_spec.strip())
            spec = WindowSpec.from_file(sp)

            purpose = str(entry.get("purpose", "")).strip() or spec.purpose
            if not purpose:
                raise Refused("SPEC_INVALID", "queued job %r requires a non-empty stated purpose" % job_id)
            line = str(entry.get("line", "")).strip() or default_line or spec.line
            if not line:
                raise Refused("SPEC_INVALID", "queued job %r requires a non-empty line of work" % job_id)

            raw_card = str(entry.get("card") or spec.card)
            raw_shape = entry["shape"] if "shape" in entry else spec.shape
            shape_in = None if raw_shape is None else str(raw_shape).strip().lower() or None
            card_spec, clean_shape = validate_card_and_shape(raw_card, shape_in)

            raw_cap = entry.get("cap")
            raw_rate_entry = entry.get("max_rate")
            raw_wall = entry.get("wall_s")
            eff_cap = float(spec.cap if raw_cap is None else raw_cap)
            eff_rate = float((spec.max_rate or 0.0) if raw_rate_entry is None else raw_rate_entry)
            eff_wall = float(spec.wall_s if raw_wall is None else raw_wall)
            if eff_cap <= 0 or eff_rate <= 0 or eff_wall <= 0:
                raise Refused("SPEC_INVALID", "queued job %r cap, max_rate, and wall_s must be > 0" % job_id)

            raw_out = entry.get("out_dir")
            explicit_out_dir = bool(raw_out)
            out_dir = (
                ((base_dir / str(raw_out).strip()) if not Path(str(raw_out).strip()).is_absolute() else Path(str(raw_out).strip()))
                if raw_out
                else (out_root / job_id)
            ).resolve()
            if out_dir in seen_dirs:
                raise Refused("OUT_DIR_INVALID", "queued job %r duplicates out_dir %s" % (job_id, out_dir))
            seen_dirs.add(out_dir)

            raw_env = entry.get("env") or ()
            if not isinstance(raw_env, (list, tuple)) or not all(isinstance(x, str) for x in raw_env):
                raise Refused("SPEC_INVALID", "jobs[%d].env must be a list of strings" % idx)

            raw_comp = entry.get("comparative", True)
            if not isinstance(raw_comp, bool):
                raise Refused("SPEC_INVALID", "jobs[%d].comparative must be a boolean" % idx)

            fallbacks = _parse_job_fallbacks(
                entry.get("fallback"),
                job_id=job_id,
                idx=idx,
                comparative=raw_comp,
                primary_card=card_spec.name,
                primary_shape=clean_shape,
                spec=spec,
            )

            _validate_target_cap_budget(
                job_id=job_id,
                target_label="primary %s" % card_spec.name,
                spec=spec,
                card_spec=card_spec,
                max_rate=eff_rate,
                cap=eff_cap,
            )
            for fidx, fb in enumerate(fallbacks):
                _validate_target_cap_budget(
                    job_id=job_id,
                    target_label="fallback[%d] %s" % (fidx, fb.card),
                    spec=spec,
                    card_spec=resolve_card(fb.card),
                    max_rate=fb.max_rate,
                    cap=fb.cap if fb.cap is not None else eff_cap,
                )

            jobs.append(QueueJobSpec(
                job_id=job_id,
                spec_path=sp.resolve(),
                spec=spec,
                purpose=purpose,
                line=line,
                card=card_spec.name,
                shape=clean_shape,
                max_rate=eff_rate,
                cap=eff_cap,
                wall_s=eff_wall,
                out_dir=out_dir,
                env=tuple(raw_env),
                allow_sealed=bool(entry.get("allow_sealed", False)),
                comparative=raw_comp,
                fallbacks=fallbacks,
                explicit_out_dir=explicit_out_dir,
            ))

        # StudyLedger invariant: a study locks to one GPU card on first open, so multi-job shared studies cannot
        # mix fallback GPU cards inside the same queue.
        gpu_jobs_by_study: dict[str, list[QueueJobSpec]] = {}
        for j in jobs:
            has_gpu_target = resolve_card(j.card).card_class == "gpu" or any(
                resolve_card(fb.card).card_class == "gpu" for fb in j.fallbacks
            )
            if has_gpu_target:
                gpu_jobs_by_study.setdefault(j.spec.study, []).append(j)
        for study_name, study_jobs in gpu_jobs_by_study.items():
            if len(study_jobs) > 1:
                for j in study_jobs:
                    if any(resolve_card(fb.card).card_class == "gpu" and fb.card != j.card for fb in j.fallbacks):
                        raise Refused(
                            "CARD_MIX_REFUSED",
                            "fallback job %r shares study %r with another GPU job in the queue; use a distinct study "
                            "per job to preserve StudyLedger single-card-per-study invariants"
                            % (j.job_id, study_name),
                        )

        return cls(
            queue_path=qp.resolve(),
            out_root=out_root.resolve(),
            state_dir=state_dir,
            default_line=default_line,
            jobs=tuple(jobs),
            capacity_retries=capacity_retries,
            capacity_backoff_s=capacity_backoff_s,
            min_balance=min_balance,
        )


def _validate_target_cap_budget(
    *,
    job_id: str,
    target_label: str,
    spec: WindowSpec,
    card_spec: Any,
    max_rate: float,
    cap: float,
) -> None:
    """Fail fast at queue validation when a primary or fallback card's cap cannot clear its cleanup reserve."""
    from colab_runner.launcher import cleanup_outputs_bound_s, default_cleanup_bound_s
    from colab_runner.spend import SpendGuard

    probe = Runner(Colab(), "probe", Path.cwd() / "probe_out")
    if spec.cleanup_bound_s is not None:
        eff_cleanup = float(spec.cleanup_bound_s)
    else:
        outputs_bound_s = cleanup_outputs_bound_s(spec, card_spec, download_timeout_s=probe.download_timeout_s)
        eff_cleanup = default_cleanup_bound_s(spec.resident, Runner, outputs_bound_s=outputs_bound_s)
    try:
        SpendGuard(max_rate=max_rate, cap=cap, margin=spec.margin, cleanup_bound_s=eff_cleanup)
    except Refused as exc:
        if exc.code == "CAP_TOO_SMALL_FOR_CLEANUP":
            raise Refused(
                "CAP_TOO_SMALL_FOR_CLEANUP",
                "queued job %r (%s): %s (raise `cap` on this target or reduce declared outputs)"
                % (job_id, target_label, exc.message),
            ) from None
        raise


def _parse_job_fallbacks(
    raw_fb: Any,
    *,
    job_id: str,
    idx: int,
    comparative: bool,
    primary_card: str,
    primary_shape: Optional[str],
    spec: WindowSpec,
) -> tuple[FallbackTarget, ...]:
    if raw_fb is None:
        return ()
    if not isinstance(raw_fb, list):
        raise Refused("SPEC_INVALID", "jobs[%d].fallback must be a list of tables/objects" % idx)
    if not raw_fb:
        return ()
    if comparative:
        raise Refused(
            "FALLBACK_COMPARATIVE_REFUSED",
            "queued job %r declares fallback card(s) but comparative is not false; mixed-card fallback is forbidden "
            "for comparative studies" % job_id,
        )
    seen_targets: set[tuple[str, Optional[str]]] = {(primary_card, primary_shape)}
    parsed: list[FallbackTarget] = []
    for fidx, item in enumerate(raw_fb):
        scope = "jobs[%d].fallback[%d]" % (idx, fidx)
        if not isinstance(item, Mapping):
            raise Refused("SPEC_INVALID", "%s must be a table/object" % scope)
        _reject_unknown_keys(item, frozenset({"card", "shape", "max_rate", "after_refusals", "cap", "wall_s"}), scope)
        raw_card = item.get("card")
        if not isinstance(raw_card, str) or not raw_card.strip():
            raise Refused("SPEC_INVALID", "%s.card is required" % scope)
        raw_shape = item.get("shape")
        shape_in = None if raw_shape is None else str(raw_shape).strip().lower() or None
        fb_card_spec, fb_shape = validate_card_and_shape(raw_card, shape_in)

        raw_rate = item.get("max_rate")
        if raw_rate is None and fb_card_spec.card_class == "cpu":
            raw_rate = fb_card_spec.default_rate
        require_number("SPEC_INVALID", "%s.max_rate" % scope, raw_rate)
        assert raw_rate is not None
        fb_rate = float(raw_rate)

        raw_after = item.get("after_refusals", 1)
        require_number("SPEC_INVALID", "%s.after_refusals" % scope, raw_after, low=1, inclusive=True, integer=True)
        after_refusals = int(raw_after)

        raw_fb_cap = item.get("cap")
        if raw_fb_cap is not None:
            require_number("SPEC_INVALID", "%s.cap" % scope, raw_fb_cap)
            fb_cap: Optional[float] = float(raw_fb_cap)
        else:
            fb_cap = None

        raw_fb_wall = item.get("wall_s")
        if raw_fb_wall is not None:
            require_number("SPEC_INVALID", "%s.wall_s" % scope, raw_fb_wall)
            fb_wall: Optional[float] = float(raw_fb_wall)
        else:
            fb_wall = None

        key = (fb_card_spec.name, fb_shape)
        if key in seen_targets:
            raise Refused(
                "SPEC_INVALID",
                "%s duplicates primary or earlier fallback target (%s, %s)" % (scope, fb_card_spec.name, fb_shape),
            )
        seen_targets.add(key)

        if spec.sealed is not None and fb_card_spec.name not in spec.sealed.allowed_cards:
            raise Refused(
                "SEALED_DESTINATION_REFUSED",
                "fallback card %s for job %r is not in [inputs.sealed].allowed_cards %r"
                % (fb_card_spec.name, job_id, spec.sealed.allowed_cards),
            )

        parsed.append(FallbackTarget(
            card=fb_card_spec.name,
            shape=fb_shape,
            max_rate=fb_rate,
            after_refusals=after_refusals,
            cap=fb_cap,
            wall_s=fb_wall,
        ))
    return tuple(parsed)


@dataclass
class _JobSlot:
    idx: int
    job: QueueJobSpec
    out_dir: Path
    targets: list[tuple[str, Optional[str], float, int, float, float]] = field(default_factory=list)
    target_idx: int = 0
    refusals_on_target: int = 0
    total_attempts: int = 0
    fallback_reason: Optional[str] = None

    def active_target(self) -> tuple[str, Optional[str], float, float, float]:
        card, shape, max_rate, _, cap, wall_s = self.targets[self.target_idx]
        return card, shape, max_rate, cap, wall_s

    def active_pool_key(self, *, local_cpu: bool) -> str:
        if local_cpu:
            return "CPU"
        card, shape, _, _, _ = self.active_target()
        return pool_key_for_card(resolve_card(card), shape)


def _archive_attempt_dir(out_dir: Path, *, refusal_receipt: Optional[Mapping[str, Any]] = None) -> Path:
    """Move a confirmed-stopped prior attempt directory aside so retries stay attempt-safe and keep prior receipts."""
    attempts_root = out_dir.parent / (out_dir.name + ".attempts")
    attempts_root.mkdir(parents=True, exist_ok=True)
    idx = 1
    while (attempts_root / ("attempt-%02d" % idx)).exists():
        idx += 1
    dest = attempts_root / ("attempt-%02d" % idx)
    if out_dir.exists():
        shutil.move(str(out_dir), str(dest))
    else:
        dest.mkdir(parents=True, exist_ok=True)
    if refusal_receipt is not None and not (dest / "outcome.json").is_file():
        write_json_atomic(dest / "refusal_receipt.json", dict(refusal_receipt))
    return dest


@dataclass
class _QueueContext:
    """Mutable runtime state shared across one `run_queue` execution."""

    q: QueueSpec
    local_cpu: bool
    dry: bool
    resume: bool
    live_mode: bool
    eff_out_root: Path
    eff_state_dir: Path
    open_lock_path: Path
    state_file: Path
    eff_min_balance: Optional[float]
    eff_cap_retries: int
    eff_cap_backoff_s: float
    client: Optional[Colab]
    clock: Callable[[], float]
    sleep: Callable[[float], None]
    log: Callable[[str], None]
    trace: Callable[[str], None]
    eff_stop: threading.Event
    slots: list[_JobSlot]
    records: list[dict[str, Any]]
    queue_state: dict[str, Any]
    pending: list[_JobSlot]
    pool_cooldown_until: dict[str, float] = field(default_factory=dict)
    pool_refusal_streak: dict[str, int] = field(default_factory=dict)


@dataclass
class _AttemptResult:
    """Outcome of a single `launch_window` attempt inside `run_queue`."""

    outcome: Optional[dict[str, Any]]
    err_msg: Optional[str]
    refused_code: Optional[str]
    interrupted_exc: bool


def _build_queue_slots(
    q: QueueSpec, *, out_root: Optional[Path | str], eff_out_root: Path,
) -> list[_JobSlot]:
    slots: list[_JobSlot] = []
    for idx, j in enumerate(q.jobs):
        job_out_dir = j.out_dir if (j.explicit_out_dir or out_root is None) else (eff_out_root / j.job_id).resolve()
        targets: list[tuple[str, Optional[str], float, int, float, float]] = [
            (j.card, j.shape, j.max_rate, 0, j.cap, j.wall_s),
        ]
        for fb in j.fallbacks:
            targets.append((
                fb.card,
                fb.shape,
                fb.max_rate,
                fb.after_refusals,
                fb.cap if fb.cap is not None else j.cap,
                fb.wall_s if fb.wall_s is not None else j.wall_s,
            ))
        slots.append(_JobSlot(idx=idx, job=j, out_dir=job_out_dir, targets=targets))
    return slots


def _init_job_records(slots: list[_JobSlot], *, local_cpu: bool) -> list[dict[str, Any]]:
    return [
        {
            "job_id": slot.job.job_id,
            "spec_path": str(slot.job.spec_path),
            "out_dir": str(slot.out_dir),
            "line": slot.job.line,
            "purpose": slot.job.purpose,
            "card": "CPU" if local_cpu else slot.job.card,
            "shape": None if local_cpu else slot.job.shape,
            "primary_card": slot.job.card,
            "primary_shape": slot.job.shape,
            "comparative": slot.job.comparative,
            "fallback_used": False,
            "fallback_reason": None,
            "cap_ccu": slot.job.cap,
            "max_rate": slot.job.max_rate,
            "wall_s": slot.job.wall_s,
            "state": "queued",
            "resumed": False,
            "status": None,
            "outcome_bucket": None,
            "spend_ccu": 0.0,
            "session_stopped_confirmed": None,
            "error": None,
            "attempts": [],
        }
        for slot in slots
    ]


def _resolve_pending_slots(
    slots: list[_JobSlot],
    records: list[dict[str, Any]],
    queue_state: dict[str, Any],
    *,
    resume: bool,
    log: Callable[[str], None],
) -> list[_JobSlot]:
    from colab_runner.launcher import _load_opt_json

    if not resume:
        return list(slots)
    pending: list[_JobSlot] = []
    for slot in slots:
        rec = records[slot.idx]
        marker, pend_path = slot.out_dir / "session_open.json", slot.out_dir / "stop_pending.json"
        if marker.is_file() or pend_path.is_file():
            rec["session_stopped_confirmed"] = False
            rec["error"] = "prior run has unconfirmed stop; run stop --out-dir before resuming"
            queue_state["halted_reason"] = "STOP_NOT_CONFIRMED on %s" % slot.job.job_id
            break
        prior = _load_opt_json(slot.out_dir / "outcome.json")
        if prior is not None and prior.get("status") == "done" and prior.get("session_stopped_confirmed") is True:
            rec["state"] = "skipped_done"
            rec["resumed"] = True
            rec["status"] = "done"
            rec["outcome_bucket"] = "done"
            rec["spend_ccu"] = float(prior.get("spend_ccu") or 0.0)
            rec["card"] = prior.get("card") or rec["card"]
            if "shape" in prior:
                rec["shape"] = prior.get("shape")
            rec["session_stopped_confirmed"] = True
            rec["error"] = None
            fb_prior = prior.get("fallback")
            if isinstance(fb_prior, dict) and fb_prior.get("used"):
                rec["fallback_used"] = True
                rec["fallback_reason"] = fb_prior.get("reason")
            log("queue resume: skipping %s (already done, spend_ccu=%s)" % (slot.job.job_id, rec["spend_ccu"]))
            continue
        pending.append(slot)
    return pending


def _init_queue_context(
    queue_path: Path | str,
    *,
    local_cpu: bool,
    dry: bool,
    resume: bool,
    out_root: Optional[Path | str],
    state_dir: Optional[Path | str],
    min_balance: Optional[float],
    capacity_retries: Optional[int],
    capacity_backoff_s: Optional[float],
    colab: Optional[Colab],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    log: Callable[[str], None],
    trace: Callable[[str], None],
    stop_event: Optional[threading.Event],
) -> _QueueContext:
    from colab_runner.launcher import _default_open_lock_path, _default_user_state_dir

    q = QueueSpec.from_file(queue_path)
    if min_balance is not None:
        require_number("SPEC_INVALID", "min_balance", min_balance, low=0.0, inclusive=True)
    if capacity_retries is not None:
        require_number("SPEC_INVALID", "capacity_retries", capacity_retries, low=0, inclusive=True, integer=True)
    if capacity_backoff_s is not None:
        require_number("SPEC_INVALID", "capacity_backoff_s", capacity_backoff_s, low=0.0, inclusive=True)

    eff_out_root = Path(out_root).resolve() if out_root is not None else q.out_root
    eff_min_balance = q.min_balance if min_balance is None else float(min_balance)
    eff_cap_retries = q.capacity_retries if capacity_retries is None else int(capacity_retries)
    eff_cap_backoff_s = q.capacity_backoff_s if capacity_backoff_s is None else float(capacity_backoff_s)

    explicit_state = Path(state_dir).resolve() if state_dir is not None else q.state_dir
    if explicit_state is not None:
        eff_state_dir = explicit_state
        open_lock_path = eff_state_dir / "open.lock"
    else:
        env_state = os.environ.get("COLAB_RUNNER_STATE_DIR", "").strip()
        eff_state_dir = Path(env_state).resolve() if env_state else _default_user_state_dir()
        open_lock_path = _default_open_lock_path(None)
    eff_state_dir.mkdir(parents=True, exist_ok=True)
    eff_out_root.mkdir(parents=True, exist_ok=True)
    state_file = eff_out_root / "queue_state.json"

    slots = _build_queue_slots(q, out_root=out_root, eff_out_root=eff_out_root)
    records = _init_job_records(slots, local_cpu=local_cpu)
    queue_state: dict[str, Any] = {
        "schema_version": 1,
        "queue_path": str(q.queue_path),
        "out_root": str(eff_out_root),
        "state_dir": str(eff_state_dir),
        "mode": "dry_run" if dry else ("local_cpu" if local_cpu else "live"),
        "resume": bool(resume),
        "min_balance": eff_min_balance,
        "capacity_retries": eff_cap_retries,
        "capacity_backoff_s": eff_cap_backoff_s,
        "started_at": _utc_now(),
        "finished_at": None,
        "halted_reason": None,
        "pool_cooldowns": {},
        "jobs": records,
    }
    pending = _resolve_pending_slots(slots, records, queue_state, resume=resume, log=log)
    write_json_atomic(state_file, queue_state)

    live_mode = not dry and not local_cpu
    client = colab if colab is not None else (cli_from_env() if live_mode else None)
    eff_stop = stop_event if stop_event is not None else threading.Event()
    return _QueueContext(
        q=q,
        local_cpu=local_cpu,
        dry=dry,
        resume=resume,
        live_mode=live_mode,
        eff_out_root=eff_out_root,
        eff_state_dir=eff_state_dir,
        open_lock_path=open_lock_path,
        state_file=state_file,
        eff_min_balance=eff_min_balance,
        eff_cap_retries=eff_cap_retries,
        eff_cap_backoff_s=eff_cap_backoff_s,
        client=client,
        clock=clock,
        sleep=sleep,
        log=log,
        trace=trace,
        eff_stop=eff_stop,
        slots=slots,
        records=records,
        queue_state=queue_state,
        pending=pending,
    )


@contextlib.contextmanager
def _queue_signal_handlers(eff_stop: threading.Event) -> Iterator[dict[str, Optional[int]]]:
    sig_state: dict[str, Optional[int]] = {"signum": None}
    old_handlers: dict[Any, Any] = {}

    def _on_signal(signum: int, _frame: Any) -> None:
        if sig_state["signum"] is None:
            sig_state["signum"] = signum
        eff_stop.set()

    if threading.current_thread() is threading.main_thread():
        sigs: list[signal.Signals] = [signal.SIGINT, signal.SIGTERM]
        if hasattr(signal, "SIGHUP"):
            sigs.append(signal.SIGHUP)
        for s in sigs:
            old_handlers[s] = signal.signal(s, _on_signal)
    try:
        yield sig_state
    finally:
        for s, prev in old_handlers.items():
            signal.signal(s, prev)


def _select_next_slot(ctx: _QueueContext, sig_state: Mapping[str, Optional[int]]) -> Optional[_JobSlot]:
    """Pick the next ready slot, or wait for the soonest-expiring pool cooldown; return None on halt."""
    if ctx.eff_stop.is_set():
        ctx.queue_state["halted_reason"] = "INTERRUPTED (signal %s)" % (sig_state["signum"] or "stop_event")
        write_json_atomic(ctx.state_file, ctx.queue_state)
        return None
    now = ctx.clock()
    ready_pos: Optional[int] = None
    for pos, cand in enumerate(ctx.pending):
        pk = cand.active_pool_key(local_cpu=ctx.local_cpu)
        if ctx.pool_cooldown_until.get(pk, float("-inf")) <= now:
            ready_pos = pos
            break
    if ready_pos is None:
        ready_pos = min(
            range(len(ctx.pending)),
            key=lambda pos: ctx.pool_cooldown_until.get(
                ctx.pending[pos].active_pool_key(local_cpu=ctx.local_cpu), float("-inf"),
            ),
        )
        soonest_pk = ctx.pending[ready_pos].active_pool_key(local_cpu=ctx.local_cpu)
        wait_s = max(0.0, ctx.pool_cooldown_until.get(soonest_pk, now) - now)
        if wait_s > 0:
            ctx.log("queue: cooling down pool %s for %.1fs before retrying %s"
                    % (soonest_pk, wait_s, ctx.pending[ready_pos].job.job_id))
            try:
                if ctx.sleep is time.sleep:
                    ctx.eff_stop.wait(wait_s)
                else:
                    ctx.sleep(wait_s)
            except (RunInterrupted, KeyboardInterrupt) as exc:
                ctx.eff_stop.set()
                ctx.queue_state["halted_reason"] = "INTERRUPTED during pool cooldown (%s): %s" % (
                    soonest_pk, scrub(str(exc)) or type(exc).__name__
                )
                write_json_atomic(ctx.state_file, ctx.queue_state)
                return None
            if ctx.eff_stop.is_set():
                ctx.queue_state["halted_reason"] = "INTERRUPTED during pool cooldown (%s)" % soonest_pk
                write_json_atomic(ctx.state_file, ctx.queue_state)
                return None
    return ctx.pending.pop(ready_pos)


def _execute_slot_attempt(ctx: _QueueContext, slot: _JobSlot) -> _AttemptResult:
    """Prepare the attempt directory, mark the slot running, and invoke `launch_window`."""
    from colab_runner.launcher import launch_window

    job = slot.job
    rec = ctx.records[slot.idx]
    eff_card, eff_shape, eff_max_rate, eff_cap, eff_wall_s = slot.active_target()

    # Resume / retry attempt-safe directory preparation (open/pending markers already halted above).
    if not ctx.dry and (ctx.resume or slot.total_attempts > 0) and slot.out_dir.is_dir() and any(slot.out_dir.iterdir()):
        _archive_attempt_dir(slot.out_dir)

    slot.total_attempts += 1
    fallback_meta: Optional[dict[str, Any]] = None
    if slot.target_idx > 0:
        fallback_meta = {
            "used": True,
            "primary_card": job.card,
            "primary_shape": job.shape,
            "effective_card": eff_card,
            "effective_shape": eff_shape,
            "effective_max_rate": eff_max_rate,
            "effective_cap": eff_cap,
            "effective_wall_s": eff_wall_s,
            "reason": slot.fallback_reason,
            "comparative": False,
        }

    rec["state"] = "running"
    rec["card"] = "CPU" if ctx.local_cpu else eff_card
    rec["shape"] = None if ctx.local_cpu else eff_shape
    rec["max_rate"] = eff_max_rate
    rec["cap_ccu"] = eff_cap
    rec["wall_s"] = eff_wall_s
    write_json_atomic(ctx.state_file, ctx.queue_state)

    outcome: Optional[dict[str, Any]] = None
    err_msg: Optional[str] = None
    refused_code: Optional[str] = None
    interrupted_exc = False
    try:
        outcome = launch_window(
            job.spec_path,
            slot.out_dir,
            card=eff_card,
            shape=eff_shape,
            cap=eff_cap,
            max_rate=eff_max_rate,
            wall_s=eff_wall_s,
            extra_env=job.env,
            dry=ctx.dry,
            local_cpu=ctx.local_cpu,
            allow_sealed=job.allow_sealed,
            state_dir=ctx.eff_state_dir,
            open_lock=ctx.open_lock_path,
            purpose=job.purpose,
            line=job.line,
            min_balance=ctx.eff_min_balance,
            fallback_info=fallback_meta,
            colab=ctx.client,
            clock=ctx.clock,
            sleep=ctx.sleep,
            log=ctx.log,
            trace=ctx.trace,
            stop_event=ctx.eff_stop,
        )
    except Refused as exc:
        if exc.code == "PLATFORM_UNSUPPORTED":
            raise
        refused_code = exc.code
        err_msg = "%s: %s" % (exc.code, scrub(exc.message))
        rec["status"] = "refused"
        rec["outcome_bucket"] = classify_window_outcome({
            "status": "refused",
            "opened": False,
            "refusal": {"code": exc.code, "message": exc.message},
        })
        rec["session_stopped_confirmed"] = True
    except (RunInterrupted, KeyboardInterrupt) as exc:
        interrupted_exc = True
        ctx.eff_stop.set()
        err_msg = "%s: %s" % (type(exc).__name__, scrub(str(exc)))
        rec["status"] = "interrupted"
        rec["outcome_bucket"] = "failed-ours"
        outcome_file = slot.out_dir / "outcome.json"
        if outcome_file.is_file():
            try:
                outcome = json.loads(outcome_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                outcome = None
    except Exception as exc:  # noqa: BLE001 — isolate per-job failure into queue_state.json
        err_msg = "%s: %s" % (type(exc).__name__, scrub(str(exc)))
        outcome_file = slot.out_dir / "outcome.json"
        if outcome_file.is_file():
            try:
                outcome = json.loads(outcome_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                outcome = None
    return _AttemptResult(outcome=outcome, err_msg=err_msg, refused_code=refused_code, interrupted_exc=interrupted_exc)


def _halt_balance_below_floor(ctx: _QueueContext, slot: _JobSlot, attempt: _AttemptResult) -> None:
    _, _, eff_max_rate, _, _ = slot.active_target()
    rec = ctx.records[slot.idx]
    rec["state"] = "halted"
    rec["status"] = "refused"
    rec["outcome_bucket"] = "failed-ours"
    rec["spend_ccu"] = 0.0
    rec["session_stopped_confirmed"] = True
    rec["error"] = attempt.err_msg
    rec["attempts"].append({
        "attempt": slot.total_attempts,
        "card": rec["card"],
        "shape": rec["shape"],
        "max_rate": eff_max_rate,
        "status": "refused",
        "outcome_bucket": "failed-ours",
        "spend_ccu": 0.0,
        "error": attempt.err_msg,
        "at": _utc_now(),
    })
    ctx.queue_state["halted_reason"] = attempt.err_msg
    write_json_atomic(ctx.state_file, ctx.queue_state)


def _reconcile_stop_if_pending(
    ctx: _QueueContext, slot: _JobSlot, rec: dict[str, Any], err_msg: Optional[str],
) -> Optional[str]:
    """Attempt compensating stop + outcome reconciliation if open/pending markers remain after a live attempt."""
    from colab_runner.launcher import _load_opt_json, reconcile_stopped_outcome, verify_pending_stop

    marker, pend_path = slot.out_dir / "session_open.json", slot.out_dir / "stop_pending.json"
    if ctx.dry or not (marker.is_file() or pend_path.is_file()):
        return err_msg
    try:
        pending_json, saved_open = _load_opt_json(pend_path), _load_opt_json(marker)
        sess = json.loads((marker if marker.is_file() else pend_path).read_text(encoding="utf-8")).get("session")
        comp_client = ctx.client if ctx.client is not None else cli_from_env()
        vfn: Optional[Callable[[], bool]] = None
        if sess and pending_json is not None and pending_json.get("reason") == "tpu_open_timeout_unknown":
            def _verify_stop(
                od: Path = slot.out_dir,
                cl: Any = comp_client,
                ss: str = sess,
                pj: Any = pending_json,
                so: Optional[dict[str, Any]] = saved_open,
            ) -> bool:
                return verify_pending_stop(od, cl, ss, pj, so)

            vfn = _verify_stop
        if sess and Runner(comp_client, sess, slot.out_dir, log=ctx.log).stop_session(verify=vfn):
            reconciled = reconcile_stopped_outcome(slot.out_dir, comp_client, sess)
            if reconciled is not None:
                rec["spend_ccu"] = float(reconciled.get("spend_ccu") or rec["spend_ccu"])
                rec["session_stopped_confirmed"] = True
    except Exception as exc:  # noqa: BLE001 — record stop reconciliation error without aborting queue state write
        err_msg = err_msg or scrub(str(exc))
    return err_msg


def _record_attempt_and_check_halt(
    ctx: _QueueContext, slot: _JobSlot, attempt: _AttemptResult,
) -> tuple[dict[str, Any], Optional[str], bool]:
    """Apply attempt outcome to `rec`, reconcile pending stops, record attempt history, and check halt conditions."""
    _, _, eff_max_rate, _, _ = slot.active_target()
    rec = ctx.records[slot.idx]
    err_msg = attempt.err_msg
    outcome = attempt.outcome

    if outcome is not None:
        if ctx.dry:
            rec["state"] = "dry_ok"
            rec["status"] = "dry_run"
            rec["outcome_bucket"] = "done"
            rec["session_stopped_confirmed"] = True
        else:
            rec["state"] = "finished"
            rec["status"] = outcome.get("status")
            rec["outcome_bucket"] = outcome.get("outcome_bucket") or classify_window_outcome(outcome)
            rec["spend_ccu"] = float(outcome.get("spend_ccu") or 0.0)
            rec["session_stopped_confirmed"] = bool(outcome.get("session_stopped_confirmed"))
            if not outcome.get("session_stopped_confirmed") and outcome.get("refusal"):
                err_msg = err_msg or outcome["refusal"].get("message")
            elif outcome.get("refusal") and not err_msg:
                err_msg = "%s: %s" % (outcome["refusal"].get("code"), outcome["refusal"].get("message"))
    else:
        rec["state"] = "finished"
        if rec["status"] is None:
            rec["status"] = "error"
        if rec["outcome_bucket"] is None:
            rec["outcome_bucket"] = "failed-ours"

    err_msg = _reconcile_stop_if_pending(ctx, slot, rec, err_msg)
    attempt_rec: dict[str, Any] = {
        "attempt": slot.total_attempts,
        "card": rec["card"],
        "shape": rec["shape"],
        "max_rate": eff_max_rate,
        "status": rec["status"],
        "outcome_bucket": rec["outcome_bucket"],
        "spend_ccu": rec["spend_ccu"],
        "error": err_msg,
        "at": _utc_now(),
    }
    rec["attempts"].append(attempt_rec)

    marker, pend_path = slot.out_dir / "session_open.json", slot.out_dir / "stop_pending.json"
    if not ctx.dry and (marker.is_file() or pend_path.is_file()):
        rec["session_stopped_confirmed"] = False
        rec["error"] = err_msg or "session stop unconfirmed; halting queue"
        ctx.queue_state["halted_reason"] = "STOP_NOT_CONFIRMED on %s" % slot.job.job_id
        write_json_atomic(ctx.state_file, ctx.queue_state)
        return attempt_rec, err_msg, True

    if attempt.interrupted_exc or rec["status"] == "interrupted" or ctx.eff_stop.is_set():
        rec["state"] = "interrupted"
        rec["error"] = err_msg or "interrupted"
        ctx.queue_state["halted_reason"] = "INTERRUPTED on %s" % slot.job.job_id
        write_json_atomic(ctx.state_file, ctx.queue_state)
        return attempt_rec, err_msg, True

    return attempt_rec, err_msg, False


def _handle_capacity_refusal(
    ctx: _QueueContext,
    slot: _JobSlot,
    attempt: _AttemptResult,
    attempt_rec: dict[str, Any],
    err_msg: Optional[str],
) -> bool:
    """Apply per-pool exponential backoff and non-comparative fallback switching; return True if re-queued."""
    rec = ctx.records[slot.idx]
    eff_card, _, _, _, _ = slot.active_target()
    eff_pool = slot.active_pool_key(local_cpu=ctx.local_cpu)
    opened_flag = bool((attempt.outcome or {}).get("opened"))
    is_preopen_capacity_refusal = (
        not ctx.dry
        and not opened_flag
        and rec["outcome_bucket"] == "refused-capacity"
        and rec["session_stopped_confirmed"] is True
        and float(rec["spend_ccu"] or 0.0) == 0.0
    )

    if is_preopen_capacity_refusal:
        streak = ctx.pool_refusal_streak.get(eff_pool, 0) + 1
        ctx.pool_refusal_streak[eff_pool] = streak
        cooldown_s = ctx.eff_cap_backoff_s * (2 ** min(streak - 1, _MAX_BACKOFF_EXP))
        ctx.pool_cooldown_until[eff_pool] = ctx.clock() + cooldown_s
        ctx.queue_state["pool_cooldowns"][eff_pool] = {
            "refusal_streak": streak,
            "last_backoff_s": round(cooldown_s, 3),
            "updated_at": _utc_now(),
        }
        slot.refusals_on_target += 1

        will_retry = False
        if slot.target_idx + 1 < len(slot.targets):
            next_fb = slot.targets[slot.target_idx + 1]
            after_refusals = next_fb[3]
            if slot.refusals_on_target >= after_refusals:
                slot.fallback_reason = "refused-capacity (%d refusal(s) on %s)" % (slot.refusals_on_target, eff_card)
                slot.target_idx += 1
                slot.refusals_on_target = 0
                rec["fallback_used"] = True
                rec["fallback_reason"] = slot.fallback_reason
                ctx.log("queue: %s switching to fallback %s (%s) after %s"
                        % (slot.job.job_id, next_fb[0], next_fb[1] or "cpu", slot.fallback_reason))
                will_retry = True
            elif slot.refusals_on_target < max(1 + ctx.eff_cap_retries, after_refusals):
                will_retry = True
        elif slot.refusals_on_target <= ctx.eff_cap_retries:
            will_retry = True

        if will_retry:
            archived = _archive_attempt_dir(slot.out_dir, refusal_receipt=attempt_rec)
            attempt_rec["archived_dir"] = str(archived)
            rec["state"] = "retrying"
            rec["error"] = err_msg
            # Keep pending ordered by original job index; other ready pools run ahead while this pool cools down.
            insert_at = next((i for i, s in enumerate(ctx.pending) if s.idx > slot.idx), len(ctx.pending))
            ctx.pending.insert(insert_at, slot)
            write_json_atomic(ctx.state_file, ctx.queue_state)
            return True
    elif ctx.live_mode:
        ctx.pool_refusal_streak[eff_pool] = 0
        ctx.pool_cooldown_until.pop(eff_pool, None)

    return False


def _finalize_queue_summary(ctx: _QueueContext) -> dict[str, Any]:
    """Compute final outcome buckets, spend totals, stop confirmation, and exit code; persist `queue_state.json`."""
    counts = {b: 0 for b in OUTCOME_BUCKETS}
    for r in ctx.records:
        if r.get("outcome_bucket") in counts:
            counts[r["outcome_bucket"]] += 1
    all_stopped = all(
        r.get("session_stopped_confirmed") is not False
        and not (Path(r["out_dir"]) / "session_open.json").is_file()
        and not (Path(r["out_dir"]) / "stop_pending.json").is_file()
        for r in ctx.records
    )
    ok = (
        ctx.queue_state["halted_reason"] is None
        and all(
            (r["status"] in ("dry_run", "done") if ctx.dry else r["status"] == "done")
            and r.get("session_stopped_confirmed") is True
            for r in ctx.records
        )
    )
    ctx.queue_state["finished_at"] = _utc_now()
    ctx.queue_state["counts"] = counts
    ctx.queue_state["resumed_count"] = sum(1 for r in ctx.records if r.get("resumed"))
    ctx.queue_state["spend_ccu_total"] = round(sum(float(r.get("spend_ccu") or 0.0) for r in ctx.records), 6)
    ctx.queue_state["spend_ccu_this_run"] = round(
        sum(float(r.get("spend_ccu") or 0.0) for r in ctx.records if not r.get("resumed")), 6
    )
    ctx.queue_state["all_stopped_confirmed"] = all_stopped
    ctx.queue_state["exit_code"] = 0 if ok else 2
    write_json_atomic(ctx.state_file, ctx.queue_state)
    return ctx.queue_state


def run_queue(
    queue_path: Path | str,
    *,
    local_cpu: bool = False,
    dry: bool = False,
    resume: bool = False,
    out_root: Optional[Path | str] = None,
    state_dir: Optional[Path | str] = None,
    min_balance: Optional[float] = None,
    capacity_retries: Optional[int] = None,
    capacity_backoff_s: Optional[float] = None,
    colab: Optional[Colab] = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = lambda s: None,
    trace: Callable[[str], None] = lambda s: None,
    stop_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    """Run all jobs in `queue_path` unattended: per-card backoff, resume, balance floor, and non-comparative fallback."""
    ctx = _init_queue_context(
        queue_path,
        local_cpu=local_cpu, dry=dry, resume=resume, out_root=out_root, state_dir=state_dir,
        min_balance=min_balance, capacity_retries=capacity_retries, capacity_backoff_s=capacity_backoff_s,
        colab=colab, clock=clock, sleep=sleep, log=log, trace=trace, stop_event=stop_event,
    )

    with _queue_signal_handlers(ctx.eff_stop) as sig_state:
        while ctx.pending and ctx.queue_state["halted_reason"] is None:
            slot = _select_next_slot(ctx, sig_state)
            if slot is None:
                break

            attempt = _execute_slot_attempt(ctx, slot)
            if attempt.refused_code == "BALANCE_BELOW_FLOOR":
                _halt_balance_below_floor(ctx, slot, attempt)
                break

            attempt_rec, err_msg, halted = _record_attempt_and_check_halt(ctx, slot, attempt)
            if halted:
                break

            if _handle_capacity_refusal(ctx, slot, attempt, attempt_rec, err_msg):
                continue

            ctx.records[slot.idx]["error"] = err_msg
            write_json_atomic(ctx.state_file, ctx.queue_state)

    return _finalize_queue_summary(ctx)


__all__ = [
    "DEFAULT_CAPACITY_BACKOFF_S",
    "FallbackTarget",
    "OUTCOME_BUCKETS",
    "QueueJobSpec",
    "QueueSpec",
    "classify_window_outcome",
    "run_queue",
]
