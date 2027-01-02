"""Tests for horizontal multi-VM task sharding (`colab_runner shard plan | run | merge`)."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from colab_runner.__main__ import main
from colab_runner.errors import Refused
from colab_runner.shard import merge_shard_outputs, plan_shards, run_shards


def _init_mini_repo(root: Path) -> tuple[Path, Path]:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    worker = root / "worker.py"
    worker.write_text(
        "\n".join([
            "import json, os",
            "idx = int(os.environ['COLAB_SHARD_INDEX'])",
            "total = int(os.environ['COLAB_SHARD_TOTAL'])",
            "dtype = os.environ['COLAB_SHARD_DTYPE']",
            "lines = [l.strip() for l in open('items.jsonl', encoding='utf-8') if l.strip()]",
            "mine = [json.loads(l) for i, l in enumerate(lines) if i % total == idx]",
            "with open('results.jsonl', 'w', encoding='utf-8') as out:",
            "    for row in mine:",
            "        out.write(json.dumps({'id': row['id'], 'shard': idx, 'dtype': dtype, 'val': row['v'] * 2}) + '\\n')",
        ]) + "\n",
        encoding="utf-8",
    )
    items = root / "items.jsonl"
    items.write_text(
        "\n".join(json.dumps({"id": f"item-{i}", "v": i + 1}) for i in range(6)) + "\n",
        encoding="utf-8",
    )
    spec = root / "window.toml"
    spec.write_text(
        "\n".join([
            "schema_version = 1",
            "[project]",
            'repo = "mcp-tool-shop-org/test-shard"',
            'study = "t4-shard-test"',
            'job = "batch"',
            "[compute]",
            'card = "T4"',
            'shape = "standard"',
            "max_rate = 1.5",
            "cap = 4.0",
            "wall_s = 600",
            "[inputs]",
            'root = "."',
            "files = [",
            '  { src = "worker.py", dst = "worker.py" },',
            '  { src = "items.jsonl", dst = "items.jsonl" },',
            "]",
            "[job]",
            "setup = []",
            'run = ["python3 worker.py"]',
            'cpu_dry_run = ["python3 worker.py"]',
            "[outputs]",
            'collect = ["results.jsonl"]',
        ]) + "\n",
        encoding="utf-8",
    )
    return spec, items


class ShardTest(unittest.TestCase):
    def test_plan_clamps_t4_workers_to_pool_ceiling_and_sets_fp16_vs_bf16(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            spec, items = _init_mini_repo(root)
            out = Path(td) / "plan_out"

            plan_t4 = plan_shards(spec, out, shards=4, workers=8, card="T4", cap=6.0, max_rate=1.5, input_path=items)
            self.assertEqual(plan_t4["card"], "T4")
            self.assertEqual(plan_t4["shape"], "standard")
            self.assertEqual(plan_t4["recommended_dtype"], "fp16")
            self.assertEqual(plan_t4["workers"], 2)  # T4 pool_ceiling = 2
            self.assertEqual(plan_t4["total_items"], 6)
            self.assertEqual([s["item_count"] for s in plan_t4["shards"]], [2, 2, 1, 1])
            self.assertEqual(plan_t4["cap_per_shard"], 1.5)

            plan_l4 = plan_shards(spec, Path(td) / "plan_l4", shards=3, card="L4", cap=6.0, max_rate=2.0)
            self.assertEqual(plan_l4["recommended_dtype"], "bf16")
            self.assertEqual(plan_l4["workers"], 3)

    def test_run_dry_local_cpu_merge_and_resume_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            spec, items = _init_mini_repo(root)

            # 1. Dry-run via CLI ($0.00)
            dry_out = Path(td) / "dry"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(["shard", "run", "--spec", str(spec), "--out-dir", str(dry_out), "--shards", "2", "--dry"])
            self.assertEqual(rc, 0)
            self.assertIn("SHARD_END card=T4 shards=2 workers=2 done=2 failed=0", buf.getvalue())

            # 2. Local-CPU real 2-shard parallel run + auto-merge ($0.00)
            cpu_out = Path(td) / "cpu"
            summary = run_shards(
                spec,
                cpu_out,
                shards=2,
                workers=2,
                card="T4",
                cap=4.0,
                max_rate=1.5,
                input_path=items,
                local_cpu=True,
                merge_output="results.jsonl",
            )
            self.assertEqual(summary["exit_code"], 0)
            self.assertEqual(summary["done"], 2)
            self.assertEqual(summary["resumed_count"], 0)
            self.assertTrue(summary["all_stopped_confirmed"])
            self.assertIsNotNone(summary["merged"])
            self.assertEqual(summary["merged"]["record_count"], 6)

            merged_path = Path(summary["merged"]["dest"])
            rows = [json.loads(line) for line in merged_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(rows), 6)
            self.assertEqual(sorted(r["id"] for r in rows), [f"item-{i}" for i in range(6)])
            self.assertEqual({r["shard"] for r in rows}, {0, 1})
            self.assertEqual({r["dtype"] for r in rows}, {"fp16"})

            # 3. Resume skips both already-done shards cleanly
            resumed = run_shards(
                spec,
                cpu_out,
                shards=2,
                workers=2,
                card="T4",
                cap=4.0,
                max_rate=1.5,
                local_cpu=True,
                resume=True,
                merge_output="results.jsonl",
            )
            self.assertEqual(resumed["resumed_count"], 2)
            self.assertEqual(resumed["done"], 2)

    def test_refusals_for_live_missing_cap_and_incomplete_merge(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            spec, _ = _init_mini_repo(root)
            out = Path(td) / "live_refuse"

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = main(["shard", "run", "--spec", str(spec), "--out-dir", str(out), "--shards", "2", "--card", "T4"])
            self.assertEqual(rc, 1)
            self.assertIn("CAP_REQUIRED", err.getvalue())

            plan_out = Path(td) / "incomplete"
            plan_shards(spec, plan_out, shards=2, card="T4", cap=4.0, max_rate=1.5)
            with self.assertRaises(Refused) as ctx:
                merge_shard_outputs(plan_out, "results.jsonl")
            self.assertEqual(ctx.exception.code, "SHARD_MERGE_INCOMPLETE")

    def test_cli_plan_merge_json_arrays_partial_and_validation_edges(self):
        from colab_runner.cards import resolve_card
        from colab_runner.shard import recommended_dtype_for_card

        self.assertEqual(recommended_dtype_for_card(resolve_card("CPU")), "fp32")
        self.assertEqual(recommended_dtype_for_card(resolve_card("V6E1")), "bf16")
        self.assertEqual(recommended_dtype_for_card(resolve_card("T4")), "fp16")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            spec, _ = _init_mini_repo(root)

            # JSON list input + CLI `shard plan`
            json_in = root / "items.json"
            json_in.write_text(json.dumps([{"id": "a"}, {"id": "b"}, {"id": "c"}]), encoding="utf-8")
            plan_dir = Path(td) / "cli_plan"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main([
                    "shard", "plan", "--spec", str(spec), "--out-dir", str(plan_dir),
                    "--shards", "2", "--card", "T4", "--input", str(json_in),
                ])
            self.assertEqual(rc, 0)
            self.assertIn("SHARD_PLAN_OK card=T4 shape=standard dtype=fp16 shards=2 workers=2", buf.getvalue())

            # CLI validation refusals
            for bad_argv, expected_code in [
                (["shard", "merge", "--out-dir", str(plan_dir)], "SHARD_OUTPUT_INVALID"),
                (["shard", "plan", "--out-dir", str(plan_dir)], "SPEC_NOT_FOUND"),
                (["shard", "plan", "--spec", str(spec), "--out-dir", str(plan_dir), "--shards", "1001"], "SHARD_COUNT_INVALID"),
                (["shard", "run", "--spec", str(spec), "--out-dir", str(plan_dir), "--cap", "2.0"], "MAX_RATE_REQUIRED"),
            ]:
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    rc = main(bad_argv)
                self.assertEqual(rc, 1)
                self.assertIn(expected_code, err.getvalue())

            # Invalid input files & invalid relative output paths
            missing_in = root / "does_not_exist.jsonl"
            with self.assertRaises(Refused) as c1:
                plan_shards(spec, plan_dir, shards=2, input_path=missing_in)
            self.assertEqual(c1.exception.code, "SHARD_INPUT_INVALID")

            empty_in = root / "empty.jsonl"
            empty_in.write_text("\n\n", encoding="utf-8")
            with self.assertRaises(Refused) as c2:
                plan_shards(spec, plan_dir, shards=2, input_path=empty_in)
            self.assertEqual(c2.exception.code, "SHARD_INPUT_INVALID")

            bad_json = root / "bad.json"
            bad_json.write_text("{not-json", encoding="utf-8")
            with self.assertRaises(Refused) as c3:
                plan_shards(spec, plan_dir, shards=2, input_path=bad_json)
            self.assertEqual(c3.exception.code, "SHARD_INPUT_INVALID")

            empty_list = root / "empty_list.json"
            empty_list.write_text("[]", encoding="utf-8")
            with self.assertRaises(Refused) as c4:
                plan_shards(spec, plan_dir, shards=2, input_path=empty_list)
            self.assertEqual(c4.exception.code, "SHARD_INPUT_INVALID")

            with self.assertRaises(Refused) as c5:
                merge_shard_outputs(plan_dir, "../escape.jsonl")
            self.assertEqual(c5.exception.code, "SHARD_OUTPUT_INVALID")

            with self.assertRaises(Refused) as c6:
                merge_shard_outputs(Path(td) / "no_plan", "out.jsonl")
            self.assertEqual(c6.exception.code, "STATUS_DIR_MISSING")

            # Merge JSON array outputs across partial shards via CLI `--allow-partial`
            s0 = plan_dir / "shards" / "shard_00"
            (s0 / "collected").mkdir(parents=True, exist_ok=True)
            (s0 / "outcome.json").write_text(
                json.dumps({"status": "done", "session_stopped_confirmed": True}), encoding="utf-8",
            )
            (s0 / "collected" / "arr.json").write_text(json.dumps([{"k": 1}, {"k": 2}]), encoding="utf-8")

            m_buf = io.StringIO()
            dest = Path(td) / "merged_arr.json"
            with contextlib.redirect_stdout(m_buf):
                rc = main([
                    "shard", "merge", "--out-dir", str(plan_dir),
                    "--output", "arr.json", "--dest", str(dest), "--allow-partial",
                ])
            self.assertEqual(rc, 0)
            self.assertIn("SHARD_MERGED", m_buf.getvalue())
            self.assertEqual(json.loads(dest.read_text(encoding="utf-8")), [{"k": 1}, {"k": 2}])

            # Malformed JSON output inside shard raises SHARD_INPUT_INVALID
            (s0 / "collected" / "bad.json").write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(Refused) as c7:
                merge_shard_outputs(plan_dir, "bad.json", allow_partial=True)
            self.assertEqual(c7.exception.code, "SHARD_INPUT_INVALID")

    def test_run_shards_records_unexpected_worker_exception_and_writes_summary(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            spec, _ = _init_mini_repo(root)
            out = Path(td) / "err_shards"

            def _fake_launch(_spec, shard_out, **kw):
                if Path(shard_out).name == "shard_00":
                    raise RuntimeError("worker exploded")
                return {
                    "status": "done",
                    "spend_ccu": 0.25,
                    "session_stopped_confirmed": True,
                    "exit_code": 0,
                }

            with mock.patch("colab_runner.shard.launch_window", side_effect=_fake_launch):
                summary = run_shards(
                    spec, out, shards=2, workers=2, card="T4", cap=4.0, max_rate=1.5, local_cpu=True,
                )

            self.assertTrue((out / "shard_summary.json").is_file())
            self.assertEqual(summary["shards_total"], 2)
            self.assertEqual(summary["done"], 1)
            self.assertEqual(summary["failed"], 1)
            self.assertEqual(summary["spend_ccu_total"], 0.25)
            self.assertTrue(summary["all_stopped_confirmed"])
            self.assertEqual(summary["exit_code"], 2)
            by_id = {r["shard_id"]: r for r in summary["shards"]}
            self.assertEqual(by_id["shard_00"]["status"], "error")
            self.assertIn("RuntimeError: worker exploded", by_id["shard_00"]["error"])
            self.assertEqual(by_id["shard_01"]["status"], "done")

    def test_run_shards_signal_stop_event_cancels_remaining_and_restores_handlers(self):
        import signal
        import threading
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            spec, _ = _init_mini_repo(root)

            # Pre-set stop_event prevents launching any shard VMs
            stop_ev = threading.Event()
            stop_ev.set()
            calls = []
            out = Path(td) / "int_preset"
            with mock.patch("colab_runner.shard.launch_window", side_effect=lambda *a, **k: calls.append(a)):
                summary = run_shards(
                    spec, out, shards=2, workers=1, card="T4", cap=4.0, max_rate=1.5,
                    local_cpu=True, stop_event=stop_ev,
                )
            self.assertEqual(calls, [])
            self.assertTrue(summary["interrupted"])
            self.assertEqual(summary["done"], 0)
            self.assertEqual(summary["failed"], 2)
            self.assertEqual(summary["exit_code"], 130)
            self.assertTrue(all(r["status"] == "interrupted" for r in summary["shards"]))

            # SIGTERM delivered while shard_00 runs stops shard_01 from launching & restores handler
            prev_term = signal.getsignal(signal.SIGTERM)
            launched = []

            def _trigger_term(_spec, shard_out, **kw):
                launched.append(Path(shard_out).name)
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
                return {
                    "status": "interrupted",
                    "spend_ccu": 0.1,
                    "session_stopped_confirmed": True,
                    "exit_code": 2,
                }

            out2 = Path(td) / "int_sig"
            with mock.patch("colab_runner.shard.launch_window", side_effect=_trigger_term):
                s2 = run_shards(
                    spec, out2, shards=2, workers=1, card="T4", cap=4.0, max_rate=1.5, local_cpu=True,
                )
            self.assertEqual(signal.getsignal(signal.SIGTERM), prev_term)
            self.assertEqual(launched, ["shard_00"])
            self.assertTrue(s2["interrupted"])
            self.assertEqual(s2["interrupted_signal"], signal.SIGTERM)
            self.assertEqual(s2["exit_code"], 130)

    def test_run_shards_catches_run_interrupted_and_tracks_unconfirmed_stop(self):
        import signal
        from unittest import mock

        from colab_runner.runner import RunInterrupted

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            spec, _ = _init_mini_repo(root)
            out = Path(td) / "int_unconfirmed"

            def _raise_int(_spec, shard_out, **kw):
                p = Path(shard_out)
                p.mkdir(parents=True, exist_ok=True)
                (p / "session_open.json").write_text('{"session":"s1"}', encoding="utf-8")
                raise RunInterrupted(signal.SIGTERM)

            with mock.patch("colab_runner.shard.launch_window", side_effect=_raise_int):
                summary = run_shards(
                    spec, out, shards=2, workers=1, card="T4", cap=4.0, max_rate=1.5, local_cpu=True,
                )
            self.assertTrue(summary["interrupted"])
            self.assertFalse(summary["all_stopped_confirmed"])
            self.assertEqual(summary["exit_code"], 2)
            by_id = {r["shard_id"]: r for r in summary["shards"]}
            self.assertEqual(by_id["shard_00"]["status"], "interrupted")
            self.assertFalse(by_id["shard_00"]["session_stopped_confirmed"])
            self.assertEqual(by_id["shard_01"]["status"], "interrupted")
            self.assertTrue(by_id["shard_01"]["session_stopped_confirmed"])

    def test_run_shards_exception_reads_outcome_json_and_handles_future_result_error(self):
        from concurrent.futures import Future
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            spec, _ = _init_mini_repo(root)
            out = Path(td) / "exc_outcome"

            def _boom_with_outcomes(_spec, shard_out, **kw):
                p = Path(shard_out)
                p.mkdir(parents=True, exist_ok=True)
                if p.name == "shard_00":
                    (p / "outcome.json").write_text(
                        json.dumps({"spend_ccu": 0.4, "session_stopped_confirmed": True}),
                        encoding="utf-8",
                    )
                    raise RuntimeError("boom after valid outcome")
                (p / "outcome.json").write_text("{corrupt", encoding="utf-8")
                (p / "session_open.json").write_text('{"session":"s1"}', encoding="utf-8")
                raise RuntimeError("boom after corrupt outcome")

            with mock.patch("colab_runner.shard.launch_window", side_effect=_boom_with_outcomes):
                summary = run_shards(
                    spec, out, shards=2, workers=2, card="T4", cap=4.0, max_rate=1.5, local_cpu=True,
                )
            by_id = {r["shard_id"]: r for r in summary["shards"]}
            self.assertEqual(by_id["shard_00"]["spend_ccu"], 0.4)
            self.assertTrue(by_id["shard_00"]["session_stopped_confirmed"])
            self.assertEqual(by_id["shard_01"]["spend_ccu"], 0.0)
            self.assertFalse(by_id["shard_01"]["session_stopped_confirmed"])

            # fut.result() raising unexpectedly is still captured in shard_summary.json
            bad_fut = Future()
            bad_fut.set_exception(RuntimeError("future result exploded"))
            out2 = Path(td) / "fut_exc"
            with mock.patch("colab_runner.shard.ThreadPoolExecutor") as mock_pool, \
                    mock.patch("colab_runner.shard.as_completed", side_effect=lambda futs: list(futs)):
                mock_pool.return_value.__enter__.return_value.submit.return_value = bad_fut
                s2 = run_shards(
                    spec, out2, shards=1, workers=1, card="T4", cap=4.0, max_rate=1.5, local_cpu=True,
                )
            self.assertEqual(s2["failed"], 1)
            self.assertEqual(s2["shards"][0]["status"], "error")
            self.assertIn("future result exploded", s2["shards"][0]["error"])

    def test_resume_archives_failed_shard_and_relaunches_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            spec, items = _init_mini_repo(root)
            out = Path(td) / "partial_resume"

            # Seed shard_00 as done and shard_01 as previously failed (non-empty, stop confirmed)
            plan_shards(spec, out, shards=2, workers=2, card="T4", cap=4.0, max_rate=1.5, input_path=items)
            s0 = out / "shards" / "shard_00"
            (s0 / "collected").mkdir(parents=True, exist_ok=True)
            (s0 / "outcome.json").write_text(
                json.dumps({"status": "done", "spend_ccu": 0.2, "session_stopped_confirmed": True}),
                encoding="utf-8",
            )
            (s0 / "collected" / "results.jsonl").write_text(
                "\n".join(json.dumps({"id": f"item-{i}", "shard": 0}) for i in (0, 2, 4)) + "\n",
                encoding="utf-8",
            )

            s1 = out / "shards" / "shard_01"
            s1.mkdir(parents=True, exist_ok=True)
            (s1 / "outcome.json").write_text(
                json.dumps({"status": "failed", "spend_ccu": 0.1, "session_stopped_confirmed": True}),
                encoding="utf-8",
            )
            (s1 / "stale.log").write_text("prior attempt output\n", encoding="utf-8")

            # Without resume=True, non-empty shard_01 is still refused with OUT_DIR_NOT_EMPTY
            no_resume = run_shards(
                spec, out, shards=2, workers=2, card="T4", cap=4.0, max_rate=1.5, local_cpu=True, resume=False,
            )
            by_id_nr = {r["shard_id"]: r for r in no_resume["shards"]}
            self.assertEqual(by_id_nr["shard_01"]["status"], "refused")
            self.assertIn("OUT_DIR_NOT_EMPTY", by_id_nr["shard_01"]["error"])
            self.assertFalse((out / "attempts").exists())

            # With resume=True, shard_00 is skipped, shard_01 is archived to attempts/shard_01.attempt_01 and succeeds
            logs: list[str] = []
            resumed = run_shards(
                spec, out, shards=2, workers=2, card="T4", cap=4.0, max_rate=1.5,
                local_cpu=True, resume=True, merge_output="results.jsonl", log=logs.append,
            )
            self.assertEqual(resumed["exit_code"], 0)
            self.assertEqual(resumed["done"], 2)
            self.assertEqual(resumed["resumed_count"], 1)
            self.assertTrue(resumed["all_stopped_confirmed"])
            self.assertIsNotNone(resumed["merged"])
            self.assertEqual(resumed["merged"]["record_count"], 6)
            attempt1 = out / "attempts" / "shard_01.attempt_01"
            self.assertTrue((attempt1 / "stale.log").is_file())
            self.assertTrue(any("archived unfinished shard_01" in m for m in logs))

            # Second failure + resume increments to attempt_02
            (s1 / "outcome.json").write_text(
                json.dumps({"status": "cap", "spend_ccu": 0.3, "session_stopped_confirmed": True}),
                encoding="utf-8",
            )
            resumed2 = run_shards(
                spec, out, shards=2, workers=2, card="T4", cap=4.0, max_rate=1.5, local_cpu=True, resume=True,
            )
            self.assertEqual(resumed2["exit_code"], 0)
            self.assertTrue((out / "attempts" / "shard_01.attempt_02" / "outcome.json").is_file())

    def test_resume_refuses_unconfirmed_open_or_pending_shard_and_handles_empty_dir(self):
        from colab_runner.shard import _archive_failed_shard_dir

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            spec, _ = _init_mini_repo(root)
            out = Path(td) / "unconfirmed"
            plan_shards(spec, out, shards=2, workers=2, card="T4", cap=4.0, max_rate=1.5)

            # Non-existent or empty dir returns None without creating attempts/
            s0 = out / "shards" / "shard_00"
            self.assertIsNone(_archive_failed_shard_dir(out, "shard_00", s0))
            s0.mkdir(parents=True, exist_ok=True)
            self.assertIsNone(_archive_failed_shard_dir(out, "shard_00", s0))

            # session_open.json or stop_pending.json blocks archiving and reports unconfirmed stop
            (s0 / "session_open.json").write_text('{"session":"s0"}', encoding="utf-8")
            s1 = out / "shards" / "shard_01"
            s1.mkdir(parents=True, exist_ok=True)
            (s1 / "stop_pending.json").write_text('{"session":"s1"}', encoding="utf-8")

            summary = run_shards(
                spec, out, shards=2, workers=2, card="T4", cap=4.0, max_rate=1.5, local_cpu=True, resume=True,
            )
            self.assertEqual(summary["done"], 0)
            self.assertEqual(summary["failed"], 2)
            self.assertFalse(summary["all_stopped_confirmed"])
            for rec in summary["shards"]:
                self.assertEqual(rec["status"], "refused")
                self.assertFalse(rec["session_stopped_confirmed"])
                self.assertIn("SHARD_STOP_UNCONFIRMED", rec["error"])
            self.assertTrue((s0 / "session_open.json").is_file())
            self.assertTrue((s1 / "stop_pending.json").is_file())
            self.assertFalse((out / "attempts").exists())


if __name__ == "__main__":
    unittest.main()
