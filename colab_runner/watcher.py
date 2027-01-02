"""An optional, detached watcher: if the lane process that started a `run` is killed outright (SIGKILL, a crash, an
OOM of its own), nothing is left to run this runner's own cleanup, so the session it opened (`session_open.json`)
would stay open on the VM until something runs `python -m colab_runner stop --out-dir D` by hand. This module is
that "something", spawned as its own session (`start_new_session=True`) so a signal that kills the lane's whole
process group never reaches it.

Off by default (`detach_watcher=False` on `Runner.run`, `--detach-watcher` on the `run` CLI): nothing here runs,
and nothing here is spawned, unless asked for.

The watcher only ever acts on its own `out_dir`, and only ever by running `colab_runner stop --out-dir D` (or an
injected `stop_fn`, for tests): it never touches the VM or any other out dir directly, and it never stops a session
whose marker (`session_open.json`) is gone (the runner's own cleanup already ran, or a prior `stop` already ran).

Three ends:
  * `session_open.json` disappears while the parent is still alive: the runner's own cleanup finished first; noop.
  * the parent dies (POSIX `os.kill(pid, 0)`) while `session_open.json` is still there: the stop runs, retried
    once (by default) if the marker is still there or the stop failed.
  * `max_wait_s` passes while the parent is still alive: give up without touching a live parent's session; noop.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

from colab_runner.colab_cli import scrub

_PROC_STAT = "/proc/%d/stat"


def pid_alive(pid: int) -> bool:
    """True if `pid` names a live, non-zombie process. POSIX `os.kill(pid, 0)`: `ProcessLookupError` (ESRCH) is
    dead, `PermissionError` (EPERM: a process that exists but is not ours to signal) counts as alive, any other
    `OSError` is read as dead. `pid <= 0` is always dead (0 and negative pids name process groups or "every
    process", never a single parent). On Linux, a zombie (`/proc/<pid>/stat`'s state field is `Z`) is dead too: a
    parent that has exited but not yet been reaped no longer holds anything open."""
    if pid is None or pid <= 0:
        return False
    try:
        text = Path(_PROC_STAT % pid).read_text(encoding="utf-8")
    except OSError:
        text = ""
    if text:
        rparen = text.rfind(")")  # the comm field (field 2) is parenthesized and may itself contain ") "
        if rparen != -1:
            fields = text[rparen + 2:].split()
            if fields and fields[0] == "Z":
                return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _default_stop(out_dir: Path) -> int:
    """`python -m colab_runner stop --out-dir <out_dir>`, in-process (no new interpreter): the watcher's own
    default `stop_fn`."""
    from colab_runner.__main__ import stop_command  # lazy: avoids importing the CLI module on every `run`

    return stop_command(["--out-dir", str(out_dir)])


def _write_watcher_outputs(out_dir: Path, result: dict, log_lines: list[str]) -> None:
    from colab_runner.runner import write_json_atomic  # lazy: keeps this module importable standalone

    write_json_atomic(out_dir / "watcher_result.json", result)
    log_path = out_dir / "watcher.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(scrub(line) + "\n" for line in log_lines)
    with log_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def _stop_with_retries(out_dir: Path, marker: Path, retries: int, stop: Callable[[], int]) -> dict:
    """Up to `retries + 1` attempts (1 try, then `retries` retries); an attempt is good if the stop returned rc 0
    AND the marker is gone afterwards (the same confirmed-marker rule `stop_session` itself uses). Every attempt,
    good or not, is logged (scrubbed) to `watcher.log`, and the final result to `watcher_result.json`."""
    attempts_total = max(1, int(retries) + 1)
    log_lines: list[str] = []
    rc: Optional[int] = None
    for attempt in range(1, attempts_total + 1):
        err = None
        try:
            rc = stop()
        except Exception as exc:  # noqa: BLE001 — isolate injected stop_fn failure so retries and watcher_result.json still run
            rc, err = None, "%s: %s" % (type(exc).__name__, exc)
        marker_present = marker.is_file()
        ok = (rc == 0) and not marker_present
        log_lines.append(
            "attempt %d/%d: rc=%r marker_present=%s%s"
            % (attempt, attempts_total, rc, marker_present, (" error=%s" % err) if err else "")
        )
        if ok:
            result = {"action": "stopped", "reason": "parent_dead", "attempts": attempt, "rc": rc}
            _write_watcher_outputs(out_dir, result, log_lines)
            return result
    result = {"action": "stop_failed", "reason": "parent_dead", "attempts": attempts_total, "rc": rc}
    _write_watcher_outputs(out_dir, result, log_lines)
    return result


def watch_and_stop(
    parent_pid: int,
    out_dir: Path,
    *,
    poll_s: float = 2.0,
    max_wait_s: float = 86400.0,
    retries: int = 1,
    stop_fn: Optional[Callable[[], int]] = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Poll while `parent_pid` is alive AND `out_dir/session_open.json` exists (bounded by `max_wait_s`); act on
    whichever ends it first. Never calls `stop` while the marker is already gone, and never calls it for a parent
    that is still alive."""
    out_dir = Path(out_dir)
    marker = out_dir / "session_open.json"
    stop = stop_fn if stop_fn is not None else (lambda: _default_stop(out_dir))
    start = clock()
    while True:
        if not marker.is_file():
            return {"action": "noop", "reason": "session_already_closed"}
        if not pid_alive(parent_pid):
            return _stop_with_retries(out_dir, marker, retries, stop)
        if clock() - start >= max_wait_s:
            return {"action": "noop", "reason": "max_wait_expired"}
        sleep(poll_s)


def spawn_detached_watcher(
    parent_pid: int, out_dir: Path, *, poll_s: float = 2.0, max_wait_s: float = 86400.0,
) -> subprocess.Popen:
    """Spawn `python -m colab_runner.watcher ...` as its own session: a SIGKILL (or a whole process-group signal)
    that kills `parent_pid` never reaches this child, so it can still run the stop after the kill."""
    out_dir = Path(out_dir)
    cmd = [
        sys.executable, "-m", "colab_runner.watcher",
        "--parent-pid", str(parent_pid),
        "--out-dir", str(out_dir),
        "--poll-s", str(poll_s),
        "--max-wait-s", str(max_wait_s),
    ]
    return subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
    )


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m colab_runner.watcher",
        description="Detached watcher: stop the session a killed lane process left open in --out-dir.",
    )
    p.add_argument("--parent-pid", type=int, required=True)
    p.add_argument("--out-dir", required=True)
    p.add_argument("--poll-s", type=float, default=2.0)
    p.add_argument("--max-wait-s", type=float, default=86400.0)
    p.add_argument("--retries", type=int, default=1)
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _parser().parse_args(sys.argv[1:] if argv is None else argv)
    result = watch_and_stop(
        args.parent_pid, Path(args.out_dir), poll_s=args.poll_s, max_wait_s=args.max_wait_s, retries=args.retries,
    )
    return 1 if result.get("action") == "stop_failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
