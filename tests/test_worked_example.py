"""End-to-end worked example tests: merchant-league seats, and the quiet-setup/per-unit-progress example."""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from colab_runner.__main__ import main

EXAMPLE_DIR = Path(__file__).resolve().parents[1] / "examples" / "merchant_league_seats"
EXAMPLE_SPEC = EXAMPLE_DIR / "colab-window.toml"

QUIET_EXAMPLE_DIR = Path(__file__).resolve().parents[1] / "examples" / "quiet_setup_per_unit"
QUIET_EXAMPLE_SPEC = QUIET_EXAMPLE_DIR / "colab-window.toml"

TPU_EXAMPLE_DIR = Path(__file__).resolve().parents[1] / "examples" / "tpu_v6e_batched_eval"
TPU_EXAMPLE_SPEC = TPU_EXAMPLE_DIR / "colab-window.toml"

L4_EXAMPLE_DIR = Path(__file__).resolve().parents[1] / "examples" / "l4_perturbation_hardening"
L4_EXAMPLE_SPEC = L4_EXAMPLE_DIR / "colab-window.toml"

REPRO_EXAMPLE_DIR = Path(__file__).resolve().parents[1] / "examples" / "repo_repro_audit"
REPRO_EXAMPLE_SPEC = REPRO_EXAMPLE_DIR / "colab-window.toml"

MULTI_POOL_QUEUE_SPEC = Path(__file__).resolve().parents[1] / "examples" / "multi_pool_queue.toml"


