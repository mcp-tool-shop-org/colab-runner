"""Declarative window launcher: plan (`--dry`), local CPU dry-run (`--local-cpu`), live launch, booking `outcome.json`, and `status`."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import sys
import tarfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator, Mapping, Optional, Sequence

from colab_runner.cards import (
    CARD_CHECK_FAIL_RC, TOTAL_SESSION_CEILING, CardSpec, StudyLedger, pool_key_for_card,
    pool_key_for_session_row, resolve_card, shape_row_label, validate_card_and_shape,
)
from colab_runner.colab_cli import (
    KILL_WAIT_S, TIMEOUT_RC, TPU_OPEN_TIMEOUT_S, BinaryDownloadRefused, CliResult, Colab,
    QuarantineEscape,
    _has_ctrl_or_nul,
    cli_from_env,
    default_quarantine_dir,
    parse_sessions_output,
    scrub,
    scrub_local,
)
from colab_runner.errors import GuardFailed, Refused, cap_trip_record, error_record
from colab_runner.local_colab import LocalColab
from colab_runner.manifest import DEFAULT_SEALED_HOST, StagedInputRecord, WindowSpec, render_vm_script, stage_inputs
from colab_runner.queue import classify_window_outcome
from colab_runner.runner import (
    DEFAULT_DOWNLOAD_TIMEOUT_S,
    MIN_CALL_S,
    _CELL_TRANSIENT_ENV,
    RunInterrupted,
    RunResult,
    Runner,
    _guard_call,
    require_number,
    vm_lib_source,
    write_json_atomic,
)
from colab_runner.spend import SpendGuard, neighbour_warning
from colab_runner.window_lib import launch_guards as lg

ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
DEFAULT_CLEANUP_FLOOR_S = 600.0
OPEN_LOCK_STALE_MTIME_S = 10.0
DEFAULT_TAR_TIMEOUT_S = 60.0
DEFAULT_UPLOAD_CHUNK_BYTES = 32 * 1024 * 1024
DEFAULT_DOWNLOAD_CHUNK_BYTES = 256 * 1024 * 1024
_STREAM_BUF_BYTES = 1024 * 1024
_PART_SHA_RE = re.compile(r"[0-9a-f]{64}")

_TAR_OUTPUT_CELL_SRC = """
import hashlib as _cr_hash
import posixpath as _cr_posix
import re as _cr_re
import tarfile as _cr_tar


class _CrPartWriter:
    def __init__(self, base_path, chunk_bytes):
        self.base_path = base_path
        self.chunk_bytes = max(1, int(chunk_bytes))
        self.parts = []
        self.total_size = 0
        self._fh = None
        self._path = None
        self._size = 0
        self._sha = None
        self._idx = 0
        parent = os.path.dirname(base_path) or "."
        prefix = os.path.basename(base_path)
        os.makedirs(parent, exist_ok=True)
        for fn in os.listdir(parent):
            tail = fn[len(prefix):] if fn.startswith(prefix) else ""
            if _cr_re.fullmatch(r"\\.part\\d{4}", tail):
                stale = os.path.join(parent, fn)
                if not os.path.islink(stale) and os.path.isfile(stale):
                    try:
                        os.unlink(stale)
                    except OSError:
                        pass

    def _open_next(self):
        self._close_part()
        self._path = "%s.part%04d" % (self.base_path, self._idx)
        self._idx += 1
        self._fh = open(self._path, "wb")
        self._size = 0
        self._sha = _cr_hash.sha256()

    def _close_part(self):
        if self._fh is not None:
            self._fh.close()
            self.parts.append((self._path, self._size, self._sha.hexdigest()))
            self._fh = None

    def writable(self):
        return True

    def tell(self):
        return self.total_size

    def write(self, data):
        mv = memoryview(data)
        off = 0
        n = len(mv)
        while off < n:
            if self._fh is None or self._size >= self.chunk_bytes:
                self._open_next()
            chunk = mv[off:off + (self.chunk_bytes - self._size)]
            self._fh.write(chunk)
            clen = len(chunk)
            self._sha.update(chunk)
            self._size += clen
            self.total_size += clen
            off += clen
        return n

    def close(self):
        self._close_part()


def _cr_tar_output():
    rel = os.environ.get("CR_TAR_REL", "").strip().replace("\\\\", "/")
    if not rel:
        print("CR_TAR_MISSING", flush=True)
        return
    chunk_bytes = max(1, int(os.environ.get("CR_TAR_CHUNK_BYTES", "268435456")))
    work_dir = os.path.join(CR_CONTENT, CR_JOB + "_work")
    src = None
    for base in (work_dir, CR_OUT):
        cand = os.path.join(base, rel)
        if not os.path.islink(cand) and os.path.isdir(cand):
            src = cand
            break
    if src is None:
        print("CR_TAR_MISSING", flush=True)
        return

    tar_path = os.path.join(CR_OUT, rel + ".tar")
    writer = _CrPartWriter(tar_path, chunk_bytes)
    try:
        with _cr_tar.open(fileobj=writer, mode="w:") as tf:
            for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
                rel_dir = os.path.relpath(dirpath, src)
                dir_arc = "." if rel_dir == "." else rel_dir.replace(os.sep, "/")
                keep = []
                for d in sorted(dirnames):
                    dp = os.path.join(dirpath, d)
                    if not os.path.islink(dp) and os.path.isdir(dp):
                        keep.append(d)
                        sub_arc = d if dir_arc == "." else _cr_posix.join(dir_arc, d)
                        ti = _cr_tar.TarInfo(sub_arc)
                        ti.type = _cr_tar.DIRTYPE
                        ti.mode = 0o755
                        tf.addfile(ti)
                dirnames[:] = keep
                for fn in sorted(filenames):
                    fp = os.path.join(dirpath, fn)
                    if os.path.islink(fp) or not os.path.isfile(fp):
                        continue
                    arc = fn if dir_arc == "." else _cr_posix.join(dir_arc, fn)
                    ti = _cr_tar.TarInfo(arc)
                    ti.size = os.lstat(fp).st_size
                    ti.mode = 0o644
                    with open(fp, "rb") as fh:
                        tf.addfile(ti, fh)
    finally:
        writer.close()
    print("CR_TAR_READY", flush=True)
    for p_path, p_size, p_sha in writer.parts:
        print("CR_TAR_PART %s %d %s" % (p_path, p_size, p_sha), flush=True)

_cr_tar_output()
"""


def _utc_now(dt: Optional[datetime] = None) -> str:
    return (dt or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _refuse_native_windows() -> None:
    """Refuse launch on native Windows so callers run on Linux or WSL."""
    if sys.platform == "win32":
        raise Refused("PLATFORM_UNSUPPORTED", "colab-runner runs on Linux or WSL")


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9-]+", "-", (value or "win").strip().lower()).strip("-")
    return cleaned[:24] or "win"


def default_session_name(spec: WindowSpec, card: str) -> str:
    """Build a unique Colab session name from the job, card, and a short random suffix."""
    return "cr-%s-%s-%s" % (_slug(spec.job), card.lower().replace("_", "-"), uuid.uuid4().hex[:6])


def resolve_kit_env(items: Sequence[str], environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Resolve `NAME=VALUE` or `NAME` environment declarations; refuse malformed or unset names."""
    source = os.environ if environ is None else environ
    out: dict[str, str] = {}
    for item in items:
        name, eq, value = item.partition("=")
        if not ENV_NAME_RE.fullmatch(name):
            raise Refused("ENV_INVALID", "--env needs NAME=VALUE or NAME, with NAME a variable name")
        if not eq:
            if name not in source:
                raise Refused("ENV_UNSET", "--env %s names a variable that is not set in this environment" % name)
            value = source[name]
        out[name] = value
    return out


def _refuse_reserved_env(env: Mapping[str, str]) -> None:
    """Refuse CR_RUN_ID and any CR_* variable supplied by user job.env or --env."""
    if "CR_RUN_ID" in env:
        raise Refused("RUN_ID_RESERVED", "CR_RUN_ID is reserved: omit it from job.env and --env")
    for name in env:
        if str(name).startswith("CR_"):
            raise Refused("ENV_RESERVED", "%s is reserved: omit CR_* variables from job.env and --env" % name)


