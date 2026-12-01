"""Issue #16: the optional, detached watcher that stops a lane's session if the lane process is killed outright.

`pid_alive` and `watch_and_stop` are unit-tested with fakes (a deterministic clock, an injected `stop_fn`); the
real end-to-end case (a real child process, SIGKILLed, and a real detached `python -m colab_runner.watcher`
subprocess that survives it and runs the real `stop` path against a fake `colab` CLI) is POSIX-only and lives in
RealSubprocessWatcherTest."""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from colab_runner import watcher
from colab_runner.watcher import pid_alive, spawn_detached_watcher, watch_and_stop
from tests.fakes import FakeClock, FakeColab, make, rec

POSIX = os.name == "posix"
HAS_PROC = Path("/proc").is_dir()
FAKE_COLAB = str(Path(__file__).with_name("fake_colab.py"))


# -- pid_alive ------------------------------------------------------------------------------------------------------


class PidAliveTest(unittest.TestCase):
    def test_this_process_is_alive(self):
        self.assertTrue(pid_alive(os.getpid()))

    def test_zero_and_negative_pids_are_never_alive(self):
        self.assertFalse(pid_alive(0))
        self.assertFalse(pid_alive(-1))
        self.assertFalse(pid_alive(-12345))

    def test_a_reaped_child_s_pid_is_dead(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=10)
        self.assertFalse(pid_alive(proc.pid))

    def test_process_lookup_error_is_dead(self):
        with mock.patch("colab_runner.watcher.os.kill", side_effect=ProcessLookupError()):
            self.assertFalse(pid_alive(999999))

    def test_permission_error_counts_as_alive(self):
        with mock.patch("colab_runner.watcher.os.kill", side_effect=PermissionError()):
            self.assertTrue(pid_alive(1))

    def test_an_unexpected_os_error_is_read_as_dead(self):
        with mock.patch("colab_runner.watcher.os.kill", side_effect=OSError("weird")):
            self.assertFalse(pid_alive(123))

    @unittest.skipUnless(POSIX and HAS_PROC, "zombie state is read from /proc (Linux)")
    def test_a_real_zombie_counts_as_dead(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            deadline = time.monotonic() + 10.0
            state = None
            while time.monotonic() < deadline:
                try:
                    text = Path("/proc/%d/stat" % proc.pid).read_text(encoding="utf-8")
                except OSError:
                    text = ""
                if text:
                    rparen = text.rfind(")")
                    state = text[rparen + 2:].split()[0] if rparen != -1 else None
                if state == "Z":
                    break
                time.sleep(0.02)
            self.assertEqual(state, "Z", "the child did not become a zombie in time")
            self.assertFalse(pid_alive(proc.pid))
        finally:
            proc.wait(timeout=10)

    def test_zombie_parsing_via_a_fake_proc_stat(self):
        """The /proc parsing itself, without depending on timing to catch a real zombie: a comm field that itself
        contains ") " (a nasty but legal process name) must not confuse the state-field lookup."""
        with tempfile.TemporaryDirectory() as tmp:
            template = str(Path(tmp) / "%d.stat")
            fake_proc = Path(template % 4242)
            fake_proc.write_text("4242 (weird ) name) Z 1 4242 4242 0 -1 ...\n", encoding="utf-8")
            with mock.patch("colab_runner.watcher._PROC_STAT", template):
                # os.kill is never reached: the zombie state short-circuits pid_alive before it
                with mock.patch("colab_runner.watcher.os.kill", side_effect=AssertionError("must not be called")):
                    self.assertFalse(pid_alive(4242))


# -- watch_and_stop ---------------------------------------------------------------------------------------------


def _never_called():
    raise AssertionError("stop_fn must not be called")


class WatchAndStopTest(unittest.TestCase):
    def test_marker_already_gone_is_a_clean_noop_stop_never_called(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            clock = FakeClock()
            result = watch_and_stop(
                os.getpid(), out_dir, poll_s=1.0, max_wait_s=10.0,
                stop_fn=_never_called, clock=clock.now, sleep=clock.sleep,
            )
            self.assertEqual(result, {"action": "noop", "reason": "session_already_closed"})
            self.assertFalse((out_dir / "watcher_result.json").exists())

    def test_marker_disappearing_mid_poll_is_a_noop_before_any_dead_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            marker = out_dir / "session_open.json"
            marker.write_text(json.dumps({"session": "s"}), encoding="utf-8")

            def sleep(_s):
                marker.unlink()  # the runner's own cleanup finishes between two polls

            result = watch_and_stop(
                os.getpid(), out_dir, poll_s=0.01, max_wait_s=5.0,
                stop_fn=_never_called, clock=time.monotonic, sleep=sleep,
            )
            self.assertEqual(result, {"action": "noop", "reason": "session_already_closed"})

    def test_max_wait_expiry_while_the_parent_is_alive_is_a_noop_and_never_touches_the_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            marker = out_dir / "session_open.json"
            marker.write_text(json.dumps({"session": "s"}), encoding="utf-8")
            clock = FakeClock()
            result = watch_and_stop(
                os.getpid(), out_dir, poll_s=1.0, max_wait_s=3.0,
                stop_fn=_never_called, clock=clock.now, sleep=clock.sleep,
            )
            self.assertEqual(result, {"action": "noop", "reason": "max_wait_expired"})
            self.assertTrue(marker.is_file())
            self.assertFalse((out_dir / "watcher_result.json").exists())

    @mock.patch("colab_runner.watcher.pid_alive", return_value=False)
    def test_dead_parent_with_marker_present_stops_on_the_first_attempt(self, _alive):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            marker = out_dir / "session_open.json"
            marker.write_text(json.dumps({"session": "s"}), encoding="utf-8")
            calls = []

            def stop_fn():
                calls.append(1)
                marker.unlink()
                return 0

            clock = FakeClock()
            result = watch_and_stop(4242, out_dir, stop_fn=stop_fn, clock=clock.now, sleep=clock.sleep)
            self.assertEqual(result, {"action": "stopped", "reason": "parent_dead", "attempts": 1, "rc": 0})
            self.assertEqual(len(calls), 1)

            written = json.loads((out_dir / "watcher_result.json").read_text(encoding="utf-8"))
            self.assertEqual(written, result)
            log_text = (out_dir / "watcher.log").read_text(encoding="utf-8")
            self.assertIn("attempt 1/2", log_text)  # retries defaults to 1 (2 possible attempts); only 1 was needed

    @mock.patch("colab_runner.watcher.pid_alive", return_value=False)
    def test_a_failed_first_attempt_is_retried_and_the_second_succeeds(self, _alive):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            marker = out_dir / "session_open.json"
            marker.write_text(json.dumps({"session": "s"}), encoding="utf-8")
            attempts = []

            def stop_fn():
                attempts.append(1)
                if len(attempts) == 1:
                    return 1  # rc != 0: the marker is also still there
                marker.unlink()
                return 0

            clock = FakeClock()
            result = watch_and_stop(4242, out_dir, retries=1, stop_fn=stop_fn, clock=clock.now, sleep=clock.sleep)
            self.assertEqual(result, {"action": "stopped", "reason": "parent_dead", "attempts": 2, "rc": 0})
            self.assertEqual(len(attempts), 2)
            log_text = (out_dir / "watcher.log").read_text(encoding="utf-8")
            self.assertIn("attempt 1/2", log_text)
            self.assertIn("attempt 2/2", log_text)

    @mock.patch("colab_runner.watcher.pid_alive", return_value=False)
    def test_both_attempts_failing_records_a_clean_failure(self, _alive):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            marker = out_dir / "session_open.json"
            marker.write_text(json.dumps({"session": "s"}), encoding="utf-8")
            attempts = []

            def stop_fn():
                attempts.append(1)
                return 1  # never confirms: the marker is never removed

            clock = FakeClock()
            result = watch_and_stop(4242, out_dir, retries=1, stop_fn=stop_fn, clock=clock.now, sleep=clock.sleep)
            self.assertEqual(result, {"action": "stop_failed", "reason": "parent_dead", "attempts": 2, "rc": 1})
            self.assertEqual(len(attempts), 2)
            self.assertTrue(marker.is_file())
            written = json.loads((out_dir / "watcher_result.json").read_text(encoding="utf-8"))
            self.assertEqual(written, result)

    @mock.patch("colab_runner.watcher.pid_alive", return_value=False)
    def test_zero_retries_means_exactly_one_attempt(self, _alive):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            marker = out_dir / "session_open.json"
            marker.write_text(json.dumps({"session": "s"}), encoding="utf-8")
            attempts = []

            def stop_fn():
                attempts.append(1)
                return 1

            clock = FakeClock()
            result = watch_and_stop(4242, out_dir, retries=0, stop_fn=stop_fn, clock=clock.now, sleep=clock.sleep)
            self.assertEqual(result, {"action": "stop_failed", "reason": "parent_dead", "attempts": 1, "rc": 1})
            self.assertEqual(len(attempts), 1)

    @mock.patch("colab_runner.watcher.pid_alive", return_value=False)
    def test_the_default_stop_fn_runs_stop_command_against_out_dir(self, _alive):
        """No `stop_fn` given: the watcher's own default calls colab_runner.__main__.stop_command."""
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            marker = out_dir / "session_open.json"
            marker.write_text(json.dumps({"session": "s"}), encoding="utf-8")

            def fake_stop_command(argv):
                self.assertEqual(argv, ["--out-dir", str(out_dir)])
                marker.unlink()
                return 0

            clock = FakeClock()
            with mock.patch("colab_runner.__main__.stop_command", side_effect=fake_stop_command):
                result = watch_and_stop(4242, out_dir, clock=clock.now, sleep=clock.sleep)
            self.assertEqual(result["action"], "stopped")

    def test_watcher_log_and_result_are_scrubbed(self):
        """A token or a home path in a stop_fn's error text never reaches watcher.log or watcher_result.json raw."""
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            marker = out_dir / "session_open.json"
            marker.write_text(json.dumps({"session": "s"}), encoding="utf-8")
            secret = "colab-runtime-proxy-token=" + ("a" * 40)

            def stop_fn():
                raise RuntimeError(secret)

            clock = FakeClock()
            with mock.patch("colab_runner.watcher.pid_alive", return_value=False):
                result = watch_and_stop(4242, out_dir, retries=0, stop_fn=stop_fn, clock=clock.now, sleep=clock.sleep)
            self.assertEqual(result["action"], "stop_failed")
            log_text = (out_dir / "watcher.log").read_text(encoding="utf-8")
            self.assertNotIn(secret, log_text)
            result_text = (out_dir / "watcher_result.json").read_text(encoding="utf-8")
            self.assertNotIn(secret, result_text)


# -- spawn_detached_watcher (argv/kwargs only; the real subprocess case is below) -----------------------------------


class SpawnDetachedWatcherTest(unittest.TestCase):
    def test_spawns_with_the_documented_argv_and_kwargs(self):
        with mock.patch("colab_runner.watcher.subprocess.Popen") as popen:
            popen.return_value = mock.Mock()
            proc = spawn_detached_watcher(4242, "/tmp/out-dir", poll_s=5.0, max_wait_s=120.0)
        self.assertIs(proc, popen.return_value)
        self.assertEqual(popen.call_count, 1)
        (cmd,), kwargs = popen.call_args
        self.assertEqual(cmd, [
            sys.executable, "-m", "colab_runner.watcher",
            "--parent-pid", "4242", "--out-dir", str(Path("/tmp/out-dir")),
            "--poll-s", "5.0", "--max-wait-s", "120.0",
        ])
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertTrue(kwargs["close_fds"])
        self.assertTrue(kwargs["start_new_session"])


# -- the CLI entrypoint (python -m colab_runner.watcher) -------------------------------------------------------


class WatcherCliMainTest(unittest.TestCase):
    def test_main_parses_argv_and_calls_watch_and_stop(self):
        with mock.patch(
            "colab_runner.watcher.watch_and_stop",
            return_value={"action": "noop", "reason": "session_already_closed"},
        ) as wns:
            rc = watcher.main(["--parent-pid", "123", "--out-dir", "/tmp/x", "--poll-s", "0.5", "--max-wait-s", "10"])
        self.assertEqual(rc, 0)
        wns.assert_called_once()
        args, kwargs = wns.call_args
        self.assertEqual(args[0], 123)
        self.assertEqual(Path(args[1]), Path("/tmp/x"))
        self.assertEqual(kwargs["poll_s"], 0.5)
        self.assertEqual(kwargs["max_wait_s"], 10.0)
        self.assertEqual(kwargs["retries"], 1)

    def test_main_returns_1_when_the_stop_failed(self):
        with mock.patch("colab_runner.watcher.watch_and_stop", return_value={"action": "stop_failed"}):
            rc = watcher.main(["--parent-pid", "1", "--out-dir", "/tmp/x"])
        self.assertEqual(rc, 1)


# -- wiring into Runner.run and the `run` CLI --------------------------------------------------------------------


class RunnerDetachWatcherWiringTest(unittest.TestCase):
    def test_off_by_default_nothing_is_spawned(self):
        with tempfile.TemporaryDirectory() as tmp:
            colab = FakeColab(polls=lambda n, env: rec(rc=0))
            runner, _ = make(colab, tmp)
            with mock.patch("colab_runner.watcher.spawn_detached_watcher") as spawn:
                res = runner.run(script="/content/x.sh", wall_s=3600)
            self.assertEqual(res.reason, "done")
            spawn.assert_not_called()

    def test_detach_watcher_true_spawns_one_right_after_the_marker_with_this_process_as_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            colab = FakeColab(polls=lambda n, env: rec(rc=0))
            runner, _ = make(colab, tmp)
            with mock.patch("colab_runner.watcher.spawn_detached_watcher") as spawn:
                spawn.return_value = mock.Mock(pid=999)
                res = runner.run(script="/content/x.sh", wall_s=3600, detach_watcher=True)
            self.assertEqual(res.reason, "done")
            spawn.assert_called_once()
            args, _ = spawn.call_args
            self.assertEqual(args[0], os.getpid())
            self.assertEqual(Path(args[1]), runner.out_dir)

    def test_a_watcher_spawn_failure_is_logged_and_never_fails_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            colab = FakeColab(polls=lambda n, env: rec(rc=0))
            log: list[str] = []
            runner, _ = make(colab, tmp, log=log.append)
            with mock.patch("colab_runner.watcher.spawn_detached_watcher", side_effect=OSError("no such binary")):
                res = runner.run(script="/content/x.sh", wall_s=3600, detach_watcher=True)
            self.assertEqual(res.reason, "done")
            self.assertTrue(any("detached watcher not spawned" in ln for ln in log))


class RunCommandDetachWatcherFlagTest(unittest.TestCase):
    def test_flag_defaults_to_false(self):
        from colab_runner.__main__ import _run_parser

        args = _run_parser().parse_args([
            "--session", "s", "--out-dir", "/x", "--hold-s", "1", "--wall-s", "10",
            "--max-rate", "1", "--cap", "5", "--cleanup-bound-s", "10",
        ])
        self.assertFalse(args.detach_watcher)

    def test_flag_is_true_when_passed(self):
        from colab_runner.__main__ import _run_parser

        args = _run_parser().parse_args([
            "--session", "s", "--out-dir", "/x", "--hold-s", "1", "--wall-s", "10",
            "--max-rate", "1", "--cap", "5", "--cleanup-bound-s", "10", "--detach-watcher",
        ])
        self.assertTrue(args.detach_watcher)

    def test_run_command_passes_the_flag_through_to_runner_run(self):
        from colab_runner import __main__ as m
        from colab_runner.runner import RunResult

        captured = {}

        class _FakeRunner:
            def __init__(self, *a, **kw):
                pass

            def run(self, **kw):
                captured.update(kw)
                return RunResult("done", stopped=True)

        with mock.patch.object(m, "Runner", _FakeRunner), mock.patch.object(m, "cli_from_env", return_value=object()):
            code = m.run_command([
                "--session", "s", "--out-dir", "/x", "--hold-s", "1", "--wall-s", "10",
                "--max-rate", "1", "--cap", "5", "--cleanup-bound-s", "10", "--detach-watcher",
            ])
        self.assertEqual(code, 0)
        self.assertTrue(captured.get("detach_watcher"))

    def test_run_command_without_the_flag_passes_false(self):
        from colab_runner import __main__ as m
        from colab_runner.runner import RunResult

        captured = {}

        class _FakeRunner:
            def __init__(self, *a, **kw):
                pass

            def run(self, **kw):
                captured.update(kw)
                return RunResult("done", stopped=True)

        with mock.patch.object(m, "Runner", _FakeRunner), mock.patch.object(m, "cli_from_env", return_value=object()):
            code = m.run_command([
                "--session", "s", "--out-dir", "/x", "--hold-s", "1", "--wall-s", "10",
                "--max-rate", "1", "--cap", "5", "--cleanup-bound-s", "10",
            ])
        self.assertEqual(code, 0)
        self.assertFalse(captured.get("detach_watcher"))


# -- the real thing: a real child, SIGKILLed, a real detached watcher subprocess that survives it -------------------


@unittest.skipUnless(POSIX, "SIGKILL and os.kill(pid, 0) are POSIX-only")
class RealSubprocessWatcherTest(unittest.TestCase):
    def test_detached_watcher_survives_sigkill_and_stops_the_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            state_dir = Path(tmp) / "fake_colab_state"
            marker = out_dir / "session_open.json"
            marker.write_text(
                json.dumps({"session": "sess-1", "job": "job", "content": "/content"}), encoding="utf-8",
            )

            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(300)"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            watcher_proc = None
            try:
                self.assertTrue(pid_alive(child.pid))

                env_patch = {
                    "COLAB_RUNNER_CLI": shlex.join([sys.executable, FAKE_COLAB]),
                    "FAKE_COLAB_STATE": str(state_dir),
                }
                with mock.patch.dict(os.environ, env_patch):
                    watcher_proc = spawn_detached_watcher(child.pid, out_dir, poll_s=0.2, max_wait_s=30.0)

                # the lane process is killed outright: no chance for its own finally/stop to run
                os.kill(child.pid, signal.SIGKILL)
                child.wait(timeout=10)

                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline and marker.is_file():
                    time.sleep(0.1)
                self.assertFalse(marker.is_file(), "the detached watcher should have removed session_open.json")

                result_path = out_dir / "watcher_result.json"
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline and not result_path.is_file():
                    time.sleep(0.1)
                self.assertTrue(result_path.is_file())
                result = json.loads(result_path.read_text(encoding="utf-8"))
                self.assertEqual(result["action"], "stopped")
                self.assertEqual(result["reason"], "parent_dead")
                self.assertEqual(result["rc"], 0)

                self.assertTrue((out_dir / "watcher.log").is_file())
                self.assertTrue((out_dir / "stop_confirmed.json").is_file())

                argv_log = state_dir / "argv.log"
                self.assertTrue(argv_log.is_file())
                logged = [json.loads(ln) for ln in argv_log.read_text(encoding="utf-8").splitlines()]
                self.assertTrue(any(a[:1] == ["stop"] and "sess-1" in a for a in logged))
            finally:
                if watcher_proc is not None:
                    try:
                        watcher_proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        watcher_proc.kill()
                        watcher_proc.wait(timeout=5)
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