class WorkedExampleTest(unittest.TestCase):
    def test_merchant_league_worked_example_dry_smoke_t4_and_local_cpu(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Item 25: proposed smoke spec on T4 (180s wall, cap 2.5, max_rate 1.5) -> min_vram=14000 + open phase bound
            smoke_dry = root / "smoke-t4-dry"
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = main([
                    "launch", "--spec", str(EXAMPLE_SPEC), "--out-dir", str(smoke_dry), "--dry",
                    "--card", "T4", "--shape", "standard", "--max-rate", "1.5", "--wall-s", "180", "--cap", "2.5",
                ])
            self.assertEqual(rc, 0, err.getvalue())
            self.assertIn("DRY_RUN_OK", out.getvalue())
            self.assertIn("open_phase_bound_s:", out.getvalue())
            self.assertIn("unbounded until stop --out-dir", out.getvalue())
            plan = json.loads((smoke_dry / "dry_run_plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan["card"], "T4")
            self.assertEqual(plan["min_vram_mib"], 14000)
            self.assertGreaterEqual(plan["budget"]["cleanup_bound_s"], 1376.0)
            self.assertLessEqual(plan["budget"]["worst_case_total_spend"], 2.5)
            self.assertEqual(len(plan["staged_files"]), 4)

            # Item 25: `run_seats.py --mode gpu-live` with `CR_SMOKE_STUB=1` runs without external model server
            smoke_work = root / "smoke_work"
            smoke_out = root / "smoke_out"
            smoke_work.mkdir()
            for fname in ("seats.json", "wrapper.md", "response_schema.json", "run_seats.py"):
                (smoke_work / fname).write_text((EXAMPLE_DIR / fname).read_text(encoding="utf-8"), encoding="utf-8")
            env = dict(os.environ, CR_WORK_DIR=str(smoke_work), CR_OUT_DIR=str(smoke_out), CR_SMOKE_STUB="1")
            proc = subprocess.run(
                [sys.executable, str(smoke_work / "run_seats.py"), "--mode", "gpu-live", "--cap-gpu-secs", "120.2"],
                cwd=str(smoke_work), env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            smoke_sum = json.loads((smoke_work / "turn_summary.json").read_text(encoding="utf-8"))
            self.assertTrue(smoke_sum.get("smoke_stub"))

            if os.name != "posix":
                self.skipTest("local-cpu VM execution requires POSIX bash/nohup")

            cpu_dir = root / "ml-cpu"
            out2, err2 = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
                rc2 = main([
                    "launch", "--spec", str(EXAMPLE_SPEC), "--out-dir", str(cpu_dir), "--local-cpu", "--quiet",
                ])
            self.assertEqual(rc2, 0, err2.getvalue())
            self.assertIn("LAUNCH_END status=done", out2.getvalue())

            outcome = json.loads((cpu_dir / "outcome.json").read_text(encoding="utf-8"))
            self.assertEqual(outcome["status"], "done")
            self.assertEqual(outcome["card"], "CPU")
            self.assertTrue(outcome["session_stopped_confirmed"])
            self.assertEqual(outcome["spend_basis"], "cpu_configured_rate_x_elapsed")
            self.assertIn("from-seat", outcome["collected_outputs"])
            self.assertEqual(outcome["missing_outputs"], [])
            self.assertTrue((cpu_dir / "_local_vm_content" / "league_turn_01_out" / "from-seat.tar.part0000").is_file())

            summary = json.loads((cpu_dir / "collected" / "turn_summary.json").read_text(encoding="utf-8"))
            guilds = [s["guild"] for s in summary["seats"]]
            self.assertEqual(guilds, ["Foresters", "Saltworks", "Smiths", "Weavers"])
            for guild in guilds:
                reply = json.loads((cpu_dir / "collected" / "from-seat" / f"{guild}.json").read_text(encoding="utf-8"))
                self.assertEqual(reply["guild"], guild)

            # Fix-2 proof: directory output holding a text file with a fake proxy-token URL stays `done` and scrubs cleanly.
            from tests.test_tokens import fake_tokens

            proxy_tok = fake_tokens()["proxy"]
            ex_copy = root / "ex_proxy"
            (ex_copy / ".git").mkdir(parents=True)
            for fname in ("colab-window.toml", "wrapper.md", "response_schema.json", "run_seats.py"):
                (ex_copy / fname).write_text((EXAMPLE_DIR / fname).read_text(encoding="utf-8"), encoding="utf-8")
            seats_obj = json.loads((EXAMPLE_DIR / "seats.json").read_text(encoding="utf-8"))
            seats_obj["seats"][0]["note"] = f"https://colab.example/p?colab-runtime-proxy-token={proxy_tok}"
            (ex_copy / "seats.json").write_text(json.dumps(seats_obj, indent=2) + "\n", encoding="utf-8")

            proxy_dir = root / "ml-cpu-proxy"
            out_p, err_p = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out_p), contextlib.redirect_stderr(err_p):
                rc_p = main([
                    "launch", "--spec", str(ex_copy / "colab-window.toml"), "--out-dir", str(proxy_dir),
                    "--local-cpu", "--env", "ML_SMOKE_STUB=1", "--quiet",
                ])
            self.assertEqual(rc_p, 0, err_p.getvalue())
            out_proxy = json.loads((proxy_dir / "outcome.json").read_text(encoding="utf-8"))
            self.assertEqual(out_proxy["status"], "done", out_proxy)
            self.assertIn("from-seat", out_proxy["collected_outputs"])
            self.assertEqual(out_proxy["missing_outputs"], [])
            self.assertEqual(out_proxy["output_errors"], {})
            foresters = (proxy_dir / "collected" / "from-seat" / "Foresters.json").read_text(encoding="utf-8")
            self.assertIn("colab-runtime-proxy-token=[REDACTED]", foresters)
            self.assertNotIn(proxy_tok, foresters)

    def test_rendered_job_script_under_bash_u_uses_build_job_env(self):
        if os.name != "posix":
            self.skipTest("bash -u VM script test requires POSIX")
        from colab_runner.cards import resolve_card
        from colab_runner.launcher import LocalColab, build_job_env
        from colab_runner.manifest import WindowSpec, render_vm_script, stage_inputs

        self.assertFalse(hasattr(LocalColab, "_cell_env"))
        spec = WindowSpec.from_file(EXAMPLE_SPEC)
        card_spec = resolve_card("T4")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            content_dir = root / "content"
            content_dir.mkdir()
            bundle_name = f"{spec.job}_inputs.tar.gz"
            stage_inputs(spec, content_dir / bundle_name, actual_card=card_spec.name, live=False, local_cpu=True)
            script_path = content_dir / f"{spec.job}_job.sh"
            script_path.write_text(render_vm_script(spec, card_spec, bundle_filename=bundle_name), encoding="utf-8")

            job_env = build_job_env(
                spec, card_spec, content=str(content_dir), local_cpu=True, extra_env={"ML_SMOKE_STUB": "1"},
            )
            clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
            clean_env.update(job_env)

            proc_ok = subprocess.run(
                ["bash", "-u", str(script_path)],
                cwd=str(content_dir), env=clean_env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=30,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            out_dir = Path(clean_env["CR_OUT_DIR"])
            self.assertEqual((out_dir / "phase.txt").read_text(encoding="utf-8").strip(), "run")

            missing_out = dict(clean_env)
            missing_out.pop("CR_OUT_DIR")
            proc_fail = subprocess.run(
                ["bash", "-u", str(script_path)],
                cwd=str(content_dir), env=missing_out, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=30,
            )
            self.assertNotEqual(proc_fail.returncode, 0)
            self.assertIn("CR_OUT_DIR", proc_fail.stderr)

            missing_dry = dict(clean_env)
            missing_dry.pop("CR_DRY_RUN")
            proc_dry_fail = subprocess.run(
                ["bash", "-u", str(script_path)],
                cwd=str(content_dir), env=missing_dry, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=30,
            )
            self.assertNotEqual(proc_dry_fail.returncode, 0)
            self.assertIn("set by colab-runner; run this script through colab-runner", proc_dry_fail.stderr)


_POLL_TRACE_RE = re.compile(
    r"poll ok: phase=(?P<phase>\S+) progress=(?P<progress>\d+|None) units=\S+ alive=\S+ rc=\S+"
)


class QuietSetupPerUnitWorkedExampleTest(unittest.TestCase):
    """Issue #18: a worked example for long, quiet setup steps and per-unit progress."""

    def test_dry_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            dry_dir = Path(tmp) / "qs-dry"
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = main([
                    "launch", "--spec", str(QUIET_EXAMPLE_SPEC), "--out-dir", str(dry_dir), "--dry",
                ])
            self.assertEqual(rc, 0, err.getvalue())
            self.assertIn("DRY_RUN_OK", out.getvalue())
            plan = json.loads((dry_dir / "dry_run_plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan["card"], "CPU")
            self.assertEqual(len(plan["staged_files"]), 2)

    def test_local_cpu_quiet_setup_ticker_and_per_unit_progress(self):
        if os.name != "posix":
            self.skipTest("local-cpu VM execution requires POSIX bash/nohup")

        with tempfile.TemporaryDirectory() as tmp:
            cpu_dir = Path(tmp) / "qs-cpu"
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = main([
                    "launch", "--spec", str(QUIET_EXAMPLE_SPEC), "--out-dir", str(cpu_dir), "--local-cpu",
                    "--verbose",
                ])
            self.assertEqual(rc, 0, err.getvalue())
            self.assertIn("LAUNCH_END status=done", out.getvalue())

            outcome = json.loads((cpu_dir / "outcome.json").read_text(encoding="utf-8"))
            self.assertEqual(outcome["status"], "done")
            self.assertEqual(outcome["run_rc"], 0)
            self.assertTrue(outcome["session_stopped_confirmed"])
            self.assertEqual(outcome["collected_outputs"], ["results.jsonl"])
            self.assertEqual(outcome["missing_outputs"], [])
            self.assertEqual(outcome["output_errors"], {})

            # --- quiet setup step: the heartbeat ticker grew setup.log, then stopped cleanly on EXIT ---
            out_dir = cpu_dir / "_local_vm_content" / "quiet_setup_demo_out"
            setup_log = (out_dir / "setup.log").read_text(encoding="utf-8")
            heartbeat_lines = [ln for ln in setup_log.splitlines() if ln.endswith("heartbeat: quiet setup still running")]
            # The ticker fired more than once: setup.log grew across several ticks while the quiet step ran.
            self.assertGreaterEqual(len(heartbeat_lines), 2, setup_log)
            finish_idx = setup_log.index("quiet dependency sync finished")
            last_heartbeat_idx = setup_log.rindex("heartbeat: quiet setup still running")
            self.assertLess(last_heartbeat_idx, finish_idx, "a heartbeat line was appended after setup finished")

            ticker_pid = int((out_dir / "ticker.pid").read_text(encoding="utf-8").strip())
            with self.assertRaises(ProcessLookupError):
                os.kill(ticker_pid, 0)  # the trap killed and reaped the ticker: no leaked process

            # --- per-unit progress: results.jsonl grows one line per unit; progress/unit_* markers advance ---
            results_lines = [
                json.loads(ln)
                for ln in (cpu_dir / "collected" / "results.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual([r["unit"] for r in results_lines], [1, 2, 3, 4, 5])
            # The native payload's leading integer (schema_version) never moves: the trap the example documents.
            self.assertEqual({r["schema_version"] for r in results_lines}, {1})

            progress_dir = out_dir / "progress"
            unit_markers = sorted(p.name for p in progress_dir.glob("unit_*"))
            self.assertEqual(unit_markers, [f"unit_{i:04d}" for i in range(1, 6)])
            for marker in unit_markers:
                self.assertEqual((progress_dir / marker).read_text(encoding="utf-8").strip(), "1")

            # The runner's own poll trace (--verbose) saw progress advance unit by unit, never backwards.
            progress_seq = [
                (0 if m["progress"] == "None" else int(m["progress"]))
                for m in (_POLL_TRACE_RE.match(ln.strip()) for ln in err.getvalue().splitlines())
                if m is not None and m["phase"] != "setup"
            ]
            self.assertGreaterEqual(len(progress_seq), 1, err.getvalue())
            self.assertEqual(progress_seq, sorted(progress_seq))
            self.assertGreater(len(set(progress_seq)), 1, "progress never advanced across units: %r" % progress_seq)
            self.assertEqual(progress_seq[-1], 5)


class TpuL4AndMultiPoolExamplesTest(unittest.TestCase):
    """Worked examples: TPU v6e batched eval, L4 perturbation hardening, and multi-pool queue."""

    def test_tpu_v6e_batched_eval_dry_and_local_cpu(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dry_dir = root / "tpu-dry"
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = main(["launch", "--spec", str(TPU_EXAMPLE_SPEC), "--out-dir", str(dry_dir), "--dry"])
            self.assertEqual(rc, 0, err.getvalue())
            self.assertIn("DRY_RUN_OK", out.getvalue())
            plan = json.loads((dry_dir / "dry_run_plan.json").read_text(encoding="utf-8"))
            self.assertEqual((plan["card"], plan["shape"]), ("V6E1", "standard"))
            self.assertEqual(plan["budget"]["max_rate"], 4.5)
            self.assertLessEqual(plan["budget"]["worst_case_total_spend"], 5.0)

            if os.name != "posix":
                self.skipTest("local-cpu VM execution requires POSIX bash/nohup")

            cpu_dir = root / "tpu-cpu"
            out2, err2 = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
                rc2 = main(["launch", "--spec", str(TPU_EXAMPLE_SPEC), "--out-dir", str(cpu_dir), "--local-cpu", "--quiet"])
            self.assertEqual(rc2, 0, err2.getvalue())
            outcome = json.loads((cpu_dir / "outcome.json").read_text(encoding="utf-8"))
            self.assertEqual(outcome["status"], "done")
            self.assertTrue(outcome["session_stopped_confirmed"])
            self.assertEqual(outcome["missing_outputs"], [])

            vm_card = json.loads((cpu_dir / "vm_card.json").read_text(encoding="utf-8"))
            self.assertEqual((vm_card["ok"], vm_card["accelerator_type"]), (True, "cpu"))
            self.assertGreater(vm_card["vcpus"], 0)
            self.assertGreater(vm_card["ram_gib"], 0.0)

            summary = json.loads((cpu_dir / "collected" / "eval_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["items_total"], 8)
            self.assertGreaterEqual(summary["unique_compiled_shapes"], 2)
            self.assertEqual(summary["env"]["JAX_COMPILATION_CACHE_DIR"], "/content/xla_cache")
            self.assertEqual(summary["env"]["VLLM_CACHE_ROOT"], "/content/vllm_cache")
            self.assertTrue((cpu_dir / "collected" / "tpu_telemetry.json").is_file())

    def test_l4_perturbation_hardening_dry_and_local_cpu(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dry_dir = root / "l4-dry"
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = main(["launch", "--spec", str(L4_EXAMPLE_SPEC), "--out-dir", str(dry_dir), "--dry"])
            self.assertEqual(rc, 0, err.getvalue())
            plan = json.loads((dry_dir / "dry_run_plan.json").read_text(encoding="utf-8"))
            self.assertEqual((plan["card"], plan["shape"], plan["budget"]["max_rate"]), ("L4", "standard", 2.5))

            if os.name != "posix":
                self.skipTest("local-cpu VM execution requires POSIX bash/nohup")

            cpu_dir = root / "l4-cpu"
            out2, err2 = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
                rc2 = main(["launch", "--spec", str(L4_EXAMPLE_SPEC), "--out-dir", str(cpu_dir), "--local-cpu", "--quiet"])
            self.assertEqual(rc2, 0, err2.getvalue())
            outcome = json.loads((cpu_dir / "outcome.json").read_text(encoding="utf-8"))
            self.assertEqual(outcome["status"], "done")
            self.assertEqual(outcome["missing_outputs"], [])

            summary = json.loads((cpu_dir / "collected" / "perturbation_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["items_total"], 6)
            self.assertGreater(summary["binary_ties_gsm_noop"], 0)
            self.assertEqual(summary["continuous_ties_gsm_noop"], 0)
            self.assertLess(summary["mean_delta_gsm_noop"], 0.0)

    def test_multi_pool_queue_example_validate_dry_local_cpu_and_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_v, err_v = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out_v), contextlib.redirect_stderr(err_v):
                rc_v = main(["queue", "validate", "--queue", str(MULTI_POOL_QUEUE_SPEC)])
                rc_d = main([
                    "queue", "run", "--queue", str(MULTI_POOL_QUEUE_SPEC),
                    "--out-root", str(root / "q-dry"), "--dry",
                ])
            self.assertEqual((rc_v, rc_d), (0, 0), err_v.getvalue())
            self.assertIn("QUEUE_VALID jobs=3", out_v.getvalue())
            self.assertIn("QUEUE_END jobs=3 spend_ccu=0.000000 done=3", out_v.getvalue())

            if os.name != "posix":
                self.skipTest("local-cpu queue execution requires POSIX bash/nohup")

            q_cpu = root / "q-cpu"
            out_c, err_c = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out_c), contextlib.redirect_stderr(err_c):
                rc_c = main([
                    "queue", "run", "--queue", str(MULTI_POOL_QUEUE_SPEC),
                    "--out-root", str(q_cpu), "--local-cpu", "--quiet",
                ])
                rc_r = main([
                    "queue", "run", "--queue", str(MULTI_POOL_QUEUE_SPEC),
                    "--out-root", str(q_cpu), "--local-cpu", "--resume", "--quiet",
                ])
            self.assertEqual((rc_c, rc_r), (0, 0), err_c.getvalue())
            qstate = json.loads((q_cpu / "queue_state.json").read_text(encoding="utf-8"))
            self.assertEqual(qstate["resumed_count"], 3)
            self.assertEqual(qstate["spend_ccu_this_run"], 0.0)

    def test_repo_repro_audit_slicer_dry_and_local_cpu(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Verify deterministic slicer skips tests/vendored dirs and prioritizes atlas untested files
            fake_repo = root / "fake_repo"
            (fake_repo / "atlas").mkdir(parents=True)
            (fake_repo / "src").mkdir(parents=True)
            (fake_repo / "tests").mkdir(parents=True)
            (fake_repo / "atlas" / "structure.json").write_text(
                json.dumps({"untested": ["src/hot.py"]}), encoding="utf-8"
            )
            (fake_repo / "src" / "hot.py").write_text(
                "\n".join(["def compute_hot(x):", "    return x + 1"] + [f"    # pad {i}" for i in range(15)]) + "\n",
                encoding="utf-8",
            )
            (fake_repo / "src" / "tested.py").write_text(
                "\n".join(["def compute_ok(x):", "    return x * 2"] + [f"    # pad {i}" for i in range(40)]) + "\n",
                encoding="utf-8",
            )
            (fake_repo / "tests" / "test_hot.py").write_text("def test_noop():\n    assert True\n" * 10, encoding="utf-8")

            slices_out = root / "slices.jsonl"
            s_res = subprocess.run(
                [sys.executable, str(REPRO_EXAMPLE_DIR / "slice_repo.py"), "--repo", str(fake_repo), "--out", str(slices_out)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(s_res.returncode, 0, s_res.stderr)
            s_rows = [json.loads(ln) for ln in slices_out.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual([r["path"] for r in s_rows], ["src/hot.py", "src/tested.py"])
            self.assertTrue(s_rows[0]["atlas_untested"])
            self.assertIn("compute_hot", s_rows[0]["symbols"])
            self.assertTrue(any("def compute_hot(x)" in sig for sig in s_rows[0]["signatures"]))
            self.assertIn("tests/test_hot.py", s_rows[0]["sibling_test_excerpt"])

            # 1b. Verify Pilot 1 empirical harness filters (hallucinated methods / dict args discarded; real target bug kept)
            sys.path.insert(0, str(REPRO_EXAMPLE_DIR))
            try:
                import run_repro_audit as rra
            finally:
                sys.path.pop(0)

            hallucinated_attr = (
                'Traceback (most recent call last):\n'
                '  File "/tmp/repro_verify_x/repo/test_repro_candidate.py", line 9, in test_norm\n'
                '    adapter.normalize(vec)\n'
                "AttributeError: 'OpenvinoAdapter' object has no attribute 'normalize'\n"
            )
            self.assertEqual(rra.classify_failure(1, hallucinated_attr, False), "discard_bad_harness")

            dict_arg_attr = (
                'Traceback (most recent call last):\n'
                '  File "/tmp/repro_verify_x/repo/test_repro_candidate.py", line 17, in test_stop\n'
                '    self.adapter.stop_session(request={"model": "m2"})\n'
                '  File "/tmp/repro_verify_x/repo/src/interlock/adapters/openvino.py", line 1324, in _stop_session\n'
                '    if request.model != sess["model"]:\n'
                "AttributeError: 'dict' object has no attribute 'model'\n"
            )
            self.assertEqual(rra.classify_failure(1, dict_arg_attr, False), "discard_bad_harness")

            real_target_none_deref = (
                'Traceback (most recent call last):\n'
                '  File "/tmp/repro_verify_x/repo/test_repro_candidate.py", line 12, in test_empty\n'
                '    parse_session(None)\n'
                '  File "/tmp/repro_verify_x/repo/src/pkg/core.py", line 42, in parse_session\n'
                '    return obj.strip()\n'
                "AttributeError: 'NoneType' object has no attribute 'strip'\n"
            )
            self.assertEqual(rra.classify_failure(1, real_target_none_deref, False), "verified_repro")

            msgs = rra.build_prompt(s_rows[0])
            self.assertIn("def compute_hot(x)", msgs[1]["content"])
            self.assertIn("tests/test_hot.py", msgs[1]["content"])
            self.assertIn("nvidia-smi", msgs[0]["content"])

            # 2. Verify --dry through shipped colab-runner CLI
            dry_dir = root / "repro-dry"
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = main(["launch", "--spec", str(REPRO_EXAMPLE_SPEC), "--out-dir", str(dry_dir), "--dry"])
            self.assertEqual(rc, 0, err.getvalue())
            plan = json.loads((dry_dir / "dry_run_plan.json").read_text(encoding="utf-8"))
            self.assertEqual((plan["card"], plan["shape"], plan["budget"]["max_rate"]), ("L4", "standard", 2.5))

            if os.name != "posix":
                self.skipTest("local-cpu VM execution requires POSIX bash/nohup")

            # 3. Verify --local-cpu executes the real sandbox verifier + anti-cheese filter end-to-end
            cpu_dir = root / "repro-cpu"
            out2, err2 = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
                rc2 = main(["launch", "--spec", str(REPRO_EXAMPLE_SPEC), "--out-dir", str(cpu_dir), "--local-cpu", "--quiet"])
            self.assertEqual(rc2, 0, err2.getvalue())
            outcome = json.loads((cpu_dir / "outcome.json").read_text(encoding="utf-8"))
            self.assertEqual(outcome["status"], "done")
            self.assertEqual(outcome["missing_outputs"], [])

            funnel = json.loads((cpu_dir / "collected" / "audit_funnel.json").read_text(encoding="utf-8"))
            self.assertEqual(funnel["candidates_total"], 5)
            self.assertEqual(funnel["verified_repros"], 1)
            self.assertEqual(
                funnel["discards"],
                {
                    "discard_passed_on_main": 1,
                    "discard_mocked_target": 1,
                    "discard_unused_target": 1,
                    "discard_bad_harness": 1,
                },
            )
            repros = json.loads((cpu_dir / "collected" / "verified_repros.json").read_text(encoding="utf-8"))
            self.assertEqual(len(repros), 1)
            self.assertTrue((cpu_dir / "collected" / repros[0]["repro_file"]).is_file())


if __name__ == "__main__":
    unittest.main()