def build_job_env(
    spec: WindowSpec,
    card_spec: CardSpec,
    *,
    content: str,
    local_cpu: bool = False,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build the complete job environment shared by live Colab windows and `--local-cpu` runs."""
    if extra_env:
        _refuse_reserved_env(extra_env)
    content_base = content.rstrip("/\\") or "/"
    out_dir = f"{content_base}/{spec.job}_out" if content_base != "/" else f"/{spec.job}_out"
    env: dict[str, str] = {}
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    env.update({
        "CR_CONTENT": content,
        "CR_JOB": spec.job,
        "CR_OUT_DIR": out_dir,
        "CR_CARD": card_spec.name,
        "CR_CARD_CLASS": card_spec.card_class,
        "CR_DRY_RUN": "1" if (local_cpu or card_spec.card_class == "cpu") else "0",
        "CR_PROGRESS_GLOB": spec.progress_glob or "",
        "CR_UNITS_GLOB": spec.units_glob or "",
        "CR_POLL_EVERY_S": str(spec.poll_s),
        "CR_NVIDIA_SMI": "",
        "CR_TPU_INFO": "",
        "CR_TPU_DEV_DIR": "",
    })
    return env


def _tar_timeout_s(download_parts: int) -> float:
    return DEFAULT_TAR_TIMEOUT_S * max(1, int(download_parts))


def cleanup_outputs_bound_s(
    spec: WindowSpec,
    card_spec: CardSpec,
    *,
    download_timeout_s: float = DEFAULT_DOWNLOAD_TIMEOUT_S,
) -> float:
    """Worst-case seconds for `vm_card.json` plus salvage (or collect) downloads including directory tars, parts, and kills."""
    parts = max(1, int(spec.download_parts))
    one_dl_s = float(download_timeout_s) + 2.0 * KILL_WAIT_S
    tar_exec_s = _tar_timeout_s(parts) + 2.0 * KILL_WAIT_S
    per_output_s = float(2 + parts) * one_dl_s + tar_exec_s
    vm_card_s = one_dl_s
    salvage_s = vm_card_s + len(spec.salvage_outputs) * per_output_s
    collect_s = vm_card_s + len(spec.collect_outputs) * per_output_s
    return max(salvage_s, collect_s)


def default_cleanup_bound_s(
    resident: bool,
    runner_cls: type[Runner] = Runner,
    *,
    outputs_bound_s: float = 0.0,
) -> float:
    """Compute a safe default `--cleanup-bound-s` clearing `Runner.own_cleanup_bound_s` plus declared outputs."""
    probe = runner_cls(Colab(), "probe", Path.cwd() / "probe_out")
    return max(DEFAULT_CLEANUP_FLOOR_S, probe.own_cleanup_bound_s(resident) + max(0.0, float(outputs_bound_s)))


def open_phase_bound_s(
    card_spec: CardSpec,
    *,
    local_cpu: bool = False,
    shape_attempts: int = 3,
    sessions_timeout_s: float = 30.0,
    post_open_polls: int = 6,
    usage_timeout_s: float = 60.0,
    rate_poll_interval_s: float = 5.0,
    upload_timeout_s: float = 120.0,
    upload_count: int = 2,
) -> float:
    """Worst-case seconds after `colab new` succeeds until `Runner.run` starts polling."""
    uploads_bound = max(1, int(upload_count)) * (float(upload_timeout_s) + 2.0 * KILL_WAIT_S)
    if local_cpu or card_spec.card_class == "cpu":
        return uploads_bound
    shape_pauses = sum(2.0 * i for i in range(1, max(1, int(shape_attempts))))
    shape_bound = int(shape_attempts) * (float(sessions_timeout_s) + 2.0 * KILL_WAIT_S) + shape_pauses
    rate_pauses = max(0, int(post_open_polls) - 1) * float(rate_poll_interval_s)
    rate_bound = int(post_open_polls) * (float(usage_timeout_s) + 2.0 * KILL_WAIT_S) + rate_pauses
    return shape_bound + rate_bound + uploads_bound


def compute_launch_budget(
    guard: SpendGuard,
    open_bound_s: float,
    *,
    outputs_bound_s: float = 0.0,
) -> dict[str, Any]:
    """Combine `SpendGuard.budget()` with open-phase and cleanup-outputs bounds (`cap` counts from before `colab new`)."""
    base = dict(guard.budget())
    priced_rate = float(base["priced_rate"])
    open_units = round((max(0.0, float(open_bound_s)) / 3600.0) * priced_rate, 6)
    wc_cap = round(float(base["worst_case_cap_path"]), 6)
    base["cleanup_outputs_bound_s"] = round(max(0.0, float(outputs_bound_s)), 2)
    base["open_phase_bound_s"] = round(float(open_bound_s), 2)
    base["open_phase_bound_units"] = open_units
    base["death_time_max_s"] = None
    base["worst_case_cap_path"] = wc_cap
    base["worst_case_launcher_death_path"] = "unbounded until stop --out-dir"
    base["worst_case_total_spend"] = wc_cap
    base["worst_case_total_spend_units"] = wc_cap
    base["assumptions"] = {
        "cap_path": (
            "live launcher stays alive, counts elapsed from before colab new, clamps open and run calls to "
            "remaining cap, and runs bounded colab stop"
        ),
        "launcher_death_path": "unbounded until stop --out-dir (launch starts no background watcher)",
    }
    return base


def _cap_eq_tag(val: float, cap_v: float, label: str = "cap") -> str:
    return f" (= {label} {cap_v})" if abs(float(val) - float(cap_v)) < 1e-6 else ""


def format_launch_budget(rec: dict[str, Any]) -> str:
    """Format honest dry-run budget lines (`worst_case_total_spend <= cap`, unbounded death path)."""
    assumptions = rec.get("assumptions") or {}
    cap_v = float(rec["cap"])
    lines = [
        f"formula: {rec['formula']}",
        f"cap: {rec['cap']}",
        f"margin: {rec['margin']}",
        f"cleanup_bound_s: {rec['cleanup_bound_s']}",
        f"cleanup_outputs_bound_s: {rec.get('cleanup_outputs_bound_s', 0.0)}",
        f"open_phase_bound_s: {rec['open_phase_bound_s']}",
        f"priced_rate: {rec['priced_rate']}/h",
        f"max_rate: {rec['max_rate']}/h",
        f"reserve (cleanup_reserve): {rec['cleanup_reserve_units']} ({rec['cleanup_bound_s']} / 3600 * {rec['priced_rate']})",
        f"open_phase_bound_units: {rec['open_phase_bound_units']} ({rec['open_phase_bound_s']} / 3600 * {rec['priced_rate']})",
        f"effective_trip: {rec['effective_trip_units']} ({rec['cap']} - {rec['margin']} - {rec['cleanup_reserve_units']})",
        f"runtime_to_trip (priced_rate {rec['priced_rate']}/h): {rec['runtime_at_priced_rate_s']} s",
        f"runtime_to_trip (--max-rate {rec['max_rate']}/h): {rec['runtime_at_max_rate_s']} s",
        (
            f"worst_case_cap_path: {rec['worst_case_cap_path']}"
            f" (effective_trip {rec['effective_trip_units']} + margin {rec['margin']} + "
            f"cleanup_reserve {rec['cleanup_reserve_units']}"
            f"{_cap_eq_tag(rec['worst_case_cap_path'], cap_v)})"
        ),
        f"worst_case_launcher_death_path: {rec['worst_case_launcher_death_path']}",
        (
            f"worst_case_total_spend: {rec['worst_case_total_spend']}"
            f" (live cap_path {rec['worst_case_cap_path']}{_cap_eq_tag(rec['worst_case_total_spend'], cap_v)}; "
            f"launcher death is unbounded until stop --out-dir)"
        ),
        (
            f"assumptions: cap_path assumes {assumptions.get('cap_path', '')}; "
            f"launcher_death_path: {assumptions.get('launcher_death_path', '')}"
        ),
        json.dumps(rec),
    ]
    return "\n".join(lines)


def _check_empty_out_dir(out_dir: Path) -> Path:
    default_quarantine_dir(out_dir)  # validates non-root resolved path -> OUT_DIR_INVALID
    try:
        if out_dir.exists() and not out_dir.is_dir():
            raise Refused("OUT_DIR_INVALID", "%s exists and is not a directory" % out_dir)
        if out_dir.exists() and any(out_dir.iterdir()):
            raise Refused("OUT_DIR_NOT_EMPTY", "%s already exists and is not an empty directory" % out_dir)
    except OSError as exc:
        raise Refused("OUT_DIR_INVALID", "%s cannot be inspected (%s: %s)" % (out_dir, type(exc).__name__, exc)) from None
    return out_dir


def _default_user_state_dir() -> Path:
    """Return a persistent per-user state directory outside the system temp directory."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "colab-runner"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "colab-runner"
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "colab-runner"


def _state_paths(
    state_dir: Optional[Path | str],
    study_ledger: Optional[Path | str],
    *,
    live: bool,
) -> tuple[Optional[Path], Optional[Path]]:
    raw_state = state_dir or os.environ.get("COLAB_RUNNER_STATE_DIR")
    if not raw_state and live:
        s_dir: Optional[Path] = _default_user_state_dir()
    else:
        s_dir = Path(raw_state).expanduser() if raw_state else None
    l_file = Path(study_ledger).expanduser() if study_ledger else (s_dir / "study_ledger.json" if s_dir is not None else None)
    return s_dir, l_file


def _default_open_lock_path(open_lock: Optional[Path | str]) -> Path:
    if open_lock:
        return Path(open_lock).expanduser()  # records store home paths as ~
    env_lock = os.environ.get("COLAB_RUNNER_OPEN_LOCK", "").strip()
    if env_lock:
        return Path(env_lock).expanduser()
    return _default_user_state_dir() / "open.lock"


def _pid_alive(pid: int) -> bool:
    """Return True if process `pid` appears alive on this OS (never treats zombie on POSIX as alive)."""
    if pid <= 0:
        return False
    if os.name == "posix":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        try:
            stat_txt = Path("/proc/%d/stat" % pid).read_text(encoding="utf-8", errors="replace")
            return stat_txt.rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:
            return True
    else:  # pragma: no cover - Windows Win32 API; CI runs Linux
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        windll = getattr(ctypes, "windll", None)
        assert windll is not None
        k32 = windll.kernel32
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return k32.GetLastError() == 5  # ACCESS_DENIED -> exists
        try:
            code = ctypes.c_ulong()
            if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True
        finally:
            k32.CloseHandle(handle)


def _read_owner_bytes(dir_path: Path) -> Optional[bytes]:
    """Read `dir_path/owner.json` raw bytes, `b\"\"` if absent, or `None` on I/O error."""
    try:
        return (dir_path / "owner.json").read_bytes()
    except FileNotFoundError:
        return b""
    except OSError:
        return None


def _check_lock_dir_stale(dir_path: Path, *, pid_alive: Callable[[int], bool]) -> tuple[bool, Optional[bytes]]:
    """Check if `dir_path` belongs to a dead PID (or is an old ownerless dir) and return its owner bytes."""
    raw = _read_owner_bytes(dir_path)
    if raw:
        try:
            info = json.loads(raw.decode("utf-8"))
            pid = info.get("pid") if isinstance(info, dict) else None
            if isinstance(pid, int) and not pid_alive(pid):
                return True, raw
        except (UnicodeDecodeError, ValueError):
            pass
        return False, None
    if raw == b"" and dir_path.exists():
        try:
            if (time.time() - dir_path.stat().st_mtime) > OPEN_LOCK_STALE_MTIME_S:
                return True, b""
        except OSError:
            return False, None
    return False, None


def _is_lock_dir_stale(dir_path: Path, *, pid_alive: Callable[[int], bool]) -> bool:
    """Return True when a lock or reclaim directory belongs to a dead PID (or is an old ownerless dir)."""
    return _check_lock_dir_stale(dir_path, pid_alive=pid_alive)[0]


def _claim_reclaim_guard(reclaim_guard: Path) -> bool:
    """Build `reclaim_guard` via a prep directory holding `owner.json`, then rename into place."""
    if reclaim_guard.exists():
        return False
    prep_dir = reclaim_guard.with_name(
        "%s.prep-%d-%s" % (reclaim_guard.name, os.getpid(), uuid.uuid4().hex[:8])
    )
    try:
        prep_dir.mkdir(parents=False)
        write_json_atomic(
            prep_dir / "owner.json",
            {"pid": os.getpid(), "at": _utc_now(), "nonce": uuid.uuid4().hex[:12]},
        )
        if reclaim_guard.exists():
            shutil.rmtree(prep_dir, ignore_errors=True)
            return False
        os.rename(prep_dir, reclaim_guard)
        return True
    except OSError:
        shutil.rmtree(prep_dir, ignore_errors=True)
        return False


def _try_acquire_reclaim_guard(reclaim_guard: Path, *, pid_alive: Callable[[int], bool]) -> bool:
    """Atomically claim `reclaim_guard` with `owner.json` (PID + time + nonce), reclaiming only matching stale dirs."""
    if _claim_reclaim_guard(reclaim_guard):
        return True
    stale, expected_bytes = _check_lock_dir_stale(reclaim_guard, pid_alive=pid_alive)
    if not stale:
        return False
    stale_guard = reclaim_guard.with_name(
        "%s.stale-%d-%s" % (reclaim_guard.name, os.getpid(), uuid.uuid4().hex[:8])
    )
    try:
        os.rename(reclaim_guard, stale_guard)
    except OSError:
        return False
    moved_bytes = _read_owner_bytes(stale_guard)
    still_stale = moved_bytes == expected_bytes
    if still_stale and expected_bytes == b"":
        try:
            still_stale = (time.time() - stale_guard.stat().st_mtime) > OPEN_LOCK_STALE_MTIME_S
        except OSError:
            still_stale = False
    if not still_stale:
        try:
            if not reclaim_guard.exists():
                os.rename(stale_guard, reclaim_guard)
                return False
        except OSError:
            pass
        shutil.rmtree(stale_guard, ignore_errors=True)
        return False
    shutil.rmtree(stale_guard, ignore_errors=True)
    return _claim_reclaim_guard(reclaim_guard)


@contextlib.contextmanager
def _acquire_dir_lock(
    lock_dir: Path,
    *,
    timeout_s: float = 1200.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    pid_alive: Callable[[int], bool] = _pid_alive,
):
    """Cross-process directory lock with dead-PID stale-lock and crashed-reclaimer recovery."""
    owner_file = lock_dir / "owner.json"
    deadline = clock() + max(0.0, float(timeout_s))
    while True:
        try:
            lock_dir.mkdir(parents=False)
            write_json_atomic(owner_file, {"pid": os.getpid(), "at": _utc_now()})
            break
        except FileExistsError:
            if _is_lock_dir_stale(lock_dir, pid_alive=pid_alive):
                reclaim_guard = lock_dir.with_suffix(".reclaim")
                if _try_acquire_reclaim_guard(reclaim_guard, pid_alive=pid_alive):
                    reclaim_dir = lock_dir.with_name(
                        "%s.stale-%d-%s" % (lock_dir.name, os.getpid(), uuid.uuid4().hex[:8])
                    )
                    try:
                        if _is_lock_dir_stale(lock_dir, pid_alive=pid_alive):
                            try:
                                os.rename(lock_dir, reclaim_dir)
                                lock_dir.mkdir(parents=False)
                                write_json_atomic(owner_file, {"pid": os.getpid(), "at": _utc_now()})
                                break
                            except OSError:
                                pass
                    finally:
                        shutil.rmtree(reclaim_dir, ignore_errors=True)
                        shutil.rmtree(reclaim_guard, ignore_errors=True)
            if clock() >= deadline:
                raise Refused(
                    "OPEN_LOCK_TIMEOUT",
                    "could not acquire open lock %s within %.0fs" % (lock_dir, timeout_s),
                ) from None
            sleep(min(0.1, max(0.0, deadline - clock())))
    try:
        yield
    finally:
        shutil.rmtree(lock_dir, ignore_errors=True)


@contextlib.contextmanager
def _open_lock(
    lock_file: Path,
    *,
    timeout_s: float = 1200.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
):
    """Cross-process lock serializing pool check, usage attribution, study lock, `colab new`, shape check, and rate."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        import fcntl

        with lock_file.open("a+", encoding="utf-8") as fh:
            deadline = clock() + max(0.0, float(timeout_s))
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if clock() >= deadline:
                        raise Refused(
                            "OPEN_LOCK_TIMEOUT",
                            "could not acquire open lock %s within %.0fs" % (lock_file, timeout_s),
                        ) from None
                    sleep(min(0.1, max(0.0, deadline - clock())))
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    else:  # pragma: no cover - Windows directory lock with PID stale recovery; tested via _acquire_dir_lock
        with _acquire_dir_lock(lock_file.with_suffix(".lockdir"), timeout_s=timeout_s, clock=clock, sleep=sleep):
            yield


class _OpenInterrupted(BaseException):
    """Signal received between `colab new` and `Runner.run` handoff so cleanup stops and books spend first."""

    def __init__(self, signum: int):
        super().__init__("signal %d" % signum)
        self.signum = signum


@contextlib.contextmanager
def _open_phase_signals():
    """Keep signal handlers armed until Runner._arm_signals takes over, deferring hits during cleanup."""
    sig_state: dict[str, Any] = {"cleaning": False, "deferred": []}
    if threading.current_thread() is not threading.main_thread():
        yield sig_state
        return
    sigs: list[signal.Signals] = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        sigs.append(signal.SIGHUP)
    old: dict[Any, Any] = {}

    def _handler(signum, frame):
        if sig_state["cleaning"]:
            sig_state["deferred"].append(signum)
            return
        raise _OpenInterrupted(signum)

    for s in sigs:
        old[s] = signal.signal(s, _handler)
    exc_in_flight = False
    try:
        yield sig_state
    except BaseException:
        exc_in_flight = True
        raise
    finally:
        for s, prev in old.items():
            signal.signal(s, prev)
        if not exc_in_flight and sig_state["deferred"]:
            raise RunInterrupted(sig_state["deferred"][0])


def _apply_overrides(
    spec: WindowSpec,
    *,
    card: Optional[str] = None,
    shape: Optional[str] = None,
    cap: Optional[float] = None,
    max_rate: Optional[float] = None,
    wall_s: Optional[float] = None,
    cleanup_bound_s: Optional[float] = None,
    margin: Optional[float] = None,
    resident: Optional[bool] = None,
    local_cpu: bool = False,
    runner_cls: type[Runner] = Runner,
    log: Callable[[str], None] = lambda s: None,
) -> tuple[CardSpec, Optional[str], float, float, float, float, float, bool]:
    eff_card_name = "CPU" if local_cpu else (card or spec.card)
    if local_cpu:
        eff_shape_in = None
    elif card is not None and card.strip().upper() == "CPU":
        eff_shape_in = None
    else:
        eff_shape_in = shape if shape is not None else spec.shape

    card_spec, clean_shape = validate_card_and_shape(eff_card_name, eff_shape_in)

    eff_max_rate = (card_spec.default_rate if (local_cpu and max_rate is None and card_spec.default_rate is not None)
                    else (max_rate if max_rate is not None else spec.max_rate))
    if eff_max_rate is None:
        eff_max_rate = card_spec.default_rate
    require_number("MAX_RATE_INVALID", "max_rate", eff_max_rate)
    if eff_max_rate is None:
        raise Refused("MAX_RATE_INVALID", "max_rate must be a finite number > 0 (got None)")
    if float(eff_max_rate) < card_spec.min_rate:
        log("rate note (not a refusal): max_rate %g/h is below %s catalog floor %g/h"
            % (float(eff_max_rate), card_spec.name, card_spec.min_rate))

    eff_cap = cap if cap is not None else spec.cap
    require_number("CAP_INVALID", "cap", eff_cap)

    eff_wall_s = wall_s if wall_s is not None else spec.wall_s
    require_number("WALL_INVALID", "wall_s", eff_wall_s)

    eff_margin = margin if margin is not None else spec.margin
    require_number("MARGIN_INVALID", "margin", eff_margin, inclusive=True)

    eff_resident = spec.resident if resident is None else bool(resident)
    if cleanup_bound_s is not None:
        eff_cleanup = cleanup_bound_s
    elif spec.cleanup_bound_s is not None:
        eff_cleanup = spec.cleanup_bound_s
    else:
        probe = runner_cls(Colab(), "probe", Path.cwd() / "probe_out")
        outputs_bound_s = cleanup_outputs_bound_s(spec, card_spec, download_timeout_s=probe.download_timeout_s)
        eff_cleanup = default_cleanup_bound_s(eff_resident, runner_cls, outputs_bound_s=outputs_bound_s)
    require_number("CLEANUP_BOUND_INVALID", "cleanup_bound_s", eff_cleanup, inclusive=True)

    return (
        card_spec, clean_shape, float(eff_max_rate), float(eff_cap), float(eff_wall_s),
        float(eff_margin), float(eff_cleanup), eff_resident,
    )


def _base_outcome(
    *,
    window_id: str,
    session: str,
    spec: WindowSpec,
    card_spec: CardSpec,
    shape: Optional[str],
    mode: str,
    cap_ccu: float,
    margin_ccu: float,
    cleanup_bound_s: float,
    max_rate: float,
    staged: Sequence[StagedInputRecord],
    sealed: Optional[dict[str, Any]],
    purpose: str = "",
    line: str = "",
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "window_id": window_id,
        "session": session,
        "project": {
            "repo": spec.repo,
            "study": spec.study,
            "job": spec.job,
            "description": spec.description,
            "purpose": purpose,
            "line": line,
        },
        "purpose": purpose,
        "line": line,
        "card": card_spec.name,
        "card_class": card_spec.card_class,
        "shape": shape,
        "mode": mode,
        "status": "unknown",
        "outcome_bucket": None,
        "exit_code": 2,
        "run_rc": None,
        "opened": False,
        "opened_at": None,
        "closed_at": None,
        "elapsed_s": 0.0,
        "cap_ccu": cap_ccu,
        "margin_ccu": margin_ccu,
        "cleanup_bound_s": cleanup_bound_s,
        "max_rate": max_rate,
        "priced_rate": max_rate,
        "window_rate_stable": None,
        "spend_basis": "not_opened",
        "spend_ccu": 0.0,
        "account_balance": {"start": None, "end": None, "drop": None, "used_for_pricing": False},
        "session_stopped_confirmed": False,
        "session_gone_confirmed": None,
        "refusal": None,
        "cap_trip": None,
        "input_files": [asdict(item) for item in staged],
        "sealed": sealed,
        "collected_outputs": [],
        "salvaged_outputs": [],
        "missing_outputs": [],
        "output_errors": {},
        "quarantined": [],
    }


def _extract_dir_tar(
    tmp_tar: Path,
    stage_root: Path,
    rel: str,
    local: Path,
    runner: Runner,
    *,
    bucket: str = "collected",
) -> Optional[str]:
    """Safely extract `tmp_tar` into `stage_root/bucket/rel` (`filter='data'`), scrub files individually, then move."""
    if not tmp_tar.is_file():
        code = "OUTPUT_TAR_CORRUPT"
        return code
    stage_rel = stage_root / bucket / rel
    stage_rel.mkdir(parents=True, exist_ok=True)
    try:
        try:
            with tarfile.open(tmp_tar, "r:") as tf:
                tf.extractall(path=stage_rel, filter="data")
        except tarfile.FilterError as exc:
            runner.log("directory output %s refused by tar filter: %s" % (rel, exc))
            code = "OUTPUT_TAR_UNSAFE"
            return code
        except (tarfile.TarError, OSError, EOFError) as exc:
            runner.log("directory output %s tar unreadable: %s" % (rel, exc))
            code = "OUTPUT_TAR_CORRUPT"
            return code
    finally:
        tmp_tar.unlink(missing_ok=True)
    with runner._bind_quarantine():
        try:
            scrub_local(
                stage_rel, quarantine_dir=runner.quarantine_dir, base_dir=stage_root,
                log=runner.log, on_quarantine=runner._record_quarantine,
            )
        except (BinaryDownloadRefused, QuarantineEscape) as exc:
            if runner._download_refusal is None:
                runner._download_refusal = exc
            return exc.code
        except OSError as exc:
            runner.log("directory output %r scrub failed: %s: %s" % (rel, type(exc).__name__, exc))
            code = "OUTPUT_SCRUB_FAILED"
            return code
    if local.is_dir():
        shutil.rmtree(local)
    elif local.exists():
        local.unlink()
    local.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(stage_rel), str(local))
    return None


def _unlink_partial_file(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)


_TAR_PART_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.tar\.part\d{4}$")
_TAR_PART_REL_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_TAR_SHELL_META_CHARS = frozenset(";|&$`<>'\"")


def _is_safe_tar_part_path(path: str, expected_dir: Optional[str] = None) -> bool:
    if not path or path != path.strip() or path.startswith("-"):
        return False
    if _has_ctrl_or_nul(path):
        return False
    norm = path.replace("\\", "/")
    if expected_dir is not None:
        base = expected_dir.replace("\\", "/").rstrip("/")
        if not base:
            return False
        prefix = base + "/"
        cmp_norm = norm.lower() if os.name == "nt" else norm
        cmp_prefix = prefix.lower() if os.name == "nt" else prefix
        if not cmp_norm.startswith(cmp_prefix):
            return False
        tail = norm[len(prefix):]
        if not tail or tail.startswith("/") or tail.endswith("/"):
            return False
        if any(ch in _TAR_SHELL_META_CHARS or ch.isspace() for ch in tail):
            return False
        segs = tail.split("/")
        if any(seg in ("", ".", "..") or seg.startswith("-") for seg in segs):
            return False
        if not all(_TAR_PART_REL_SEG_RE.fullmatch(seg) for seg in segs[:-1]):
            return False
        return _TAR_PART_NAME_RE.fullmatch(segs[-1]) is not None
    if any(ch in _TAR_SHELL_META_CHARS or ch.isspace() for ch in norm):
        return False
    if norm.endswith("/") or "//" in norm:
        return False
    segs = norm.split("/")
    if segs[0] == "":
        segs = segs[1:]
    elif len(segs[0]) == 2 and segs[0][1] == ":" and segs[0][0].isalpha():
        segs = segs[1:]
    if not segs:
        return False
    if any(seg in ("", ".", "..") or seg.startswith("-") for seg in segs):
        return False
    return _TAR_PART_NAME_RE.fullmatch(segs[-1]) is not None


def _parse_tar_parts(out_text: str, *, expected_dir: Optional[str] = None) -> Optional[list[tuple[str, int, str]]]:
    parts: list[tuple[str, int, str]] = []
    for ln in (out_text or "").splitlines():
        if not ln.startswith("CR_TAR_PART "):
            continue
        fields = ln[len("CR_TAR_PART "):].rsplit(" ", 2)
        if len(fields) != 3 or not fields[0] or not fields[1].isdigit() or not _PART_SHA_RE.fullmatch(fields[2]):
            return None
        if not _is_safe_tar_part_path(fields[0], expected_dir=expected_dir):
            return None
        parts.append((fields[0], int(fields[1]), fields[2]))
    return parts or None


def _assemble_tar_parts(
    runner: Runner,
    parts: Sequence[tuple[str, int, str]],
    stage_root: Path,
    rel: str,
    assembled: Path,
    next_timeout: Optional[Callable[[], Optional[float]]],
    *,
    expected_dir: Optional[str] = None,
) -> tuple[Optional[str], bool]:
    part_local = stage_root / "part.bin"
    with assembled.open("wb") as out_fh:
        for p_path, p_size, p_sha in parts:
            if not _is_safe_tar_part_path(p_path, expected_dir=expected_dir):
                runner.log("output %s rejected unsafe part path %r" % (rel, p_path))
                return "OUTPUT_TAR_CORRUPT", True
            dl_t = runner.download_timeout_s if next_timeout is None else next_timeout()
            if dl_t is None:
                return None, False
            dl_part = runner._clean(runner.colab.download_unscrubbed(runner.session, p_path, str(part_local), dl_t))
            if not dl_part.ok or not part_local.is_file():
                _unlink_partial_file(part_local)
                code = "OUTPUT_DOWNLOAD_FAILED"
                return code, True
            with part_local.open("rb") as in_fh:
                got_size = part_local.stat().st_size
                got_sha = hashlib.file_digest(in_fh, "sha256").hexdigest()
                if (got_size, got_sha) != (p_size, p_sha):
                    runner.log("output %s part %s checksum mismatch" % (rel, p_path))
                    code = "OUTPUT_TAR_CORRUPT"
                    return code, True
                in_fh.seek(0)
                shutil.copyfileobj(in_fh, out_fh, _STREAM_BUF_BYTES)
            _unlink_partial_file(part_local)
    return "", True


def _download_declared_outputs(
    runner: Runner,
    paths: Sequence[str],
    dest_dir: Path,
    *,
    content: str,
    job: str,
    next_timeout: Optional[Callable[[], Optional[float]]] = None,
    next_exec_timeout: Optional[Callable[[], Optional[float]]] = None,
    output_errors: Optional[dict[str, str]] = None,
    download_parts: int = 1,
    chunk_bytes: Optional[int] = None,
    transferred_out: Optional[list[str]] = None,
) -> tuple[list[str], bool]:
    transferred = transferred_out if transferred_out is not None else []
    completed = True
    eff_chunk = DEFAULT_DOWNLOAD_CHUNK_BYTES if chunk_bytes is None else chunk_bytes
    base = content.rstrip("/\\") or "/"
    work_prefix = "%s/%s_work" % (base, job)
    out_prefix = "%s/%s_out" % (base, job)
    max_parts = max(1, int(download_parts))
    tar_timeout = _tar_timeout_s(max_parts)
    stage_parent = dest_dir.resolve().parent
    for rel in paths:
        local = dest_dir / rel
        try:
            local.parent.mkdir(parents=True, exist_ok=True)
            dl_t = runner.download_timeout_s if next_timeout is None else next_timeout()
            if dl_t is None:
                completed = False
                break
            res = runner.download("%s/%s" % (work_prefix, rel), local, timeout=dl_t)
            if not res.ok:
                _unlink_partial_file(local)
                dl_t2 = runner.download_timeout_s if next_timeout is None else next_timeout()
                if dl_t2 is None:
                    completed = False
                    break
                res = runner.download("%s/%s" % (out_prefix, rel), local, timeout=dl_t2)
            if res.ok and local.is_file():
                transferred.append(rel)
                continue
            _unlink_partial_file(local)

            exec_t = tar_timeout if next_exec_timeout is None else next_exec_timeout()
            if exec_t is None:
                completed = False
                break
            tar_res = runner._clean(runner.colab.exec_cell(
                runner.session, vm_lib_source() + "\n" + _TAR_OUTPUT_CELL_SRC,
                runner._env({"CR_TAR_REL": rel, "CR_TAR_CHUNK_BYTES": str(int(eff_chunk))}), exec_t,
            ))
            if not (tar_res.ok and "CR_TAR_READY" in tar_res.out):
                continue
            expected_out_dir = "/%s_out" % job if base == "/" else out_prefix
            parts = _parse_tar_parts(tar_res.out, expected_dir=expected_out_dir)
            if parts is None:
                code = "OUTPUT_TAR_CORRUPT"
                if output_errors is not None:
                    output_errors[rel] = code
                continue
            if len(parts) > max_parts:
                runner.log("output %s requires %d parts (download_parts=%d)" % (rel, len(parts), max_parts))
                code = "OUTPUT_PARTS_EXCEEDED"
                if output_errors is not None:
                    output_errors[rel] = code
                continue

            stage_parent.mkdir(parents=True, exist_ok=True)
            stage_root = stage_parent / (".%s.stage-%s" % (dest_dir.name, uuid.uuid4().hex[:8]))
            stage_root.mkdir(mode=0o700, parents=False)
            try:
                assembled = stage_root / "archive.tar"
                status, ok_budget = _assemble_tar_parts(
                    runner, parts, stage_root, rel, assembled, next_timeout, expected_dir=expected_out_dir,
                )
                if not ok_budget:
                    completed = False
                    break
                if status != "":
                    if status and output_errors is not None:
                        output_errors[rel] = status
                    continue
                err_code = _extract_dir_tar(assembled, stage_root, rel, local, runner, bucket=dest_dir.name)
                if err_code is None:
                    transferred.append(rel)
                elif output_errors is not None:
                    output_errors[rel] = err_code
            finally:
                shutil.rmtree(stage_root, ignore_errors=True)
        except (BinaryDownloadRefused, QuarantineEscape) as exc:
            _unlink_partial_file(local)
            if runner._download_refusal is None:
                runner._download_refusal = exc
            if output_errors is not None:
                output_errors[rel] = exc.code
        except OSError as exc:
            _unlink_partial_file(local)
            runner.log("output %r failed: %s: %s" % (rel, type(exc).__name__, exc))
            if output_errors is not None:
                code = "OUTPUT_DOWNLOAD_FAILED"
                output_errors[rel] = code
    return transferred, completed


def _card_mismatch_seen(out_dir: Path, job: str) -> bool:
    for p in (out_dir / ("%s.run.out" % job), out_dir / "collected" / "setup.log", out_dir / "salvage" / "setup.log"):
        if p.is_file() and "CR_CARD_MISMATCH:" in p.read_text(encoding="utf-8", errors="replace"):
            return True
    for p in (out_dir / "vm_card.json", out_dir / "salvage" / "vm_card.json", out_dir / "collected" / "vm_card.json"):
        if p.is_file() and '"ok": false' in p.read_text(encoding="utf-8", errors="replace").lower():
            return True
    return False


def _book_spend(
    outcome: dict[str, Any],
    *,
    card_spec: CardSpec,
    guard: SpendGuard,
    elapsed_s: float,
    bal_end: Optional[float],
) -> None:
    priced = round(float(guard.priced_rate()), 6)
    stable = guard.state.get("best_stable")
    outcome["priced_rate"] = priced
    outcome["window_rate_stable"] = stable
    outcome["elapsed_s"] = round(max(0.0, float(elapsed_s)), 3)
    if not outcome.get("opened"):
        outcome["spend_basis"] = "not_opened"
        outcome["spend_ccu"] = 0.0
    else:
        if card_spec.card_class == "cpu":
            outcome["spend_basis"] = "cpu_configured_rate_x_elapsed"
        elif stable is not None:
            outcome["spend_basis"] = "window_rate_x_elapsed"
        else:
            outcome["spend_basis"] = "max_rate_x_elapsed_no_stable_rate"
        outcome["spend_ccu"] = round((priced * max(0.0, float(elapsed_s))) / 3600.0, 6)
    bal_start = outcome["account_balance"].get("start")
    drop = round(bal_start - bal_end, 6) if (bal_start is not None and bal_end is not None) else None
    outcome["account_balance"] = {"start": bal_start, "end": bal_end, "drop": drop, "used_for_pricing": False}


def _pool_check(
    rows: Sequence[Mapping[str, Optional[str]]],
    *,
    session: str,
    card_spec: CardSpec,
    shape: Optional[str],
) -> None:
    if any(r.get("session") == session for r in rows):
        raise Refused("SESSION_ALREADY_OPEN", "Colab session %r is already active" % session)
    if len(rows) >= TOTAL_SESSION_CEILING:
        raise Refused(
            "POOL_CEILING_REACHED",
            "account has %d active sessions (ceiling %d)" % (len(rows), TOTAL_SESSION_CEILING),
        )
    want_key = pool_key_for_card(card_spec, shape)
    same_card = sum(1 for r in rows if pool_key_for_session_row(r) == want_key)
    if card_spec.pool_ceiling and same_card >= card_spec.pool_ceiling:
        raise Refused(
            "POOL_CEILING_REACHED",
            "account already has %d active %s sessions (pool ceiling %d)"
            % (same_card, want_key, card_spec.pool_ceiling),
        )


def _read_sessions_strict(client: Colab) -> list[dict[str, Optional[str]]]:
    sess_res = client.sessions()
    if not sess_res.ok:
        msg = scrub((sess_res.err or sess_res.out or "rc=%s" % sess_res.rc).strip())
        raise Refused("SESSIONS_READ_FAILED", "could not read active `colab sessions` before open: %s" % msg)
    text = (sess_res.out or "").strip()
    if not text or "no active sessions" in text.lower():
        return []
    rows = parse_sessions_output(text)
    if not rows or any(not r.get("hardware") for r in rows):
        raise Refused("SESSIONS_READ_FAILED", "could not parse `colab sessions` rows reliably")
    return rows


def _read_pre_open_usage(
    colab: Colab,
    *,
    card_spec: CardSpec,
    log: Callable[[str], None] = lambda s: None,
) -> tuple[Optional[float], Optional[int], Optional[float]]:
    res = colab.usage()
    if not res.ok:
        log("pre-open `colab usage` failed (rc=%s); proceeding without pre-open baseline" % res.rc)
        return None, None, None
    try:
        parsed = lg.parse_usage_text(res.out, "cpu" if card_spec.card_class == "cpu" else "gpu",
                                     usage_rc=res.rc, session_opened=False)
    except lg.RateUnread as exc:
        parsed = dict(exc.partial, ok=True, error=None)
    if not parsed.get("ok"):
        log("pre-open `colab usage` unreadable (%s); proceeding without pre-open baseline"
            % (parsed.get("error") or "parse failed"))
        return None, None, None
    pre_rate = parsed.get("rate_measured")
    pre_assign = parsed.get("active_assignments")
    bal = parsed.get("balance")
    if pre_assign is None and (card_spec.card_class == "gpu" or pre_rate is not None):
        log("pre-open `colab usage` reported no Active assignments count; proceeding without pre-open baseline")
        return None, None, bal
    return pre_rate, pre_assign, bal


def _is_tpu_timeout(card_spec: CardSpec, res: CliResult) -> bool:
    txt = ((res.err or "") + "\n" + (res.out or "")).lower()
    return card_spec.cli_flag == "--tpu" and not res.ok and (
        res.rc == TIMEOUT_RC or any(
            t in txt for t in ("readtimeout", "read timed out", "timeouterror", "connecttimeout", "timed out", "gateway timeout", "504")
        )
    )


def verify_pending_stop(
    out_dir: Path, colab: Colab, session: str, pending: dict[str, Any], saved_open: Optional[dict[str, Any]],
) -> bool:
    try:
        sess = colab.sessions()
    except (OSError, RuntimeError, ValueError) as exc:
        sess = CliResult(1, "", "sessions failed: %s" % exc)
    want = pool_key_for_card(resolve_card(str(pending.get("card") or "V5E1")), pending.get("shape"))
    rows = parse_sessions_output(sess.out) if sess.ok else []
    if sess.ok and not any(r.get("session") == session or (r.get("session") == "?" and pool_key_for_session_row(r) == want) for r in rows):
        return True
    (out_dir / "stop_confirmed.json").unlink(missing_ok=True)
    write_json_atomic(out_dir / "session_open.json", saved_open or {"session": session})
    write_json_atomic(out_dir / "stop_pending.json", pending)
    return False


def _finalize_close(
    colab: Colab, session: str, out_dir: Path, outcome: dict[str, Any], runner: Runner,
    *, already_stopped: Optional[bool], clock: Callable[[], float] = time.monotonic,
) -> tuple[bool, float]:
    stopped = runner.stop_session() if already_stopped is None else bool(already_stopped)
    stopped_at = clock()
    outcome["session_stopped_confirmed"] = bool(stopped and not (out_dir / "session_open.json").exists())
    if outcome["session_stopped_confirmed"]:
        outcome["closed_at"] = _utc_now()
        try:
            sess = colab.sessions()
            outcome["session_gone_confirmed"] = bool(sess.ok) and not any(r.get("session") == session for r in parse_sessions_output(sess.out))
        except (OSError, RuntimeError, ValueError) as exc:
            runner.log("post-stop sessions check failed: %s: %s" % (type(exc).__name__, exc))
    return bool(outcome["session_stopped_confirmed"]), stopped_at


def _read_end_balance(colab: Colab) -> Optional[float]:
    try:
        res = colab.usage()
    except (OSError, RuntimeError, ValueError):
        return None
    if not res.ok:
        return None
    try:
        parsed = lg.parse_usage_text(res.out, "cpu", usage_rc=res.rc, session_opened=False)
    except lg.RateUnread as exc:  # pragma: no cover - cpu class does not raise RateUnread
        return exc.partial.get("balance")
    return parsed.get("balance") if parsed.get("ok") else None


def reconcile_stopped_outcome(
    out_dir: Path,
    colab: Colab,
    session: str,
    *,
    closed_dt: Optional[datetime] = None,
    marker_mtime: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """Re-book `outcome.json` (or synthesize one for a killed orphan from `window_meta.json`) up to confirmed close."""
    out_root = Path(out_dir)
    outcome_path = out_root / "outcome.json"
    meta = _load_opt_json(out_root / "window_meta.json")
    now_dt = (closed_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    now_iso = _utc_now(now_dt)

    if outcome_path.is_file():
        try:
            outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(outcome, dict):
            return None

        outcome["session_stopped_confirmed"] = True
        outcome["closed_at"] = now_iso

        start_iso = outcome.get("opened_at") or (meta or {}).get("started_at")
        if start_iso:
            try:
                opened_dt = datetime.strptime(str(start_iso), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                reconciled_elapsed = max(float(outcome.get("elapsed_s") or 0.0), (now_dt - opened_dt).total_seconds())
                priced_rate = float(outcome.get("priced_rate") or outcome.get("max_rate") or (meta or {}).get("max_rate") or 0.0)
                outcome["elapsed_s"] = round(max(0.0, reconciled_elapsed), 3)
                if not outcome.get("opened"):
                    outcome["spend_ccu"] = 0.0
                    outcome["spend_basis"] = "not_opened"
                else:
                    outcome["spend_ccu"] = round((priced_rate * max(0.0, reconciled_elapsed)) / 3600.0, 6)
                    basis = str(outcome.get("spend_basis") or "max_rate_x_elapsed")
                    if basis == "not_opened":
                        outcome["spend_basis"] = "max_rate_x_elapsed_reconciled"
                    elif not basis.endswith("_reconciled"):
                        outcome["spend_basis"] = basis + "_reconciled"
            except (TypeError, ValueError):
                pass
    else:
        if meta is None:
            return None
        start_dt: Optional[datetime] = None
        if meta.get("started_at"):
            try:
                start_dt = datetime.strptime(str(meta["started_at"]), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                start_dt = None
        if start_dt is None:
            fb_mtime = marker_mtime
            if fb_mtime is None:
                for cand_name in ("session_open.json", "window_meta.json"):
                    cand_p = out_root / cand_name
                    if cand_p.is_file():
                        fb_mtime = cand_p.stat().st_mtime
                        break
            start_dt = (
                datetime.fromtimestamp(float(fb_mtime), tz=timezone.utc) if fb_mtime is not None else now_dt
            )
        elapsed_raw = max(0.0, (now_dt - start_dt).total_seconds())
        max_rate = float(meta.get("max_rate") or 0.0)
        card_name = str(meta.get("card") or "CPU")
        card_class = str(meta.get("card_class") or ("cpu" if card_name == "CPU" else "gpu"))
        outcome = {
            "schema_version": 1,
            "window_id": meta.get("window_id") or ("%s-orphan" % _slug(session)),
            "session": session,
            "project": meta.get("project") or {"repo": "", "study": "", "job": "job", "description": ""},
            "card": card_name,
            "card_class": card_class,
            "shape": meta.get("shape"),
            "mode": meta.get("mode") or "live",
            "status": "orphaned",
            "exit_code": 2,
            "run_rc": None,
            "opened": True,
            "opened_at": _utc_now(start_dt),
            "closed_at": now_iso,
            "elapsed_s": round(elapsed_raw, 3),
            "cap_ccu": meta.get("cap_ccu"),
            "margin_ccu": meta.get("margin_ccu"),
            "cleanup_bound_s": meta.get("cleanup_bound_s"),
            "max_rate": max_rate,
            "priced_rate": round(max_rate, 6),
            "window_rate_stable": None,
            "spend_basis": "max_rate_x_elapsed_orphan_reconciled",
            "spend_ccu": round((max_rate * elapsed_raw) / 3600.0, 6),
            "account_balance": {
                "start": None,
                "end": _read_end_balance(colab),
                "drop": None,
                "used_for_pricing": False,
            },
            "session_stopped_confirmed": True,
            "session_gone_confirmed": None,
            "refusal": error_record("UNEXPECTED_ERROR", "launcher exited before writing outcome.json; booked by stop"),
            "cap_trip": None,
            "input_files": [],
            "sealed": None,
            "collected_outputs": [],
            "salvaged_outputs": [],
            "missing_outputs": [],
            "output_errors": {},
            "quarantined": [],
        }

    try:
        sess = colab.sessions()
        outcome["session_gone_confirmed"] = bool(sess.ok) and not any(r.get("session") == session for r in parse_sessions_output(sess.out))
    except (OSError, RuntimeError, ValueError):
        outcome["session_gone_confirmed"] = None
    outcome["outcome_bucket"] = classify_window_outcome(outcome)
    write_json_atomic(outcome_path, outcome)

    proj = outcome.get("project") or {}
    study = str(proj.get("study") or "")
    mode_val = str(outcome.get("mode") or (meta or {}).get("mode") or "live")
    s_dir, l_file = _state_paths(
        (meta or {}).get("state_dir"),
        (meta or {}).get("study_ledger"),
        live=(mode_val == "live"),
    )
    if s_dir is not None and study and outcome.get("card_class") == "gpu" and mode_val == "live" and l_file is not None:
        lock_p = _default_open_lock_path((meta or {}).get("open_lock"))
        with _open_lock(lock_p):
            ledger = StudyLedger(l_file)
            if not outcome.get("opened"):
                ledger.release_reservation(study, window_id=str(outcome.get("window_id") or ""))
            ledger.record_window(study, outcome)
    return outcome


class _BundleSplitWriter:
    """Streaming bundle sink that hashes and splits >chunk_bytes archives in a single pass."""

    def __init__(self, bundle_path: Path, chunk_bytes: Optional[int] = None) -> None:
        self.bundle_path = bundle_path
        self.chunk_bytes = max(1, int(DEFAULT_UPLOAD_CHUNK_BYTES if chunk_bytes is None else chunk_bytes))
        self._hasher = hashlib.sha256()
        self._fh: Optional[BinaryIO] = None
        self._part_bytes = 0
        self._parts: list[Path] = []
        self._split = False
        self.total_bytes = 0

    def _open_first(self) -> None:
        self.bundle_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.bundle_path.open("wb")
        self._part_bytes = 0
        self._parts = [self.bundle_path]

    def _roll_over(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        if not self._split:
            first_part = self.bundle_path.with_name(f"{self.bundle_path.name}.part0000")
            self.bundle_path.replace(first_part)
            self._parts[0] = first_part
            self._split = True
        next_part = self.bundle_path.with_name(f"{self.bundle_path.name}.part{len(self._parts):04d}")
        self._fh = next_part.open("wb")
        self._parts.append(next_part)
        self._part_bytes = 0

    def writable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.total_bytes

    def flush(self) -> None:
        if self._fh is not None:
            self._fh.flush()

    def write(self, data: bytes | bytearray | memoryview) -> int:
        mv = memoryview(data)
        n = len(mv)
        if n == 0:
            return 0
        self._hasher.update(mv)
        off = 0
        while off < n:
            if self._fh is None:
                self._open_first()
            elif self._part_bytes >= self.chunk_bytes:
                self._roll_over()
            take = min(n - off, self.chunk_bytes - self._part_bytes)
            assert self._fh is not None
            self._fh.write(mv[off : off + take])
            self._part_bytes += take
            self.total_bytes += take
            off += take
        return n

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None

    def __enter__(self) -> "_BundleSplitWriter":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @property
    def parts(self) -> list[Path]:
        return list(self._parts)

    def hexdigest(self) -> str:
        return self._hasher.hexdigest()


@dataclass
class _PreparedLaunch:
    """Validated window configuration, staged inputs/script, and initial spend guard."""

    spec: WindowSpec
    out_path: Path
    created_out_dir: bool
    card_spec: CardSpec
    clean_shape: Optional[str]
    eff_max_rate: float
    eff_cap: float
    eff_wall_s: float
    eff_margin: float
    eff_cleanup: float
    eff_resident: bool
    eff_purpose: str
    eff_line: str
    merged_env: dict[str, str]
    live_mode: bool
    local_cpu: bool
    s_dir: Optional[Path]
    l_file: Optional[Path]
    ledger: Optional[StudyLedger]
    guard: SpendGuard
    guard_log: Callable[[str], None]
    eff_session: str
    window_id: str
    staged_inputs: list[StagedInputRecord]
    sealed_record: Optional[dict[str, Any]]
    bundle_path: Path
    script_name: str
    script_path: Path
    bundle_upload_files: list[Path]
    budget: dict[str, Any]


@dataclass
class _LaunchSession:
    """Active window runtime state shared across open, upload, execution, and teardown phases."""

    prep: _PreparedLaunch
    client: Colab
    vm_content: str
    vm_content_base: str
    remote_script: str
    outcome: dict[str, Any]
    runner: Runner
    guard: SpendGuard
    lock_path: Path
    min_balance: Optional[float]
    post_open_polls: int
    rate_poll_interval_s: float
    shape_check_attempts: int
    clock: Callable[[], float]
    sleep: Callable[[float], None]
    log: Callable[[str], None]
    stop_event: Optional[threading.Event]
    t_open_monotonic: Optional[float] = None
    tpu_open_uncertain: bool = False
    marker_written: bool = False
    lock_held: bool = False

    @contextlib.contextmanager
    def with_state_lock(self) -> Iterator[None]:
        if self.lock_held:
            yield
        else:
            with _open_lock(self.lock_path, clock=self.clock, sleep=self.sleep):
                yield

    def open_time_left(self) -> tuple[float, str]:
        elapsed = max(0.0, self.clock() - self.t_open_monotonic) if self.t_open_monotonic is not None else 0.0
        wall_left = _guard_call(
            lg.evaluate_wall_guard, elapsed_s=elapsed, wall_s=self.prep.eff_wall_s, grace_s=0.0,
        )["remaining_s"]
        cap_left = _guard_call(self.guard.seconds_left, elapsed)
        return (cap_left, "cap") if cap_left < wall_left else (wall_left, "wall")

    def record_window_outcome(self, stopped_ok: bool) -> None:
        self.outcome["outcome_bucket"] = classify_window_outcome(self.outcome)
        if not self.prep.live_mode or self.prep.ledger is None or self.prep.card_spec.card_class != "gpu":
            return
        with self.with_state_lock():
            if not self.outcome["opened"] and stopped_ok:
                self.prep.ledger.release_reservation(self.prep.spec.study, window_id=self.prep.window_id)
            self.prep.ledger.record_window(self.prep.spec.study, self.outcome)

    def stop_unknown_tpu(self) -> tuple[bool, float]:
        write_json_atomic(
            self.prep.out_path / "stop_pending.json",
            {
                "session": self.prep.eff_session,
                "reason": "tpu_open_timeout_unknown",
                "card": self.prep.card_spec.name,
                "shape": self.prep.clean_shape,
            },
        )
        self.outcome.update({"opened": "unknown", "session_stopped_confirmed": False, "session_gone_confirmed": False})
        try:
            self.client.stop(self.prep.eff_session)
        except (OSError, RuntimeError, ValueError) as exc:
            self.log(scrub("best-effort TPU stop failed: %s: %s" % (type(exc).__name__, exc)))
        self.log(scrub(
            "TPU open timed out (server state unknown): run `colab sessions`, then `colab stop -s <id>` or "
            "`colab_runner stop --out-dir %s` (delete stop_pending.json by hand only after checking `colab sessions`)"
            % self.prep.out_path
        ))
        return False, self.clock()

    def close_open_trip(
        self,
        sig_state: dict[str, Any],
        *,
        status: str,
        cap_trip: Optional[dict[str, Any]] = None,
        refusal: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        sig_state["cleaning"] = True
        stopped_ok, stopped_at = (
            self.stop_unknown_tpu()
            if self.tpu_open_uncertain
            else _finalize_close(
                self.client, self.prep.eff_session, self.prep.out_path,
                self.outcome, self.runner, already_stopped=None, clock=self.clock,
            )
        )
        elapsed_open = (stopped_at - self.t_open_monotonic) if self.t_open_monotonic is not None else 0.0
        _book_spend(
            self.outcome, card_spec=self.prep.card_spec, guard=self.guard,
            elapsed_s=elapsed_open, bal_end=_read_end_balance(self.client),
        )
        self.outcome.update({"status": status, "exit_code": 2, "cap_trip": cap_trip, "refusal": refusal})
        write_json_atomic(self.prep.out_path / "outcome.json", self.outcome)
        self.record_window_outcome(stopped_ok)
        return self.outcome

    def trip_open_bound(self, sig_state: dict[str, Any]) -> Optional[dict[str, Any]]:
        if self.t_open_monotonic is None:
            return None
        elapsed = max(0.0, self.clock() - self.t_open_monotonic)
        if _guard_call(lg.evaluate_wall_guard, elapsed_s=elapsed, wall_s=self.prep.eff_wall_s, grace_s=0.0)["tripped"]:
            return self.close_open_trip(
                sig_state,
                status="wall",
                refusal=error_record("CAP_CEILING_REACHED", "wall %.0fs reached during open phase" % self.prep.eff_wall_s),
            )
        trip = _guard_call(self.guard.check, elapsed)
        if trip or _guard_call(self.guard.seconds_left, elapsed) <= 1e-3:
            return self.close_open_trip(
                sig_state,
                status="cap",
                cap_trip=(
                    cap_trip_record(scrub(trip))
                    if trip
                    else error_record("CAP_CEILING_REACHED", "the cap was reached during open phase")
                ),
            )
        return None

    def next_call_timeout(self, default_s: float, sig_state: dict[str, Any]) -> float | dict[str, Any]:
        tripped = self.trip_open_bound(sig_state)
        if tripped is not None:
            return tripped
        left, _ = self.open_time_left()
        if left < MIN_CALL_S:
            if left > 0:
                self.sleep(left)
            tripped = self.trip_open_bound(sig_state)
            if tripped is not None:
                return tripped
            return self.close_open_trip(
                sig_state,
                status="cap",
                cap_trip=error_record("CAP_CEILING_REACHED", "the cap was reached during open phase"),
            )
        return min(float(default_s), left)


class _OutputCollector:
    """Budget-clamped collect and salvage callbacks bound to one launched window."""

    def __init__(self, ls: _LaunchSession) -> None:
        self._ls = ls
        self._tar_timeout_s = _tar_timeout_s(ls.prep.spec.download_parts)
        self.collected: list[str] = []
        self.salvaged: list[str] = []
        self.output_errors: dict[str, str] = {}
        self.collect_attempted = False

    def _next_cleanup_budget(self, max_call_s: float) -> Optional[float]:
        ls = self._ls
        now = ls.clock()
        stop_res_s = ls.runner.stop_bound_s()
        end_t0 = ls.runner._end_t0 if ls.runner._end_t0 is not None else now
        cleanup_rem_s = ls.prep.eff_cleanup - max(0.0, now - end_t0) - stop_res_s
        if ls.t_open_monotonic is not None:
            cap_total_s = (ls.prep.eff_cap / ls.guard.priced_rate()) * 3600.0
            cap_rem_s = cap_total_s - max(0.0, now - ls.t_open_monotonic) - stop_res_s
            rem_s = min(cleanup_rem_s, cap_rem_s) - 1e-3
        else:
            rem_s = cleanup_rem_s - 1e-3
        call_budget_s = rem_s - 2.0 * KILL_WAIT_S
        if call_budget_s < MIN_CALL_S:
            ls.log("cleanup download skipped: %.2fs left after reserving %.0fs for stop" % (rem_s, stop_res_s))
            return None
        return min(float(max_call_s), call_budget_s)

    def _next_download_timeout(self) -> Optional[float]:
        return self._next_cleanup_budget(self._ls.runner.download_timeout_s)

    def _next_exec_timeout(self) -> Optional[float]:
        return self._next_cleanup_budget(self._tar_timeout_s)

    def _download_vm_card(self, dest_list: list[str]) -> bool:
        dl_t = self._next_download_timeout()
        if dl_t is None:
            return False
        ls = self._ls
        vm_card_local = ls.prep.out_path / "vm_card.json"
        remote_vm_card = "%s/%s_out/vm_card.json" % (ls.vm_content_base, ls.prep.spec.job)
        vm_res = ls.runner.download(remote_vm_card, vm_card_local, timeout=dl_t)
        if (
            ls.prep.card_spec.card_class == "gpu"
            and vm_res.ok
            and vm_card_local.is_file()
            and "vm_card.json" not in dest_list
        ):
            dest_list.append("vm_card.json")
        return True

    def collect(self) -> bool:
        self.collect_attempted = True
        ls = self._ls
        ok = self._download_vm_card(self.collected)
        if ok and ls.prep.spec.collect_outputs:
            _, dl_ok = _download_declared_outputs(
                ls.runner,
                ls.prep.spec.collect_outputs,
                ls.prep.out_path / "collected",
                content=ls.vm_content,
                job=ls.prep.spec.job,
                next_timeout=self._next_download_timeout,
                next_exec_timeout=self._next_exec_timeout,
                output_errors=self.output_errors,
                download_parts=ls.prep.spec.download_parts,
                transferred_out=self.collected,
            )
            ok = dl_ok and all(rel in self.collected for rel in ls.prep.spec.collect_outputs)
        return ok

    def salvage(self, reason: str) -> bool:
        ls = self._ls
        ok = self._download_vm_card(self.salvaged)
        if ok and ls.prep.spec.salvage_outputs:
            _, dl_ok = _download_declared_outputs(
                ls.runner,
                ls.prep.spec.salvage_outputs,
                ls.prep.out_path / "salvage",
                content=ls.vm_content,
                job=ls.prep.spec.job,
                next_timeout=self._next_download_timeout,
                next_exec_timeout=self._next_exec_timeout,
                output_errors=self.output_errors,
                download_parts=ls.prep.spec.download_parts,
                transferred_out=self.salvaged,
            )
            ok = dl_ok
        return ok


def _prepare_launch(
    spec_path: Path | str,
    out_dir: Path | str,
    *,
    card: Optional[str],
    shape: Optional[str],
    session: Optional[str],
    cap: Optional[float],
    max_rate: Optional[float],
    wall_s: Optional[float],
    cleanup_bound_s: Optional[float],
    margin: Optional[float],
    resident: Optional[bool],
    extra_env: Sequence[str],
    dry: bool,
    local_cpu: bool,
    allow_sealed: bool,
    actual_host: str,
    state_dir: Optional[Path | str],
    study_ledger: Optional[Path | str],
    purpose: Optional[str],
    line: Optional[str],
    min_balance: Optional[float],
    post_open_polls: int,
    rate_poll_interval_s: float,
    shape_check_attempts: int,
    runner_cls: type[Runner],
    log: Callable[[str], None],
) -> _PreparedLaunch:
    """Validate spec/overrides, enforce cleanup & study invariants, stage inputs, and render VM script."""
    _refuse_native_windows()
    if min_balance is not None:
        require_number("SPEC_INVALID", "min_balance", min_balance, inclusive=True)
    out_path = _check_empty_out_dir(Path(out_dir))
    created_out_dir = not out_path.exists()
    spec = WindowSpec.from_file(spec_path)
    (
        card_spec, clean_shape, eff_max_rate, eff_cap, eff_wall_s, eff_margin, eff_cleanup, eff_resident,
    ) = _apply_overrides(
        spec, card=card, shape=shape, cap=cap, max_rate=max_rate, wall_s=wall_s,
        cleanup_bound_s=cleanup_bound_s, margin=margin, resident=resident, local_cpu=local_cpu,
        runner_cls=runner_cls, log=log,
    )
    eff_purpose = (purpose.strip() if purpose and purpose.strip() else spec.purpose) or "%s/%s" % (spec.study, spec.job)
    eff_line = (line.strip() if line and line.strip() else spec.line) or spec.study
    merged_env = resolve_kit_env(list(spec.env) + list(extra_env))
    _refuse_reserved_env(merged_env)

    live_mode = not dry and not local_cpu
    s_dir, l_file = _state_paths(state_dir, study_ledger, live=live_mode)
    ledger = StudyLedger(l_file) if l_file is not None else None
    if ledger is not None and card_spec.card_class == "gpu" and live_mode:
        ledger.check_card(spec.study, card_spec.name)

    probe = runner_cls(Colab(), "probe", out_path)
    own_bound_s = probe.own_cleanup_bound_s(eff_resident)
    outputs_bound_s = cleanup_outputs_bound_s(spec, card_spec, download_timeout_s=probe.download_timeout_s)
    min_bound = own_bound_s + outputs_bound_s
    if eff_cleanup < min_bound:
        raise Refused(
            "CLEANUP_BOUND_TOO_SMALL",
            "cleanup_bound_s %g is below required cleanup bound %g s (runner own %g s + declared outputs %g s)"
            % (eff_cleanup, min_bound, own_bound_s, outputs_bound_s),
        )

    def guard_log(msg: str) -> None:
        log(scrub(msg))

    guard = SpendGuard(max_rate=eff_max_rate, cap=eff_cap, margin=eff_margin, cleanup_bound_s=eff_cleanup, log=guard_log)
    eff_session = session or default_session_name(spec, card_spec.name)
    window_id = "%s-%s" % (_slug(spec.job), uuid.uuid4().hex[:8])

    # Validate & stream-stage inputs directly into out_dir/staged without buffering or re-reading the bundle.
    staged_dir = out_path / "staged"
    bundle_name = "%s_inputs.tar.gz" % spec.job
    script_name = "%s_job.sh" % spec.job
    bundle_path = staged_dir / bundle_name
    script_path = staged_dir / script_name
    with _BundleSplitWriter(bundle_path) as bundle_writer:
        try:
            staged_inputs, sealed_record = stage_inputs(
                spec,
                bundle_path,
                actual_card=card_spec.name,
                actual_host=actual_host,
                live=live_mode,
                local_cpu=local_cpu,
                cli_allow_sealed=allow_sealed,
                fileobj=bundle_writer,
            )
        except BaseException:
            bundle_writer.close()
            if created_out_dir:
                shutil.rmtree(out_path, ignore_errors=True)
            else:
                shutil.rmtree(staged_dir, ignore_errors=True)
            raise
    bundle_sha = bundle_writer.hexdigest()
    bundle_upload_files = bundle_writer.parts
    open_bound_s = open_phase_bound_s(
        card_spec, local_cpu=local_cpu, shape_attempts=shape_check_attempts,
        post_open_polls=post_open_polls, rate_poll_interval_s=rate_poll_interval_s,
        upload_count=len(bundle_upload_files) + 1,
    )
    budget = compute_launch_budget(guard, open_bound_s, outputs_bound_s=outputs_bound_s)
    script_text = render_vm_script(
        spec, card_spec, bundle_filename=bundle_name,
        bundle_sha256=bundle_sha, bundle_parts=len(bundle_upload_files),
    )
    script_path.write_text(script_text, encoding="utf-8", newline="\n")

    return _PreparedLaunch(
        spec=spec,
        out_path=out_path,
        created_out_dir=created_out_dir,
        card_spec=card_spec,
        clean_shape=clean_shape,
        eff_max_rate=eff_max_rate,
        eff_cap=eff_cap,
        eff_wall_s=eff_wall_s,
        eff_margin=eff_margin,
        eff_cleanup=eff_cleanup,
        eff_resident=eff_resident,
        eff_purpose=eff_purpose,
        eff_line=eff_line,
        merged_env=merged_env,
        live_mode=live_mode,
        local_cpu=local_cpu,
        s_dir=s_dir,
        l_file=l_file,
        ledger=ledger,
        guard=guard,
        guard_log=guard_log,
        eff_session=eff_session,
        window_id=window_id,
        staged_inputs=staged_inputs,
        sealed_record=sealed_record,
        bundle_path=bundle_path,
        script_name=script_name,
        script_path=script_path,
        bundle_upload_files=bundle_upload_files,
        budget=budget,
    )


def _write_dry_run_plan(prep: _PreparedLaunch, *, min_balance: Optional[float]) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "schema_version": 1,
        "mode": "dry_run",
        "window_id": prep.window_id,
        "session": prep.eff_session,
        "project": {
            "repo": prep.spec.repo,
            "study": prep.spec.study,
            "job": prep.spec.job,
            "description": prep.spec.description,
            "purpose": prep.eff_purpose,
            "line": prep.eff_line,
        },
        "purpose": prep.eff_purpose,
        "line": prep.eff_line,
        "card": prep.card_spec.name,
        "card_class": prep.card_spec.card_class,
        "shape": prep.clean_shape,
        "min_vram_mib": prep.spec.vram_floor_for(prep.card_spec),
        "wall_s": prep.eff_wall_s,
        "resident": prep.eff_resident,
        "budget": prep.budget,
        "budget_summary": format_launch_budget(prep.budget),
        "staged_files": [asdict(s) for s in prep.staged_inputs],
        "sealed": prep.sealed_record,
        "script": str(prep.script_path),
        "bundle": str(prep.bundle_path),
        "outputs": {
            "collect": list(prep.spec.collect_outputs),
            "salvage": list(prep.spec.salvage_outputs),
            "download_parts": prep.spec.download_parts,
        },
    }
    if min_balance is not None:
        plan["min_balance"] = float(min_balance)
    write_json_atomic(prep.out_path / "dry_run_plan.json", plan)
    return plan


def _init_launch_session(
    prep: _PreparedLaunch,
    *,
    colab: Optional[Colab],
    runner_cls: type[Runner],
    fallback_info: Optional[Mapping[str, Any]],
    open_lock: Optional[Path | str],
    min_balance: Optional[float],
    post_open_polls: int,
    rate_poll_interval_s: float,
    shape_check_attempts: int,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    log: Callable[[str], None],
    trace: Callable[[str], None],
    stop_event: Optional[threading.Event],
) -> _LaunchSession:
    """Resolve the Colab client, persist `window_meta.json`, and construct the active `_LaunchSession`."""
    mode_name = "local_cpu" if prep.local_cpu else "live"
    if colab is not None:
        client = colab
    elif prep.local_cpu:
        client = LocalColab(prep.out_path / "_local_vm_content")
    else:
        client = cli_from_env()
    if isinstance(client, Colab) and client.log is None:
        client.log = log
    vm_content = str(client.content_dir.resolve()) if isinstance(client, LocalColab) else "/content"
    vm_content_base = vm_content.rstrip("/\\") or "/"
    remote_script = "%s/%s" % (vm_content_base, prep.script_name)

    outcome = _base_outcome(
        window_id=prep.window_id,
        session=prep.eff_session,
        spec=prep.spec,
        card_spec=prep.card_spec,
        shape=prep.clean_shape,
        mode=mode_name,
        cap_ccu=prep.eff_cap,
        margin_ccu=prep.eff_margin,
        cleanup_bound_s=prep.eff_cleanup,
        max_rate=prep.eff_max_rate,
        staged=prep.staged_inputs,
        sealed=prep.sealed_record,
        purpose=prep.eff_purpose,
        line=prep.eff_line,
    )
    if fallback_info is not None:
        outcome["fallback"] = dict(fallback_info)
    lock_path = _default_open_lock_path(open_lock)
    meta = {
        "schema_version": 1,
        "window_id": prep.window_id,
        "launcher_pid": os.getpid(),
        "session": prep.eff_session,
        "project": outcome["project"],
        "purpose": prep.eff_purpose,
        "line": prep.eff_line,
        "card": prep.card_spec.name,
        "card_class": prep.card_spec.card_class,
        "shape": prep.clean_shape,
        "mode": mode_name,
        "started_at": _utc_now(),
        "wall_s": prep.eff_wall_s,
        "cap_ccu": prep.eff_cap,
        "margin_ccu": prep.eff_margin,
        "cleanup_bound_s": prep.eff_cleanup,
        "max_rate": prep.eff_max_rate,
        "state_dir": str(prep.s_dir) if prep.s_dir is not None else None,
        "study_ledger": str(prep.l_file) if prep.l_file is not None else None,
        "open_lock": str(lock_path),
    }
    write_json_atomic(prep.out_path / "window_meta.json", meta)

    runner = runner_cls(
        client, prep.eff_session, prep.out_path, job=prep.spec.job, content=vm_content, poll_s=prep.spec.poll_s,
        pre_opened=True, clock=clock, sleep=sleep, log=log, trace=trace, stop_event=stop_event,
    )
    return _LaunchSession(
        prep=prep,
        client=client,
        vm_content=vm_content,
        vm_content_base=vm_content_base,
        remote_script=remote_script,
        outcome=outcome,
        runner=runner,
        guard=prep.guard,
        lock_path=lock_path,
        min_balance=min_balance,
        post_open_polls=post_open_polls,
        rate_poll_interval_s=rate_poll_interval_s,
        shape_check_attempts=shape_check_attempts,
        clock=clock,
        sleep=sleep,
        log=log,
        stop_event=stop_event,
    )


def _preflight_open_lock(ls: _LaunchSession) -> None:
    """Under `_open_lock`, verify pool ceilings, pre-open usage/balance floor, and study card reservation."""
    prep = ls.prep
    rows = _read_sessions_strict(ls.client)
    _pool_check(rows, session=prep.eff_session, card_spec=prep.card_spec, shape=prep.clean_shape)
    pre_rate, pre_assign, bal_start = _read_pre_open_usage(ls.client, card_spec=prep.card_spec, log=ls.log)
    ls.outcome["account_balance"]["start"] = bal_start
    if prep.live_mode and ls.min_balance is not None:
        if bal_start is None:
            ls.log("pre-open balance unreadable (not a stop): continuing without min_balance floor check")
        elif bal_start < float(ls.min_balance):
            if prep.created_out_dir:
                shutil.rmtree(prep.out_path, ignore_errors=True)
            else:
                shutil.rmtree(prep.out_path / "staged", ignore_errors=True)
                (prep.out_path / "window_meta.json").unlink(missing_ok=True)
            raise Refused(
                "BALANCE_BELOW_FLOOR",
                "account balance %.2f compute units is below pre-open floor %.2f"
                % (bal_start, float(ls.min_balance)),
            )
    ls.guard = SpendGuard(
        max_rate=prep.eff_max_rate,
        cap=prep.eff_cap,
        margin=prep.eff_margin,
        cleanup_bound_s=prep.eff_cleanup,
        pre_open_rate=pre_rate,
        pre_open_assignments=pre_assign,
        balance=bal_start,
        log=prep.guard_log,
    )
    warn = neighbour_warning(pre_assign or 0)
    if warn:
        ls.log(scrub(warn))
    if prep.ledger is not None and prep.card_spec.card_class == "gpu" and prep.live_mode:
        prep.ledger.reserve_card(prep.spec.study, prep.card_spec.name, session=prep.eff_session, window_id=prep.window_id)


def _verify_gpu_shape(ls: _LaunchSession, sig_state: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Confirm the assigned GPU session shape matches the requested shape; close on confirmed mismatch."""
    prep = ls.prep
    expected_shape = shape_row_label(prep.clean_shape or "standard")
    observed_shape: Optional[str] = None
    confirmed_shape_mismatch = False
    for attempt in range(1, max(1, int(ls.shape_check_attempts)) + 1):
        sess_t_lim = ls.next_call_timeout(30.0, sig_state)
        if isinstance(sess_t_lim, dict):
            return sess_t_lim
        after_open = ls.client.sessions(timeout=float(sess_t_lim))
        rows = parse_sessions_output(after_open.out) if after_open.ok else []
        row = next((r for r in rows if r.get("session") == prep.eff_session), None)
        observed_shape = row.get("shape") if row else None
        if after_open.ok and observed_shape == expected_shape:
            break
        if after_open.ok and observed_shape is not None and observed_shape != expected_shape:
            confirmed_shape_mismatch = True
            break
        if attempt < int(ls.shape_check_attempts):
            left_s, _ = ls.open_time_left()
            wait_s = min(2.0 * attempt, max(0.0, left_s))
            if wait_s > 0:
                ls.sleep(wait_s)

    if confirmed_shape_mismatch:
        return ls.close_open_trip(
            sig_state,
            status="shape_mismatch",
            refusal=error_record(
                "SHAPE_MISMATCH",
                "expected Shape: %s for %s, got %r" % (expected_shape, prep.card_spec.name, observed_shape),
            ),
        )
    if observed_shape != expected_shape:
        ls.log("post-open `colab sessions` shape check inconclusive (got %r); continuing" % (observed_shape,))
    return ls.trip_open_bound(sig_state)


def _poll_post_open_rate(ls: _LaunchSession, sig_state: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Launch-time rate check before handoff to `Runner.run` (never runs mid-window)."""
    prep = ls.prep
    for idx in range(max(1, int(ls.post_open_polls))):
        u_t_lim = ls.next_call_timeout(60.0, sig_state)
        if isinstance(u_t_lim, dict):
            return u_t_lim
        u = ls.client.usage(timeout=float(u_t_lim))
        ls.guard.fold_usage(u.out if u.ok else u.err, rc=u.rc, epoch=ls.clock(), at=_utc_now())
        decision = ls.guard.decision()
        if decision == "above_max":
            return ls.close_open_trip(
                sig_state,
                status="cap",
                cap_trip=error_record(
                    "RATE_ABOVE_MAX",
                    "window stable rate %s/h exceeds max_rate %s/h"
                    % (ls.guard.state.get("best_stable"), prep.eff_max_rate),
                ),
            )
        tripped_out = ls.trip_open_bound(sig_state)
        if tripped_out is not None:
            return tripped_out
        if decision in ("ok", "unattributable"):
            break
        if idx + 1 < int(ls.post_open_polls):
            left_s, _ = ls.open_time_left()
            pause_s = min(max(0.0, float(ls.rate_poll_interval_s)), max(0.0, left_s))
            if pause_s > 0:
                ls.sleep(pause_s)
    if ls.guard.decision() == "unread":
        ls.log("post-open usage rate not settled; continuing priced locally at max_rate %g/h" % prep.eff_max_rate)
    return None


def _open_and_verify_session(ls: _LaunchSession, sig_state: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Acquire `_open_lock`, open the Colab session, and run launch-time GPU shape and rate checks."""
    prep = ls.prep
    with _open_lock(ls.lock_path, clock=ls.clock, sleep=ls.sleep):
        ls.lock_held = True
        try:
            _preflight_open_lock(ls)
            write_json_atomic(
                prep.out_path / "session_open.json",
                {"session": prep.eff_session, "job": prep.spec.job, "content": ls.vm_content},
            )
            ls.marker_written = True
            # Count wall and cap spend from immediately BEFORE `colab new` (Colab bills from assignment).
            ls.t_open_monotonic = ls.clock()
            ls.outcome["opened_at"] = _utc_now()
            open_req_s = TPU_OPEN_TIMEOUT_S if prep.card_spec.cli_flag == "--tpu" else 180.0
            new_t_lim = ls.next_call_timeout(open_req_s, sig_state)
            if isinstance(new_t_lim, dict):
                return new_t_lim
            new_res = ls.client.new_session(
                prep.eff_session,
                card=prep.card_spec.cli_gpu,
                shape=prep.clean_shape,
                cli_flag=prep.card_spec.cli_flag,
                timeout=float(new_t_lim),
            )
            if getattr(ls.client, "last_tpu_shim_used", None) is False:
                ls.outcome["tpu_timeout_shim"] = "fallback_default_cli"
            if not new_res.ok:
                ls.tpu_open_uncertain = _is_tpu_timeout(prep.card_spec, new_res)
                tripped_out = ls.trip_open_bound(sig_state) if float(new_t_lim) < open_req_s else None
                if tripped_out is not None:
                    return tripped_out
                return ls.close_open_trip(
                    sig_state,
                    status="open_failed",
                    refusal=error_record(
                        "SESSION_OPEN_FAILED",
                        "colab new failed: %s" % scrub((new_res.err or new_res.out or "rc=%s" % new_res.rc).strip()),
                    ),
                )

            ls.outcome["opened"] = True
            if prep.card_spec.card_class == "gpu":
                early = _verify_gpu_shape(ls, sig_state)
                if early is not None:
                    return early
                return _poll_post_open_rate(ls, sig_state)
            return None
        finally:
            ls.lock_held = False


def _upload_staged_files(ls: _LaunchSession, sig_state: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Upload staged bundle parts and driver script flat into `vm_content`, bounded by cap/wall."""
    prep = ls.prep
    uploads = [(lp, f"{ls.vm_content_base}/{lp.name}") for lp in prep.bundle_upload_files] + [
        (prep.script_path, ls.remote_script),
    ]
    for local_f, remote_f in uploads:
        up_t_lim = ls.next_call_timeout(120.0, sig_state)
        if isinstance(up_t_lim, dict):
            return up_t_lim
        up = ls.client.upload(prep.eff_session, str(local_f), remote_f, timeout=float(up_t_lim))
        if not up.ok:
            tripped_out = ls.trip_open_bound(sig_state)
            if tripped_out is not None:
                return tripped_out
            msg = scrub((up.err or up.out or "rc=%s" % up.rc).strip())
            return ls.close_open_trip(
                sig_state,
                status="upload_failed",
                refusal=error_record("UPLOAD_FAILED", "upload of %s failed: %s" % (local_f.name, msg)),
            )
    return ls.trip_open_bound(sig_state)


def _handle_open_phase_exception(
    ls: _LaunchSession, sig_state: dict[str, Any], exc: BaseException,
) -> None:
    """Stop any opened/marked session on open-phase exception, book spend, and persist `outcome.json`."""
    if not ls.marker_written:
        return
    prep = ls.prep
    sig_state["cleaning"] = True
    if ls.t_open_monotonic is not None and not ls.outcome["opened"] and prep.card_spec.cli_flag == "--tpu":
        stopped_ok, stopped_at = ls.stop_unknown_tpu()
    else:
        try:
            stopped_ok, stopped_at = _finalize_close(
                ls.client, prep.eff_session, prep.out_path, ls.outcome, ls.runner,
                already_stopped=None, clock=ls.clock,
            )
        except BaseException as stop_exc:  # noqa: BLE001 — preserve original exception while logging cleanup failure
            ls.log(scrub("open-phase cleanup stop failed: %s: %s" % (type(stop_exc).__name__, stop_exc)))
            stopped_ok, stopped_at = False, ls.clock()
    elapsed_exc = (stopped_at - ls.t_open_monotonic) if ls.t_open_monotonic is not None else 0.0
    if ls.t_open_monotonic is not None:
        _book_spend(
            ls.outcome, card_spec=prep.card_spec, guard=ls.guard,
            elapsed_s=elapsed_exc, bal_end=_read_end_balance(ls.client),
        )
    is_int = isinstance(exc, (_OpenInterrupted, KeyboardInterrupt))
    ls.outcome["status"] = "interrupted" if is_int else "error"
    ls.outcome["exit_code"] = 2
    if not is_int and ls.outcome["refusal"] is None:
        code = exc.code if isinstance(exc, GuardFailed) else "UNEXPECTED_ERROR"
        msg = exc.message if isinstance(exc, GuardFailed) else ("%s: %s" % (type(exc).__name__, exc))
        ls.outcome["refusal"] = error_record(code, scrub(msg))
    write_json_atomic(prep.out_path / "outcome.json", ls.outcome)
    ls.record_window_outcome(stopped_ok)


def _finalize_run_outcome(
    ls: _LaunchSession,
    collector: _OutputCollector,
    *,
    run_result: Optional[RunResult],
    run_error: Optional[BaseException],
    stopped_ok: bool,
    stopped_at: float,
) -> None:
    """Book spend, classify final status/exit code, write `outcome.json`, and update the study ledger."""
    prep = ls.prep
    outcome = ls.outcome
    elapsed_total = stopped_at - (ls.t_open_monotonic if ls.t_open_monotonic is not None else stopped_at)
    _book_spend(
        outcome, card_spec=prep.card_spec, guard=ls.guard,
        elapsed_s=elapsed_total, bal_end=_read_end_balance(ls.client),
    )

    if run_result is not None:
        outcome["run_rc"] = run_result.rc
        outcome["collected_outputs"] = list(collector.collected)
        outcome["salvaged_outputs"] = list(collector.salvaged)
        outcome["missing_outputs"] = (
            [rel for rel in prep.spec.collect_outputs if rel not in collector.collected]
            if (run_result.reason == "done" or (collector.collect_attempted and run_result.prior_reason == "done"))
            else []
        )
        outcome["output_errors"] = dict(collector.output_errors)
        outcome["quarantined"] = list(run_result.quarantined)
        outcome["cap_trip"] = run_result.cap_trip
        outcome["refusal"] = run_result.refusal

    if (
        run_result is not None
        and run_result.reason == "failed"
        and run_result.rc == CARD_CHECK_FAIL_RC
        and _card_mismatch_seen(prep.out_path, prep.spec.job)
    ):
        outcome["status"] = "card_mismatch"
        outcome["refusal"] = error_record(
            "CARD_MISMATCH",
            "VM accelerator verification failed for %s (%s/vm_card.json)" % (prep.card_spec.name, prep.spec.job),
        )
    elif run_result is not None:
        outcome["status"] = run_result.reason

    if outcome["status"] == "done" and outcome["missing_outputs"]:
        outcome["status"] = "partial"

    if run_error is not None:
        is_int = isinstance(run_error, (RunInterrupted, KeyboardInterrupt))
        outcome["status"] = "interrupted" if is_int else "error"
        if outcome["refusal"] is None and not is_int:
            if isinstance(run_error, (BinaryDownloadRefused, QuarantineEscape, GuardFailed)):
                outcome["refusal"] = error_record(run_error.code, scrub(run_error.message))
            else:
                outcome["refusal"] = error_record(
                    "UNEXPECTED_ERROR", scrub("%s: %s" % (type(run_error).__name__, run_error))
                )
        outcome["exit_code"] = 2
    elif outcome["status"] == "done":
        outcome["exit_code"] = 0 if stopped_ok else 3
    else:
        outcome["exit_code"] = 2

    outcome["outcome_bucket"] = classify_window_outcome(outcome)
    write_json_atomic(prep.out_path / "outcome.json", outcome)
    ls.record_window_outcome(stopped_ok)


def launch_window(
    spec_path: Path | str,
    out_dir: Path | str,
    *,
    card: Optional[str] = None,
    shape: Optional[str] = None,
    session: Optional[str] = None,
    cap: Optional[float] = None,
    max_rate: Optional[float] = None,
    wall_s: Optional[float] = None,
    cleanup_bound_s: Optional[float] = None,
    margin: Optional[float] = None,
    resident: Optional[bool] = None,
    extra_env: Sequence[str] = (),
    dry: bool = False,
    local_cpu: bool = False,
    allow_sealed: bool = False,
    actual_host: str = DEFAULT_SEALED_HOST,
    state_dir: Optional[Path | str] = None,
    study_ledger: Optional[Path | str] = None,
    open_lock: Optional[Path | str] = None,
    purpose: Optional[str] = None,
    line: Optional[str] = None,
    min_balance: Optional[float] = None,
    fallback_info: Optional[Mapping[str, Any]] = None,
    post_open_polls: int = 6,
    rate_poll_interval_s: float = 5.0,
    shape_check_attempts: int = 3,
    colab: Optional[Colab] = None,
    runner_cls: type[Runner] = Runner,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = lambda s: None,
    trace: Callable[[str], None] = lambda s: None,
    stop_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    """Validate, stage, plan (`--dry`), or execute (`--local-cpu` / live) one Colab window end-to-end."""
    prep = _prepare_launch(
        spec_path, out_dir,
        card=card, shape=shape, session=session, cap=cap, max_rate=max_rate, wall_s=wall_s,
        cleanup_bound_s=cleanup_bound_s, margin=margin, resident=resident, extra_env=extra_env,
        dry=dry, local_cpu=local_cpu, allow_sealed=allow_sealed, actual_host=actual_host,
        state_dir=state_dir, study_ledger=study_ledger, purpose=purpose, line=line,
        min_balance=min_balance, post_open_polls=post_open_polls,
        rate_poll_interval_s=rate_poll_interval_s, shape_check_attempts=shape_check_attempts,
        runner_cls=runner_cls, log=log,
    )
    if dry:
        return _write_dry_run_plan(prep, min_balance=min_balance)

    ls = _init_launch_session(
        prep,
        colab=colab, runner_cls=runner_cls, fallback_info=fallback_info, open_lock=open_lock,
        min_balance=min_balance, post_open_polls=post_open_polls,
        rate_poll_interval_s=rate_poll_interval_s, shape_check_attempts=shape_check_attempts,
        clock=clock, sleep=sleep, log=log, trace=trace, stop_event=stop_event,
    )

    with _open_phase_signals() as sig_state:
        try:
            if stop_event is not None and stop_event.is_set():
                raise _OpenInterrupted(signal.SIGTERM)
            early = _open_and_verify_session(ls, sig_state)
            if early is not None:
                return early
            early = _upload_staged_files(ls, sig_state)
            if early is not None:
                return early
        except BaseException as exc:
            _handle_open_phase_exception(ls, sig_state, exc)
            if isinstance(exc, _OpenInterrupted):
                raise RunInterrupted(exc.signum) from None
            raise

        collector = _OutputCollector(ls)
        run_env = build_job_env(
            prep.spec, prep.card_spec, content=ls.vm_content, local_cpu=local_cpu, extra_env=prep.merged_env,
        )
        ls.runner._job_env = {str(k): str(v) for k, v in run_env.items() if k not in _CELL_TRANSIENT_ENV}

        run_error: Optional[BaseException] = None
        run_result: Optional[RunResult] = None
        try:
            try:
                run_result = ls.runner.run(
                    script=ls.remote_script,
                    env=run_env,
                    wall_s=prep.eff_wall_s,
                    guard=ls.guard,
                    progress_stall_s=prep.spec.progress_stall_s,
                    setup_stall_s=prep.spec.setup_stall_s,
                    resident=prep.eff_resident,
                    salvage=collector.salvage,
                    collect=collector.collect,
                    opened_monotonic=ls.t_open_monotonic,
                    unreachable_polls=prep.spec.unreachable_polls,
                    unreachable_s=prep.spec.unreachable_s,
                )
            except BaseException as exc:  # noqa: BLE001 — book outcome in finally, then re-raise run_error
                run_error = RunInterrupted(exc.signum) if isinstance(exc, _OpenInterrupted) else exc
                run_result = ls.runner._res
        finally:
            sig_state["cleaning"] = True
            stopped_ok, stopped_at = _finalize_close(
                ls.client, prep.eff_session, prep.out_path, ls.outcome, ls.runner,
                already_stopped=(run_result.stopped if run_result is not None else None),
                clock=clock,
            )
            _finalize_run_outcome(
                ls, collector,
                run_result=run_result, run_error=run_error, stopped_ok=stopped_ok, stopped_at=stopped_at,
            )

        if run_error is not None:
            raise run_error
        if sig_state["deferred"]:
            raise RunInterrupted(sig_state["deferred"][0])
        return ls.outcome


def _load_opt_json(path: Path) -> Optional[dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def status_window(out_dir: Path | str, *, tail_lines: int = 10) -> dict[str, Any]:
    """Inspect a live, orphaned, pending-stop, dry-run, or completed window out-dir without touching the VM."""
    root = Path(out_dir)
    if not root.is_dir():
        raise Refused("STATUS_DIR_MISSING", "window directory does not exist: %s" % root)

    dry_plan = _load_opt_json(root / "dry_run_plan.json")
    outcome = _load_opt_json(root / "outcome.json")
    meta = _load_opt_json(root / "window_meta.json")
    sess_open = _load_opt_json(root / "session_open.json")
    run_res = _load_opt_json(root / "runner_result.json")
    stop_conf = _load_opt_json(root / "stop_confirmed.json")
    stop_pend = _load_opt_json(root / "stop_pending.json")

    job_name = (
        (meta or {}).get("project", {}).get("job")
        or (dry_plan or {}).get("project", {}).get("job")
        or (sess_open or {}).get("job")
        or "job"
    )
    run_log = root / ("%s.run.out" % job_name)
    tail: list[str] = []
    if run_log.is_file():
        raw_lines = run_log.read_text(encoding="utf-8", errors="replace").splitlines()
        tail = [scrub(ln) for ln in raw_lines[-max(0, int(tail_lines)):]]

    if outcome is not None:
        state = "stop_pending" if ((sess_open is not None or stop_pend is not None) and not outcome.get("session_stopped_confirmed")) else "finished"
    elif dry_plan is not None:
        state = "dry_run"
    elif stop_pend is not None or (sess_open is not None and run_res is not None):
        state = "stop_pending"
    elif sess_open is not None:
        pid = (meta or {}).get("launcher_pid")
        state = "orphaned" if (isinstance(pid, int) and pid > 0 and not _pid_alive(pid)) else "running"
    elif stop_conf is not None or run_res is not None:
        state = "finished"
    else:
        state = "unknown"

    return {
        "out_dir": str(root),
        "state": state,
        "launcher_pid": (meta or {}).get("launcher_pid"),
        "session": (outcome or meta or sess_open or dry_plan or {}).get("session"),
        "card": (outcome or meta or dry_plan or {}).get("card"),
        "shape": (outcome or meta or dry_plan or {}).get("shape"),
        "status": (outcome or run_res or {}).get("status") or (run_res or {}).get("reason"),
        "elapsed_s": (outcome or run_res or {}).get("elapsed_s"),
        "spend_ccu": (outcome or {}).get("spend_ccu"),
        "session_stopped_confirmed": (
            outcome.get("session_stopped_confirmed") if outcome is not None else (stop_conf is not None and sess_open is None)
        ),
        "stop_pending": stop_pend is not None or (sess_open is not None and run_res is not None),
        "outcome": outcome,
        "last_log_lines": tail,
    }


__all__ = [
    "LocalColab",
    "build_job_env",
    "compute_launch_budget",
    "default_cleanup_bound_s",
    "default_session_name",
    "format_launch_budget",
    "launch_window",
    "open_phase_bound_s",
    "reconcile_stopped_outcome",
    "resolve_kit_env",
    "status_window",
    "verify_pending_stop",
]
