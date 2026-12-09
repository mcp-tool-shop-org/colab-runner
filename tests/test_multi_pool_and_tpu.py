"""Tests for multi-pool queue resilience, pre-open balance floor, resume, non-comparative fallback, and TPU VM gate."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from colab_runner.__main__ import main
from colab_runner.cards import CARD_CHECK_FAIL_RC, StudyLedger, resolve_card, vm_card_check_py
from colab_runner.colab_cli import CliResult
from colab_runner.errors import Refused
from colab_runner.launcher import launch_window
from colab_runner.manifest import WindowSpec, render_vm_script
from colab_runner.queue import QueueSpec, run_queue
from tests.fakes import FakeClock, rec, usage_text
from tests.test_launcher import SimColab, _write_spec


def _make_job_spec(
    root: Path,
    name: str,
    *,
    study: str,
    card: str = "G4",
    shape: str | None = "standard",
    max_rate: float = 10.5,
    cap: float = 15.0,
    wall_s: float = 1800,
    collect=("result.json",),
) -> Path:
    (root / ".git").mkdir(exist_ok=True)
    worker = root / "worker.py"
    if not worker.is_file():
        worker.write_text(
            "import json, os\nfrom pathlib import Path\n"
            "w = Path(os.environ['CR_WORK_DIR'])\n"
            "(w / 'result.json').write_text(json.dumps({'ok': True}) + '\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
    shape_line = f'shape = "{shape}"\n' if shape else ""
    sp = root / f"{name}.toml"
    sp.write_text(
        "schema_version = 1\n"
        f'[project]\nrepo = "org/demo"\nstudy = "{study}"\njob = "{name}"\n'
        f'[compute]\ncard = "{card}"\n{shape_line}max_rate = {max_rate}\ncap = {cap}\nwall_s = {wall_s}\npoll_s = 0.2\n'
        '[inputs]\nroot = "."\nfiles = ["worker.py"]\n'
        '[job]\nrun = ["python3 worker.py"]\n'
        f'[outputs]\ncollect = {json.dumps(list(collect))}\n',
        encoding="utf-8",
    )
    return sp


class MultiPoolSimColab(SimColab):
    """SimColab that tracks requested card per `new_session` and matches `sessions()` hardware/shape dynamically."""

    def __init__(self, *, new_by_card: dict[str, list[CliResult]] | None = None, **kw):
        super().__init__(**kw)
        self.new_by_card = {k.upper(): list(v) for k, v in (new_by_card or {}).items()}
        self.new_card_history: list[tuple[str, str | None]] = []
        self.session_hw: dict[str, tuple[str, str]] = {}

    def sessions(self, timeout: float = 30.0) -> CliResult:
        self._record("sessions", None, timeout)
        rows = list(self.sessions_rows)
        for s in sorted(self.opened_sessions):
            hw, sh = self.session_hw.get(s, ("G4", "Standard"))
            variant = "TPU" if hw in ("V5E1", "V6E1") else ("DEFAULT" if hw == "CPU" else "GPU")
            rows.append(f"[{s}] ep-{s} | Hardware: {hw} | Shape: {sh} | Variant: {variant}")
        return CliResult(0, "\n".join(rows) + ("\n" if rows else ""))

    def new_session(
        self, session: str, *, card: str, shape=None, cli_flag: str = "--gpu", timeout: float = 180.0
    ) -> CliResult:
        self._record("new", session, timeout)
        key = card.strip().upper()
        self.new_card_history.append((key, shape))
        seq = self.new_by_card.get(key)
        if seq:
            res = seq.pop(0)
            if res.ok:
                self.opened_sessions.add(session)
                sh_lbl = "High-RAM" if (key == "CPU" or shape == "high-mem") else "Standard"
                self.session_hw[session] = (key, sh_lbl)
            return res
        self.opened_sessions.add(session)
        sh_lbl = "High-RAM" if (key == "CPU" or shape == "high-mem") else "Standard"
        self.session_hw[session] = (key, sh_lbl)
        return CliResult(0, f"Opened {session} ({sh_lbl})\n")


class MultiPoolQueueResilienceTest(unittest.TestCase):
    def test_per_card_backoff_g4_503_does_not_block_l4_or_v6e1_and_preserves_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_job_spec(root, "j_g4", study="st-g4", card="G4", shape="standard", max_rate=10.5, cap=15.0)
            _make_job_spec(root, "j_l4", study="st-l4", card="L4", shape="standard", max_rate=2.5, cap=5.0)
            _make_job_spec(root, "j_tpu", study="st-tpu", card="V6E1", shape="standard", max_rate=4.5, cap=6.0)

            qp = root / "queue.toml"
            qp.write_text(
                "schema_version = 1\n"
                "[queue]\n"
                'out_root = "qout"\nstate_dir = "qstate"\nline = "mp"\n'
                "capacity_retries = 2\ncapacity_backoff_s = 60.0\n"
                '[[jobs]]\nid = "g4-job"\nspec = "j_g4.toml"\npurpose = "G4 work"\n'
                '[[jobs]]\nid = "l4-job"\nspec = "j_l4.toml"\npurpose = "L4 work"\n'
                '[[jobs]]\nid = "tpu-job"\nspec = "j_tpu.toml"\npurpose = "TPU work"\n',
                encoding="utf-8",
            )

            clk = FakeClock()
            slept: list[float] = []

            def _sleep(sec: float) -> None:
                slept.append(sec)
                clk.sleep(sec)

            sim = MultiPoolSimColab(
                clock=clk,
                new_by_card={
                    "G4": [CliResult(1, "", "503 Service Unavailable"), CliResult(0, "ok")],
                    "L4": [CliResult(0, "ok")],
                    "V6E1": [CliResult(0, "ok")],
                },
                usage=usage_text(rate=2.0, n=1, balance=200.0),
                polls=lambda n, env: (clk.advance(10.0) or rec(rc=0, progress=1)),
                remote_files={
                    "/content/j_g4_work/result.json": b'{"ok": true}\n',
                    "/content/j_l4_work/result.json": b'{"ok": true}\n',
                    "/content/j_tpu_work/result.json": b'{"ok": true}\n',
                    "/content/j_g4_out/vm_card.json": b'{"ok": true}\n',
                    "/content/j_l4_out/vm_card.json": b'{"ok": true}\n',
                    "/content/j_tpu_out/vm_card.json": b'{"ok": true}\n',
                },
            )

            res = run_queue(qp, colab=sim, clock=clk.now, sleep=_sleep)
            self.assertEqual(res["exit_code"], 0, res)
            self.assertEqual(res["counts"], {"done": 3, "failed-ours": 0, "failed-Google": 0, "refused-capacity": 0})
            # Crucial multi-pool invariant: G4 got 503 first, so L4 and V6E1 ran immediately before retrying G4!
            self.assertEqual([c for c, _ in sim.new_card_history], ["G4", "L4", "V6E1", "G4"])

            g4_rec = res["jobs"][0]
            self.assertEqual(len(g4_rec["attempts"]), 2)
            self.assertEqual(g4_rec["attempts"][0]["outcome_bucket"], "refused-capacity")
            self.assertEqual(g4_rec["attempts"][0]["spend_ccu"], 0.0)
            self.assertEqual(g4_rec["attempts"][1]["outcome_bucket"], "done")
            archived = Path(g4_rec["attempts"][0]["archived_dir"])
            self.assertTrue((archived / "outcome.json").is_file())
            self.assertEqual(json.loads((archived / "outcome.json").read_text(encoding="utf-8"))["spend_ccu"], 0.0)
            self.assertTrue((Path(g4_rec["out_dir"]) / "outcome.json").is_file())

    def test_backoff_doubling_pool_ceiling_receipt_and_exhaustion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_job_spec(root, "j1", study="st-back", card="T4", shape="standard", max_rate=1.6, cap=5.0)
            qp = root / "queue.toml"
            qp.write_text(
                "schema_version = 1\n"
                "[queue]\nout_root = 'qout'\nstate_dir = 'qst'\nline = 'b'\n"
                "capacity_retries = 2\ncapacity_backoff_s = 10.0\n"
                "[[jobs]]\nid = 'j1'\nspec = 'j1.toml'\npurpose = 'backoff check'\n",
                encoding="utf-8",
            )
            clk = FakeClock()
            sleep_calls: list[float] = []

            def _sleep(s: float) -> None:
                sleep_calls.append(s)
                clk.sleep(s)

            # Attempt 1 & 2: 503 capacity refusal -> sleeps 10s then 20s; attempt 3 also 503 -> exhausted
            sim = MultiPoolSimColab(
                clock=clk,
                new_by_card={"T4": [CliResult(1, "", "503 capacity")] * 3},
                usage=usage_text(rate=0.0, n=0, balance=100.0),
            )
            res = run_queue(qp, colab=sim, clock=clk.now, sleep=_sleep)
            self.assertEqual(res["exit_code"], 2)
            self.assertEqual(res["counts"]["refused-capacity"], 1)
            self.assertEqual(len(res["jobs"][0]["attempts"]), 3)
            self.assertIn(10.0, sleep_calls)
            self.assertIn(20.0, sleep_calls)
            self.assertEqual(res["spend_ccu_total"], 0.0)

            # POOL_CEILING_REACHED retry writes refusal_receipt.json in archived attempt and succeeds when pool clears
            qp2 = root / "queue_pool.toml"
            qp2.write_text(
                "schema_version = 1\n"
                "[queue]\nout_root = 'qout2'\nstate_dir = 'qst2'\nline = 'bp'\n"
                "capacity_retries = 1\ncapacity_backoff_s = 5.0\n"
                "[[jobs]]\nid = 'jp'\nspec = 'j1.toml'\npurpose = 'pool ceiling retry'\n",
                encoding="utf-8",
            )
            clk2 = FakeClock()
            full_t4 = [f"[t{i}] ep{i} | Hardware: T4 | Shape: Standard | Variant: GPU" for i in range(2)]
            sim2 = MultiPoolSimColab(
                clock=clk2,
                sessions_rows=full_t4,
                usage=usage_text(rate=1.4, n=1, balance=100.0),
                polls=lambda n, env: rec(rc=0, progress=1),
                remote_files={"/content/j1_work/result.json": b'{"ok": true}\n'},
            )
            orig_sessions = sim2.sessions
            sess_count = {"n": 0}

            def _clearing_sessions(timeout: float = 30.0) -> CliResult:
                sess_count["n"] += 1
                if sess_count["n"] >= 2:
                    sim2.sessions_rows = []
                return orig_sessions(timeout)

            sim2.sessions = _clearing_sessions
            res2 = run_queue(qp2, colab=sim2, clock=clk2.now, sleep=clk2.sleep)
            self.assertEqual(res2["exit_code"], 0, res2)
            self.assertEqual(len(res2["jobs"][0]["attempts"]), 2)
            arch = Path(res2["jobs"][0]["attempts"][0]["archived_dir"])
            self.assertTrue((arch / "refusal_receipt.json").is_file())

    def test_pre_open_balance_floor_strictly_pre_open_and_log_only_on_unparseable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_job_spec(root, "jb1", study="st-b1", card="L4", shape="standard", max_rate=2.5, cap=4.0)
            _make_job_spec(root, "jb2", study="st-b2", card="L4", shape="standard", max_rate=2.5, cap=4.0)
            qp = root / "queue_bal.toml"
            qp.write_text(
                "schema_version = 1\n"
                "[queue]\nout_root = 'qb_out'\nstate_dir = 'qb_st'\nline = 'bal'\nmin_balance = 50.0\n"
                "[[jobs]]\nid = 'b1'\nspec = 'jb1.toml'\npurpose = 'job 1'\n"
                "[[jobs]]\nid = 'b2'\nspec = 'jb2.toml'\npurpose = 'job 2'\n",
                encoding="utf-8",
            )

            # 1) Balance 25.0 < 50.0 -> BALANCE_BELOW_FLOOR pre-open: 0 colab new calls, 0 spend, halts queue cleanly
            sim_low = MultiPoolSimColab(clock=FakeClock(), usage=usage_text(rate=0.0, n=0, balance=25.0))
            res_low = run_queue(qp, colab=sim_low, clock=sim_low.clock.now, sleep=sim_low.clock.sleep)
            self.assertEqual(res_low["exit_code"], 2)
            self.assertIn("BALANCE_BELOW_FLOOR", res_low["halted_reason"] or "")
            self.assertEqual(sim_low.new_card_history, [])
            self.assertEqual(res_low["spend_ccu_total"], 0.0)
            self.assertEqual(res_low["jobs"][0]["state"], "halted")
            self.assertEqual(res_low["jobs"][1]["state"], "queued")
            self.assertFalse(Path(res_low["jobs"][0]["out_dir"]).exists())

            # Standalone launch --min-balance with pre-existing empty out_dir cleans staged/ and refuses exit 1
            empty_out = root / "empty_out"
            empty_out.mkdir()
            out_s, err_s = io.StringIO(), io.StringIO()
            with mock.patch("colab_runner.__main__.cli_from_env", return_value=sim_low), \
                    contextlib.redirect_stdout(out_s), contextlib.redirect_stderr(err_s):
                rc_low = main([
                    "launch", "--spec", str(root / "jb1.toml"), "--out-dir", str(empty_out),
                    "--cap", "4.0", "--max-rate", "2.5", "--min-balance", "50.0",
                    "--state-dir", str(root / "st_standalone"),
                ])
            self.assertEqual(rc_low, 1)
            self.assertIn("REFUSED: BALANCE_BELOW_FLOOR:", err_s.getvalue())
            self.assertEqual(list(empty_out.iterdir()), [])
            self.assertEqual(sim_low.new_card_history, [])

            # Dry launch with --min-balance records min_balance and makes zero colab calls
            dry_plan = launch_window(root / "jb1.toml", root / "dry_bal", dry=True, min_balance=50.0)
            self.assertEqual(dry_plan["min_balance"], 50.0)

            # 2) Rule-colab-three-stop-reasons compliance: mid-run balance drop below min_balance NEVER stops window!
            clk_mid = FakeClock()
            mid_usage = [
                usage_text(rate=0.0, n=0, balance=75.0),   # pre-open >= 50.0 (passes)
                usage_text(rate=2.2, n=1, balance=74.9),   # post-open
                usage_text(rate=2.2, n=1, balance=10.0),   # mid-run drop below 50.0 -> MUST NOT STOP
                usage_text(rate=2.2, n=1, balance=5.0),
            ]
            poll_n = {"n": 0}

            def _mid_polls(n, env):
                poll_n["n"] += 1
                clk_mid.advance(40.0)
                return rec(rc=0 if poll_n["n"] >= 3 else None, progress=poll_n["n"])

            sim_mid = MultiPoolSimColab(
                clock=clk_mid,
                usage=lambda idx: mid_usage[min(idx - 1, len(mid_usage) - 1)],
                polls=_mid_polls,
                remote_files={"/content/jb1_work/result.json": b'{"ok": true}\n'},
            )
            mid_out = launch_window(
                root / "jb1.toml", root / "mid_bal_ok", min_balance=50.0, colab=sim_mid,
                clock=clk_mid.now, sleep=clk_mid.sleep, state_dir=root / "st_mid",
            )
            self.assertEqual(mid_out["status"], "done")
            self.assertTrue(mid_out["session_stopped_confirmed"])

            # 3) Unparseable pre-open `colab usage`: log warning and DO NOT invent a false stop
            clk_unp = FakeClock()
            logs_unp: list[str] = []
            sim_unp = MultiPoolSimColab(
                clock=clk_unp,
                usage=lambda idx: CliResult(0, "garbled gateway response\n") if idx == 1 else usage_text(rate=2.2, n=1, balance=80.0),
                polls=lambda n, env: rec(rc=0, progress=1),
                remote_files={"/content/jb1_work/result.json": b'{"ok": true}\n'},
            )
            unp_out = launch_window(
                root / "jb1.toml", root / "unp_bal_ok", min_balance=50.0, colab=sim_unp,
                clock=clk_unp.now, sleep=clk_unp.sleep, state_dir=root / "st_unp", log=logs_unp.append,
            )
            self.assertEqual(unp_out["status"], "done")
            self.assertTrue(any("pre-open balance unreadable (not a stop)" in ln for ln in logs_unp), logs_unp)

    def test_opt_in_non_comparative_fallback_routing_and_strict_parity_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_job_spec(root, "j_vol", study="vol-batch-1", card="G4", shape="standard", max_rate=10.5, cap=15.0)
            _make_job_spec(root, "j_vol2", study="vol-batch-1", card="G4", shape="standard", max_rate=10.5, cap=15.0)

            # 1) Omitted comparative or comparative = true with fallback -> FALLBACK_COMPARATIVE_REFUSED
            for comp_line in ("", "comparative = true\n"):
                bad_q = root / "bad_comp.toml"
                bad_q.write_text(
                    "schema_version = 1\nout_root = 'q'\nline = 'c'\n"
                    f"[[jobs]]\nid = 'j1'\nspec = 'j_vol.toml'\npurpose = 'p'\n{comp_line}"
                    "[[jobs.fallback]]\ncard = 'A100'\nshape = 'standard'\nmax_rate = 9.5\n",
                    encoding="utf-8",
                )
                with self.assertRaises(Refused) as ctx:
                    QueueSpec.from_file(bad_q)
                self.assertEqual(ctx.exception.code, "FALLBACK_COMPARATIVE_REFUSED")

            # 2) Shared study with another GPU job in same queue + GPU fallback -> CARD_MIX_REFUSED
            mix_q = root / "bad_study_mix.toml"
            mix_q.write_text(
                "schema_version = 1\nout_root = 'q'\nline = 'c'\n"
                "[[jobs]]\nid = 'j1'\nspec = 'j_vol.toml'\npurpose = 'p1'\ncomparative = false\n"
                "[[jobs.fallback]]\ncard = 'A100'\nshape = 'standard'\nmax_rate = 9.5\n"
                "[[jobs]]\nid = 'j2'\nspec = 'j_vol2.toml'\npurpose = 'p2'\n",
                encoding="utf-8",
            )
            with self.assertRaises(Refused) as ctx_mix:
                QueueSpec.from_file(mix_q)
            self.assertEqual(ctx_mix.exception.code, "CARD_MIX_REFUSED")

            # 3) Parse-time validation errors on fallback & queue options
            bad_specs = [
                "comparative = 'no'\n",
                "comparative = false\nfallback = 'bad'\n",
                "comparative = false\nfallback = ['not-a-table']\n",
                "comparative = false\n[[jobs.fallback]]\ncard = 'G4'\nshape = 'standard'\nmax_rate = 10.5\n",  # dup primary
                "comparative = false\n[[jobs.fallback]]\ncard = 'A100'\nshape = 'standard'\nmax_rate = 9.5\nextra = 1\n",
                "comparative = false\n[[jobs.fallback]]\ncard = 'A100'\nshape = 'standard'\nmax_rate = 9.5\nafter_refusals = 0\n",
                "comparative = false\n[[jobs.fallback]]\nshape = 'standard'\nmax_rate = 9.5\n",
            ]
            # Empty fallback list & CPU fallback default rate are accepted
            empty_fb_q = root / "empty_fb.toml"
            empty_fb_q.write_text(
                "schema_version = 1\nout_root = 'q'\nline = 'c'\n"
                "[[jobs]]\nid = 'j1'\nspec = 'j_vol.toml'\npurpose = 'p'\nfallback = []\n"
                "[[jobs]]\nid = 'j2'\nspec = 'j_vol.toml'\npurpose = 'p2'\ncomparative = false\n"
                "[[jobs.fallback]]\ncard = 'CPU'\n",
                encoding="utf-8",
            )
            q_empty_fb = QueueSpec.from_file(empty_fb_q)
            self.assertEqual(q_empty_fb.jobs[0].fallbacks, ())
            self.assertEqual(q_empty_fb.jobs[1].fallbacks[0].max_rate, 0.26)
            for extra_toml in bad_specs:
                bq = root / "bad_fb.toml"
                bq.write_text(
                    "schema_version = 1\nout_root = 'q'\nline = 'c'\n"
                    f"[[jobs]]\nid = 'j1'\nspec = 'j_vol.toml'\npurpose = 'p'\n{extra_toml}",
                    encoding="utf-8",
                )
                with self.assertRaises(Refused) as ctx_b:
                    QueueSpec.from_file(bq)
                self.assertEqual(ctx_b.exception.code, "SPEC_INVALID", extra_toml)

            # Sealed spec with fallback card not in allowed_cards -> SEALED_DESTINATION_REFUSED
            sealed_spec = root / "sealed_job.toml"
            sealed_spec.write_text(
                (root / "j_vol.toml").read_text(encoding="utf-8").replace(
                    '[inputs]\nroot = "."\nfiles = ["worker.py"]',
                    '[inputs]\nroot = "."\nfiles = ["worker.py"]\n'
                    '[inputs.sealed]\npreregistration_path = "p.md"\n'
                    f'preregistration_sha256 = "{"a" * 64}"\n'
                    'allowed_cards = ["G4"]\nallowed_host = "colab.google.com"',
                ),
                encoding="utf-8",
            )
            sq = root / "bad_sealed_fb.toml"
            sq.write_text(
                "schema_version = 1\nout_root = 'q'\nline = 'c'\n"
                "[[jobs]]\nid = 'j1'\nspec = 'sealed_job.toml'\npurpose = 'p'\ncomparative = false\n"
                "[[jobs.fallback]]\ncard = 'A100'\nshape = 'standard'\nmax_rate = 9.5\n",
                encoding="utf-8",
            )
            with self.assertRaises(Refused) as ctx_s:
                QueueSpec.from_file(sq)
            self.assertEqual(ctx_s.exception.code, "SEALED_DESTINATION_REFUSED")

            # 4) Happy path: comparative = false, G4 gets 2x 503 -> switches to A100 standard 9.5 and finishes done
            good_q = root / "good_fb.toml"
            good_q.write_text(
                "schema_version = 1\n"
                "[queue]\nout_root = 'q_fb'\nstate_dir = 'st_fb'\nline = 'vol'\n"
                "capacity_retries = 0\ncapacity_backoff_s = 15.0\n"
                "[[jobs]]\nid = 'vol1'\nspec = 'j_vol.toml'\npurpose = 'Volume batch'\ncomparative = false\n"
                "[[jobs.fallback]]\ncard = 'A100'\nshape = 'standard'\nmax_rate = 9.5\nafter_refusals = 2\n",
                encoding="utf-8",
            )
            clk = FakeClock()
            sim_fb = MultiPoolSimColab(
                clock=clk,
                new_by_card={
                    "G4": [CliResult(1, "", "503 Service Unavailable"), CliResult(1, "", "503 Service Unavailable")],
                    "A100": [CliResult(0, "ok")],
                },
                usage=usage_text(rate=9.0, n=1, balance=300.0),
                polls=lambda n, env: (clk.advance(30.0) or rec(rc=0, progress=1)),
                remote_files={"/content/j_vol_work/result.json": b'{"ok": true}\n'},
            )
            res_fb = run_queue(good_q, colab=sim_fb, clock=clk.now, sleep=clk.sleep)
            self.assertEqual(res_fb["exit_code"], 0, res_fb)
            self.assertEqual([c for c, _ in sim_fb.new_card_history], ["G4", "G4", "A100"])
            jrec = res_fb["jobs"][0]
            self.assertEqual((jrec["card"], jrec["primary_card"], jrec["fallback_used"]), ("A100", "G4", True))
            self.assertIn("2 refusal(s) on G4", jrec["fallback_reason"])
            self.assertEqual(len(jrec["attempts"]), 3)
            outcome_disk = json.loads((Path(jrec["out_dir"]) / "outcome.json").read_text(encoding="utf-8"))
            self.assertEqual(outcome_disk["card"], "A100")
            self.assertTrue(outcome_disk["fallback"]["used"])
            self.assertEqual(outcome_disk["fallback"]["primary_card"], "G4")
            self.assertEqual(outcome_disk["fallback"]["effective_card"], "A100")
            self.assertIs(outcome_disk["fallback"]["comparative"], False)

            # Resuming the completed fallback job preserves fallback_used & fallback_reason in queue_state.json
            res_fb_resume = run_queue(good_q, resume=True, dry=True)
            self.assertEqual(res_fb_resume["exit_code"], 0)
            self.assertTrue(res_fb_resume["jobs"][0]["fallback_used"])
            self.assertIn("2 refusal(s) on G4", res_fb_resume["jobs"][0]["fallback_reason"])

            # 5) Runtime StudyLedger lock: if study already opened on G4, A100 fallback is still refused CARD_MIX_REFUSED
            st_locked = root / "st_locked"
            StudyLedger(st_locked / "study_ledger.json").record_window(
                "vol-batch-1",
                {"window_id": "prev", "session": "s0", "card": "G4", "card_class": "gpu", "opened": True, "status": "done"},
            )
            sim_locked = MultiPoolSimColab(
                clock=FakeClock(),
                new_by_card={"G4": [CliResult(1, "", "503"), CliResult(1, "", "503")]},
                usage=usage_text(rate=0.0, n=0, balance=100.0),
            )
            res_lk = run_queue(
                good_q, out_root=root / "q_fb_locked", state_dir=st_locked,
                colab=sim_locked, clock=sim_locked.clock.now, sleep=sim_locked.clock.sleep,
            )
            self.assertEqual(res_lk["exit_code"], 2)
            self.assertIn("CARD_MIX_REFUSED", res_lk["jobs"][0]["error"] or "")

    def test_fallback_cap_wall_overrides_and_upfront_cleanup_reserve_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Spec with 4 collect outputs -> default cleanup_bound_s = 2436s -> A100 @ 9.5/h needs > 6.43 CU cap.
            spec_p = _make_job_spec(
                root, "j_repro", study="st-repro-fb", card="L4", shape="standard", max_rate=2.5, cap=3.5, wall_s=2400.0,
            )
            spec_txt = spec_p.read_text(encoding="utf-8").replace(
                'collect = ["result.json"]',
                'collect = ["a.json", "b.json", "c.md", "repros"]',
            )
            spec_p.write_text(spec_txt, encoding="utf-8")

            # 1) Inheriting L4 cap=3.5 onto A100 @ 9.5/h fails FAST during QueueSpec.from_file (CAP_TOO_SMALL_FOR_CLEANUP).
            bad_fb_q = root / "q_bad_fb_cap.toml"
            bad_fb_q.write_text(
                'schema_version = 1\n[queue]\nout_root = "out_bad"\nline = "repro"\n'
                '[[jobs]]\nid = "j1"\nspec = "j_repro.toml"\npurpose = "p"\ncomparative = false\n'
                '[[jobs.fallback]]\ncard = "A100"\nshape = "standard"\nmax_rate = 9.5\nafter_refusals = 2\n',
                encoding="utf-8",
            )
            with self.assertRaises(Refused) as ctx:
                QueueSpec.from_file(bad_fb_q)
            self.assertEqual(ctx.exception.code, "CAP_TOO_SMALL_FOR_CLEANUP")
            self.assertIn("fallback[0] A100", ctx.exception.message)

            # 2) Invalid fallback cap / wall_s refused with SPEC_INVALID.
            for bad_field in ("cap = 0", "wall_s = -10"):
                q_inv = root / "q_inv_fb.toml"
                q_inv.write_text(
                    'schema_version = 1\n[queue]\nout_root = "out_inv"\nline = "repro"\n'
                    '[[jobs]]\nid = "j1"\nspec = "j_repro.toml"\npurpose = "p"\ncomparative = false\n'
                    f'[[jobs.fallback]]\ncard = "A100"\nshape = "standard"\nmax_rate = 9.5\n{bad_field}\n',
                    encoding="utf-8",
                )
                with self.assertRaises(Refused) as inv_ctx:
                    QueueSpec.from_file(q_inv)
                self.assertEqual(inv_ctx.exception.code, "SPEC_INVALID")

            # 3) Explicit fallback cap=10.0, wall_s=1800 passes QueueSpec.from_file and propagates on switch.
            good_fb_q = root / "q_good_fb_cap.toml"
            good_fb_q.write_text(
                'schema_version = 1\n[queue]\nout_root = "out_good"\nline = "repro"\n'
                'capacity_retries = 2\ncapacity_backoff_s = 10\n'
                '[[jobs]]\nid = "j1"\nspec = "j_repro.toml"\npurpose = "p"\ncomparative = false\n'
                '[[jobs.fallback]]\ncard = "A100"\nshape = "standard"\nmax_rate = 9.5\ncap = 10.0\nwall_s = 1800\nafter_refusals = 2\n',
                encoding="utf-8",
            )
            q_loaded = QueueSpec.from_file(good_fb_q)
            self.assertEqual(q_loaded.jobs[0].fallbacks[0].cap, 10.0)
            self.assertEqual(q_loaded.jobs[0].fallbacks[0].wall_s, 1800.0)

            clk = FakeClock()
            sim = MultiPoolSimColab(
                clock=clk,
                new_by_card={"L4": [CliResult(1, "", "503 Service Unavailable"), CliResult(1, "", "503 Service Unavailable")]},
                usage=usage_text(rate=0.0, n=0, balance=100.0),
                polls=lambda n, env: (clk.advance(20.0) or rec(rc=0, progress=1)),
                remote_files={
                    "/content/j_repro_work/a.json": b"{}\n",
                    "/content/j_repro_work/b.json": b"[]\n",
                    "/content/j_repro_work/c.md": b"# ok\n",
                    "/content/j_repro_work/repros": b"ok\n",
                },
            )
            res = run_queue(good_fb_q, state_dir=root / "state", colab=sim, clock=clk.now, sleep=clk.sleep)
            self.assertEqual(res["exit_code"], 0, res)
            self.assertEqual([c for c, _ in sim.new_card_history], ["L4", "L4", "A100"])
            jrec = res["jobs"][0]
            self.assertEqual((jrec["card"], jrec["cap_ccu"], jrec["wall_s"]), ("A100", 10.0, 1800.0))
            out_disk = json.loads((Path(jrec["out_dir"]) / "outcome.json").read_text(encoding="utf-8"))
            self.assertEqual(out_disk["cap_ccu"], 10.0)
            self.assertEqual(out_disk["fallback"]["effective_cap"], 10.0)
            self.assertEqual(out_disk["fallback"]["effective_wall_s"], 1800.0)

    def test_resume_skips_done_archives_prior_non_done_and_halts_on_unconfirmed_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_job_spec(root, "r1", study="st-r1", card="L4", shape="standard", max_rate=2.5, cap=5.0)
            _make_job_spec(root, "r2", study="st-r2", card="L4", shape="standard", max_rate=2.5, cap=5.0)
            qp = root / "q_res.toml"
            qp.write_text(
                "schema_version = 1\n[queue]\nout_root = 'qr'\nstate_dir = 'qst'\nline = 'res'\n"
                "[[jobs]]\nid = 'r1'\nspec = 'r1.toml'\npurpose = 'first'\n"
                "[[jobs]]\nid = 'r2'\nspec = 'r2.toml'\npurpose = 'second'\n",
                encoding="utf-8",
            )
            # Run 1: r1 done, r2 gets 503 refused-capacity
            clk1 = FakeClock()
            sim1 = MultiPoolSimColab(
                clock=clk1,
                new_by_card={"L4": [CliResult(0, "ok"), CliResult(1, "", "503 capacity")]},
                usage=usage_text(rate=2.2, n=1, balance=150.0),
                polls=lambda n, env: (clk1.advance(60.0) or rec(rc=0, progress=1)),
                remote_files={"/content/r1_work/result.json": b'{"ok": true}\n'},
            )
            res1 = run_queue(qp, colab=sim1, clock=clk1.now, sleep=clk1.sleep)
            self.assertEqual(res1["exit_code"], 2)
            self.assertEqual([j["status"] for j in res1["jobs"]], ["done", "open_failed"])

            # Run 2 with --resume: r1 skipped, r2's prior dir archived & retried to done!
            clk2 = FakeClock()
            sim2 = MultiPoolSimColab(
                clock=clk2,
                new_by_card={"L4": [CliResult(0, "ok")]},
                usage=usage_text(rate=2.2, n=1, balance=149.0),
                polls=lambda n, env: (clk2.advance(30.0) or rec(rc=0, progress=1)),
                remote_files={"/content/r2_work/result.json": b'{"ok": true}\n'},
            )
            res2 = run_queue(qp, resume=True, colab=sim2, clock=clk2.now, sleep=clk2.sleep)
            self.assertEqual(res2["exit_code"], 0, res2)
            self.assertEqual(len(sim2.new_card_history), 1)  # only r2 launched!
            self.assertEqual(res2["resumed_count"], 1)
            self.assertEqual((res2["jobs"][0]["state"], res2["jobs"][0]["resumed"]), ("skipped_done", True))
            self.assertEqual(res2["jobs"][1]["status"], "done")
            self.assertLess(res2["spend_ccu_this_run"], res2["spend_ccu_total"])
            self.assertTrue((Path(res2["jobs"][1]["out_dir"]).parent / "r2.attempts" / "attempt-01" / "outcome.json").is_file())

            # Run 3 with --resume + --dry: skips both already-done jobs with 0 colab calls
            res3 = run_queue(qp, dry=True, resume=True)
            self.assertEqual(res3["exit_code"], 0)
            self.assertEqual(res3["resumed_count"], 2)

            # Unconfirmed prior stop marker blocks --resume cleanly
            r1_dir = Path(res2["jobs"][0]["out_dir"])
            (r1_dir / "stop_pending.json").write_text('{"session": "s-stuck"}\n', encoding="utf-8")
            res_stuck = run_queue(qp, resume=True, colab=sim2, clock=clk2.now, sleep=clk2.sleep)
            self.assertEqual(res_stuck["exit_code"], 2)
            self.assertIn("STOP_NOT_CONFIRMED on r1", res_stuck["halted_reason"] or "")

            # CLI queue validate & run overrides + QUEUE_HALTED output on BALANCE_BELOW_FLOOR
            out_v, err_v = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out_v), contextlib.redirect_stderr(err_v):
                rc_ok_v = main([
                    "queue", "validate", "--queue", str(qp),
                    "--min-balance", "50.0", "--capacity-retries", "2", "--capacity-backoff-s", "30.0",
                ])
                rc_bad = main(["queue", "validate", "--queue", str(qp), "--min-balance", "-5"])
            self.assertEqual((rc_ok_v, rc_bad), (0, 1))
            self.assertIn("REFUSED: SPEC_INVALID", err_v.getvalue())

            out_h, err_h = io.StringIO(), io.StringIO()
            sim_cli_low = MultiPoolSimColab(clock=FakeClock(), usage=usage_text(rate=0.0, n=0, balance=10.0))
            with mock.patch("colab_runner.queue.cli_from_env", return_value=sim_cli_low), \
                    contextlib.redirect_stdout(out_h), contextlib.redirect_stderr(err_h):
                rc_h = main([
                    "queue", "run", "--queue", str(qp), "--out-root", str(root / "q_cli_halt"),
                    "--min-balance", "50.0", "--capacity-retries", "1", "--capacity-backoff-s", "5.0",
                ])
            self.assertEqual(rc_h, 2)
            self.assertIn("QUEUE_HALTED: BALANCE_BELOW_FLOOR", err_h.getvalue())


class TpuAndHostTelemetryVmGateTest(unittest.TestCase):
    def test_vm_card_check_captures_vcpus_ram_on_cpu_gpu_and_tpu_and_verifies_tpu_hardware(self):
        if os.name != "posix":
            self.skipTest("VM card probe scripts execute in POSIX shell")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1) CPU host telemetry
            cpu_out = root / "cpu_out"
            p_cpu = subprocess.run(
                [sys.executable, "-c", vm_card_check_py(resolve_card("CPU"))],
                env={**os.environ, "CR_OUT_DIR": str(cpu_out)},
                capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30,
            )
            self.assertEqual(p_cpu.returncode, 0, p_cpu.stderr)
            cpu_rec = json.loads((cpu_out / "vm_card.json").read_text(encoding="utf-8"))
            self.assertEqual((cpu_rec["ok"], cpu_rec["accelerator_type"]), (True, "cpu"))
            self.assertGreater(cpu_rec["vcpus"], 0)
            self.assertGreater(cpu_rec["ram_gib"], 0.0)

            # 2) GPU captures vcpus & ram_gib alongside nvidia-smi metrics
            gpu_out = root / "gpu_out"
            fake_smi = root / "nvidia-smi"
            fake_smi.write_text("#!/bin/sh\necho 'NVIDIA L4, 23034, 8.9'\n", encoding="utf-8")
            fake_smi.chmod(fake_smi.stat().st_mode | stat.S_IEXEC)
            p_gpu = subprocess.run(
                [sys.executable, "-c", vm_card_check_py(resolve_card("L4"))],
                env={**os.environ, "CR_OUT_DIR": str(gpu_out), "CR_NVIDIA_SMI": str(fake_smi)},
                capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30,
            )
            self.assertEqual(p_gpu.returncode, 0, p_gpu.stderr)
            gpu_rec = json.loads((gpu_out / "vm_card.json").read_text(encoding="utf-8"))
            self.assertEqual((gpu_rec["ok"], gpu_rec["accelerator_type"], gpu_rec["vram_mib"]), (True, "gpu", 23034))
            self.assertGreater(gpu_rec["vcpus"], 0)
            self.assertGreater(gpu_rec["ram_gib"], 0.0)

            # 3) TPU with NO hardware (and /dev/vfio/vfio control node alone must NOT false-pass!) -> rc 42
            clean_dev = root / "clean_dev"
            (clean_dev / "vfio").mkdir(parents=True)
            (clean_dev / "vfio" / "vfio").write_text("", encoding="utf-8")  # control node only, not numeric device
            base_tpu_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "CR_TPU_DEV_DIR": str(clean_dev),
                "CR_TPU_INFO": str(root / "no-such-tpu-info"),
                "CR_TPU_SKIP_JAX": "1",
            }
            tpu_miss = root / "tpu_miss"
            p_miss = subprocess.run(
                [sys.executable, "-c", vm_card_check_py(resolve_card("V6E1"))],
                env={**base_tpu_env, "CR_OUT_DIR": str(tpu_miss)},
                capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30,
            )
            self.assertEqual(p_miss.returncode, CARD_CHECK_FAIL_RC)
            self.assertIn("CR_CARD_MISMATCH:", p_miss.stdout)
            miss_rec = json.loads((tpu_miss / "vm_card.json").read_text(encoding="utf-8"))
            self.assertEqual((miss_rec["ok"], miss_rec["tpu_detected"], miss_rec["accelerator_type"]), (False, False, "tpu"))
            self.assertGreater(miss_rec["vcpus"], 0)
            self.assertGreater(miss_rec["ram_gib"], 0.0)

            # 4) TPU with live numeric /dev/vfio/0 + matching tpu-info (v6e) -> passes
            (clean_dev / "vfio" / "0").write_text("", encoding="utf-8")
            fake_ti = root / "tpu-info"
            fake_ti.write_text("#!/bin/sh\necho 'TPU Chips: 1 | Chip Type: v6e (Trillium) | Duty Cycle: 42.5%'\n", encoding="utf-8")
            fake_ti.chmod(fake_ti.stat().st_mode | stat.S_IEXEC)
            tpu_ok = root / "tpu_ok"
            p_ok = subprocess.run(
                [sys.executable, "-c", vm_card_check_py(resolve_card("V6E1"))],
                env={**base_tpu_env, "CR_OUT_DIR": str(tpu_ok), "CR_TPU_INFO": str(fake_ti)},
                capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30,
            )
            self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
            ok_rec = json.loads((tpu_ok / "vm_card.json").read_text(encoding="utf-8"))
            self.assertTrue(ok_rec["ok"])
            self.assertTrue(ok_rec["tpu_detected"])
            self.assertIn("vfio:0", ok_rec["tpu_signals"])
            self.assertIn("tpu-info", ok_rec["tpu_signals"])
            self.assertIn("V6E", ok_rec["tpu_chip"])

            # 5) TPU chip generation mismatch: requested V6E1, tpu-info reports v5e -> rc 42 CR_CARD_MISMATCH
            fake_ti_v5e = root / "tpu-info-v5e"
            fake_ti_v5e.write_text("#!/bin/sh\necho 'TPU Chips: 1 | Chip Type: v5litepod-1 (v5e)'\n", encoding="utf-8")
            fake_ti_v5e.chmod(fake_ti_v5e.stat().st_mode | stat.S_IEXEC)
            tpu_wrong = root / "tpu_wrong"
            p_wrong = subprocess.run(
                [sys.executable, "-c", vm_card_check_py(resolve_card("V6E1"))],
                env={**base_tpu_env, "CR_OUT_DIR": str(tpu_wrong), "CR_TPU_INFO": str(fake_ti_v5e)},
                capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30,
            )
            self.assertEqual(p_wrong.returncode, CARD_CHECK_FAIL_RC)
            self.assertIn("CR_CARD_MISMATCH:", p_wrong.stdout)

            # 6) V5E1 with /dev/accel0 + TPU_NAME env -> passes
            dev_accel = root / "dev_accel"
            dev_accel.mkdir()
            (dev_accel / "accel0").write_text("", encoding="utf-8")
            tpu_v5_ok = root / "tpu_v5_ok"
            p_v5 = subprocess.run(
                [sys.executable, "-c", vm_card_check_py(resolve_card("V5E1"))],
                env={
                    **base_tpu_env,
                    "CR_OUT_DIR": str(tpu_v5_ok),
                    "CR_TPU_DEV_DIR": str(dev_accel),
                    "TPU_NAME": "local-tpu-v5e",
                    "PJRT_DEVICE": "TPU",
                },
                capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30,
            )
            self.assertEqual(p_v5.returncode, 0, p_v5.stdout + p_v5.stderr)
            v5_rec = json.loads((tpu_v5_ok / "vm_card.json").read_text(encoding="utf-8"))
            self.assertTrue(v5_rec["ok"])
            self.assertIn("dev:accel0", v5_rec["tpu_signals"])
            self.assertIn("env:TPU_NAME", v5_rec["tpu_signals"])
            self.assertIn("env:PJRT_DEVICE=TPU", v5_rec["tpu_signals"])

    def test_rendered_tpu_script_includes_vm_gate_and_launcher_maps_card_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec_p = _write_spec(root, card="V6E1", shape="standard", max_rate=4.5, cap=5.0, salvage=())
            spec = WindowSpec.from_file(spec_p)
            sh = render_vm_script(spec, resolve_card("V6E1"), bundle_filename="b.tar.gz")
            self.assertIn("CR_VM_CARD_EOF", sh)
            self.assertIn("no live TPU device detected", sh)

            # End-to-end launcher maps TPU rc=42 + vm_card.json ok=false -> card_mismatch (failed-Google)
            clk = FakeClock()
            sim = MultiPoolSimColab(
                clock=clk,
                usage=usage_text(rate=4.2, n=1, balance=100.0),
                polls=lambda n, env: (rec(rc=CARD_CHECK_FAIL_RC), ["CR_CARD_MISMATCH: no live TPU device"]),
                remote_files={
                    "/content/demo_job_out/vm_card.json": json.dumps({
                        "requested_card": "V6E1", "accelerator_type": "tpu", "ok": False,
                        "tpu_detected": False, "vcpus": 44, "ram_gib": 170.0,
                    }) + "\n",
                },
            )
            out_dir = root / "tpu_mm"
            res = launch_window(spec_p, out_dir, colab=sim, clock=clk.now, sleep=clk.sleep, state_dir=root / "st")
            self.assertEqual(res["status"], "card_mismatch")
            self.assertEqual(res["refusal"]["code"], "CARD_MISMATCH")
            self.assertEqual(res["outcome_bucket"], "failed-Google")
            self.assertTrue(res["session_stopped_confirmed"])
            self.assertIn("vm_card.json", res["salvaged_outputs"])
            saved_card = json.loads((out_dir / "vm_card.json").read_text(encoding="utf-8"))
            self.assertEqual((saved_card["vcpus"], saved_card["ram_gib"], saved_card["tpu_detected"]), (44, 170.0, False))


if __name__ == "__main__":
    unittest.main()
