"""Tests for platform card catalog, TPU shapes, pool keys, study reservation, and sealed sandbox."""

import contextlib
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from colab_runner.cards import (
    CARDS,
    CARD_CHECK_FAIL_RC,
    PLATFORM_FACTS_UPDATED,
    StudyLedger,
    _load_json_dict,
    pool_key_for_card,
    pool_key_for_session_row,
    resolve_card,
    shape_row_label,
    validate_card_and_shape,
    vm_card_check_py,
)
from colab_runner.colab_cli import CliResult, Colab, parse_sessions_output
from colab_runner.errors import Refused
from colab_runner.manifest import WindowSpec, _parse_preregistration, render_vm_script, stage_inputs
from colab_runner.runner import Runner


def _minimal_spec_dict(files=None, *, root=".", deny_globs=None, sealed=None, min_vram_by_card=None) -> dict:
    inp = {"root": root, "files": files or []}
    if deny_globs is not None:
        inp["deny_globs"] = deny_globs
    if sealed is not None:
        inp["sealed"] = sealed
    comp = {
        "card": "G4",
        "shape": "standard",
        "max_rate": 10.5,
        "cap": 8.0,
        "wall_s": 1800,
        "cleanup_bound_s": 600,
    }
    if min_vram_by_card is not None:
        comp["min_vram_mib_by_card"] = min_vram_by_card
    return {
        "schema_version": 1,
        "project": {"repo": "org/repo", "study": "study-alpha", "job": "job1", "description": "demo"},
        "compute": comp,
        "inputs": inp,
        "job": {"run": ["python3 run.py"]},
        "outputs": {"collect": ["out.json"], "salvage": ["setup.log"]},
    }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_readonly(path: Path) -> None:
    if os.name == "posix":
        path.chmod(0o444)
    else:
        path.chmod(stat.S_IREAD)


def _make_writable(path: Path) -> None:
    if path.exists():
        path.chmod(0o644 if os.name == "posix" else (stat.S_IWRITE | stat.S_IREAD))


class CardCatalogTest(unittest.TestCase):
    def test_known_cards_shapes_pools_tpu_and_unavailable_card(self):
        self.assertEqual(PLATFORM_FACTS_UPDATED, "2026-12-09")
        self.assertEqual(CARDS["T4"].pool_ceiling, 2)
        self.assertEqual(CARDS["G4"].shapes, ("standard",))
        self.assertEqual(CARDS["G4"].min_vram_mib, 90000)
        self.assertEqual(CARDS["G4"].min_rate, 10.05)
        self.assertEqual(shape_row_label("standard"), "Standard")
        self.assertEqual(shape_row_label("high-mem"), "High-RAM")

        spec, shape = validate_card_and_shape("cpu", None)
        self.assertEqual((spec.name, spec.cli_flag, shape), ("CPU", "--cpu", None))

        g4_spec, g4_shape = validate_card_and_shape("G4", "standard")
        self.assertEqual((g4_spec.name, g4_spec.cli_flag, g4_shape), ("G4", "--gpu", "standard"))

        spec, shape = validate_card_and_shape("a100-80gb", "high-mem")
        self.assertEqual((spec.name, spec.cli_gpu, shape), ("A100_80GB", "A100", "high-mem"))
        self.assertEqual(pool_key_for_card(resolve_card("A100"), "standard"), "A100_40GB")
        self.assertEqual(pool_key_for_card(resolve_card("A100"), "high-mem"), "A100_80GB")
        self.assertEqual(pool_key_for_session_row({"hardware": "A100", "shape": "High-RAM"}), "A100_80GB")
        self.assertEqual(pool_key_for_session_row({"hardware": "A100", "shape": "Standard"}), "A100_40GB")
        self.assertEqual(pool_key_for_session_row({"hardware": "CPU", "shape": "High-RAM"}), "CPU")

        # TPU V5E1/V6E1 match real colab sessions `Shape: Standard` + `--tpu`
        tpu_spec, tpu_shape = validate_card_and_shape("V5E1", "standard")
        self.assertEqual((tpu_spec.name, tpu_spec.cli_flag, tpu_shape), ("V5E1", "--tpu", "standard"))

        bad_cases = [
            ("UNKNOWN_GPU", "standard", "CARD_UNKNOWN"),
            ("H100", "standard", "CARD_UNAVAILABLE"),
            ("CPU", "standard", "SHAPE_NOT_FOR_CPU"),
            ("G4", None, "SHAPE_REQUIRED"),
            ("G4", "ultra", "SHAPE_INVALID"),
            ("G4", "high-mem", "SHAPE_HIGH_MEM_UNAVAILABLE"),
            ("L4", "high-mem", "SHAPE_HIGH_MEM_UNAVAILABLE"),
            ("A100_80GB", "standard", "SHAPE_STANDARD_UNAVAILABLE"),
            ("V5E1", "high-mem", "SHAPE_HIGH_MEM_UNAVAILABLE"),
        ]
        for card, sh, code in bad_cases:
            with self.subTest(card=card, shape=sh, code=code):
                with self.assertRaises(Refused) as ctx:
                    validate_card_and_shape(card, sh)
                self.assertEqual(ctx.exception.code, code)

    def test_study_ledger_reserves_card_and_refuses_card_mixing(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = StudyLedger(Path(tmp) / "ledger.json")
            ledger.reserve_card("study-a", "G4", session="s1", window_id="w1")
            ledger.check_card("study-a", "G4")
            ledger.check_card("study-a", "CPU")  # CPU dry runs never lock GPU card
            with self.assertRaises(Refused) as ctx:
                ledger.reserve_card("study-a", "A100", session="s2", window_id="w2")
            self.assertEqual(ctx.exception.code, "CARD_MIX_REFUSED")
            # Item 9: releasing an un-opened reservation clears the lock so another card can reserve.
            ledger.release_reservation("study-a", window_id="w1")
            ledger.reserve_card("study-a", "A100", session="s2", window_id="w2")
            ledger.record_window("study-a", {
                "window_id": "w2", "session": "s2", "card": "A100", "card_class": "gpu",
                "shape": "standard", "status": "done", "opened": True,
            })
            # Releasing a third window when w2 already opened preserves the A100 lock.
            ledger.reserve_card("study-a", "A100", session="s3", window_id="w3")
            ledger.release_reservation("study-a", window_id="w3")
            with self.assertRaises(Refused) as ctx:
                ledger.reserve_card("study-a", "T4", session="s4", window_id="w4")
            self.assertEqual(ctx.exception.code, "CARD_MIX_REFUSED")

            # Item 2 (FIX-3): failed open with unconfirmed stop preserves reservation & card lock.
            ledger.reserve_card("study-unstop", "G4", session="su1", window_id="wu1")
            ledger.record_window("study-unstop", {
                "window_id": "wu1", "session": "su1", "card": "G4", "card_class": "gpu",
                "shape": "standard", "status": "open_failed", "opened": False,
                "session_stopped_confirmed": False,
            })
            with self.assertRaises(Refused) as ctx:
                ledger.reserve_card("study-unstop", "A100", session="su2", window_id="wu2")
            self.assertEqual(ctx.exception.code, "CARD_MIX_REFUSED")

            # Item 2 (FIX-3): legacy pre-0.2.0 entries without opened/card_class count as opened GPU locks.
            legacy_path = Path(tmp) / "legacy_ledger.json"
            legacy_path.write_text(json.dumps({
                "schema_version": 1,
                "studies": {
                    "study-legacy": {
                        "card": "G4",
                        "reservations": [],
                        "windows": [{"window_id": "old-w1", "session": "old-s1", "card": "G4"}],
                    }
                },
            }), encoding="utf-8")
            legacy_ledger = StudyLedger(legacy_path)
            legacy_ledger.reserve_card("study-legacy", "G4", session="s-new", window_id="w-new")
            legacy_ledger.release_reservation("study-legacy", window_id="w-new")
            legacy_ledger.record_window("study-legacy", {
                "window_id": "w-new", "session": "s-new", "card": "G4", "card_class": "gpu",
                "status": "open_failed", "opened": False, "session_stopped_confirmed": True,
            })
            with self.assertRaises(Refused) as ctx:
                legacy_ledger.reserve_card("study-legacy", "A100", session="s-a", window_id="w-a")
            self.assertEqual(ctx.exception.code, "CARD_MIX_REFUSED")

    def test_vm_card_check_script_verifies_name_vram_and_compute_cap(self):
        if os.name != "posix":
            self.skipTest("shell script helper test requires POSIX")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            smi = root / "nvidia-smi"
            out_dir = root / "out"
            py_src = vm_card_check_py(resolve_card("G4"))

            smi.write_text("#!/bin/sh\necho 'NVIDIA RTX PRO 6000 Blackwell, 97887, 12.0'\n", encoding="utf-8")
            smi.chmod(smi.stat().st_mode | stat.S_IEXEC)
            env = dict(os.environ, CR_OUT_DIR=str(out_dir), CR_NVIDIA_SMI=str(smi))
            ok_proc = subprocess.run([sys.executable, "-c", py_src], env=env, capture_output=True, text=True,
                                     stdin=subprocess.DEVNULL, timeout=30)
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
            self.assertTrue(json.loads((out_dir / "vm_card.json").read_text())["ok"])

            smi.write_text("#!/bin/sh\necho 'Tesla T4, 15360, 7.5'\n", encoding="utf-8")
            bad_proc = subprocess.run([sys.executable, "-c", py_src], env=env, capture_output=True, text=True,
                                      stdin=subprocess.DEVNULL, timeout=30)
            self.assertEqual(bad_proc.returncode, CARD_CHECK_FAIL_RC)
            self.assertIn("CR_CARD_MISMATCH:", bad_proc.stdout)
            self.assertFalse(json.loads((out_dir / "vm_card.json").read_text())["ok"])


class ManifestSandboxTest(unittest.TestCase):
    def test_toml_json_job_name_per_card_vram_and_validation_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(Refused) as ctx:
                WindowSpec.from_file(root / "missing.toml")
            self.assertEqual(ctx.exception.code, "SPEC_NOT_FOUND")

            bad_json = root / "bad.json"
            bad_json.write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(Refused) as ctx:
                WindowSpec.from_file(bad_json)
            self.assertEqual(ctx.exception.code, "SPEC_INVALID")

            bad_job = _minimal_spec_dict(min_vram_by_card={"T4": 14000, "G4": 90000})
            bad_job["project"]["job"] = "bad/job"
            with self.assertRaises(Refused) as ctx:
                WindowSpec.from_mapping(bad_job, base_dir=root)
            self.assertEqual(ctx.exception.code, "SPEC_INVALID")

            good_job = _minimal_spec_dict(min_vram_by_card={"T4": 14000, "G4": 90000})
            spec_v = WindowSpec.from_mapping(good_job, base_dir=root)
            self.assertEqual(spec_v.vram_floor_for(resolve_card("T4")), 14000)
            self.assertEqual(spec_v.vram_floor_for(resolve_card("G4")), 90000)

            good_toml = root / "good.toml"
            good_toml.write_text(
                'schema_version = 1\n'
                '[project]\nrepo = "o/r"\nstudy = "s"\njob = "j_1-a"\n'
                '[compute]\ncard = "CPU"\ncap = 2.0\nwall_s = 600\n'
                '[inputs]\nfiles = ["a.txt"]\n'
                '[job]\nrun = ["echo ok"]\n',
                encoding="utf-8",
            )
            spec = WindowSpec.from_file(good_toml)
            self.assertEqual((spec.card, spec.shape, spec.max_rate), ("CPU", None, 0.26))

            data = _minimal_spec_dict()
            data["outputs"]["collect"] = ["../escape.txt"]
            with self.assertRaises(Refused) as ctx:
                WindowSpec.from_mapping(data, base_dir=root)
            self.assertEqual(ctx.exception.code, "OUTPUT_PATH_INVALID")

    def test_sealed_gate_refusals_and_verified_preregistration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            (repo / ".git").mkdir(parents=True)
            (repo / "ok.txt").write_text("clean\n", encoding="utf-8")
            (repo / "staging-dir").mkdir()
            (repo / "staging-dir" / "hold.txt").write_text("holdout\n", encoding="utf-8")
            (repo / "sealed-eval").mkdir()
            (repo / "sealed-eval" / "item.json").write_text("{}\n", encoding="utf-8")
            (repo / "sealed-eval" / "extra.json").write_text("{}\n", encoding="utf-8")

            sealed_root = root / "sealed-data-root"
            sealed_root.mkdir()
            (sealed_root / "items.jsonl").write_text('{"id": 1}\n', encoding="utf-8")

            outside_repo = root / "external-data"
            outside_repo.mkdir()
            (outside_repo / "data.txt").write_text("external\n", encoding="utf-8")

            # 1a: whole-path sealed root refused without [inputs.sealed]
            spec_sealed_root = WindowSpec.from_mapping(
                _minimal_spec_dict(["items.jsonl"], root=str(sealed_root)), base_dir=repo
            )
            with self.assertRaises(Refused) as ctx:
                stage_inputs(spec_sealed_root, root / "b0.tar.gz")
            self.assertEqual(ctx.exception.code, "SEALED_DATA_REFUSED")

            # 1b: root outside spec repository refused without [inputs.sealed]
            spec_outside = WindowSpec.from_mapping(
                _minimal_spec_dict(["data.txt"], root=str(outside_repo)), base_dir=repo
            )
            with self.assertRaises(Refused) as ctx:
                stage_inputs(spec_outside, root / "b1.tar.gz")
            self.assertEqual(ctx.exception.code, "SEALED_DATA_REFUSED")

            # 1c: caller custom deny_globs (`staging*`) refused
            spec_deny = WindowSpec.from_mapping(
                _minimal_spec_dict(["staging-dir/hold.txt"], deny_globs=["staging*"]), base_dir=repo
            )
            with self.assertRaises(Refused) as ctx:
                stage_inputs(spec_deny, root / "b2.tar.gz")
            self.assertEqual(ctx.exception.code, "SEALED_DATA_REFUSED")

            # Build valid pre-registration file
            prereg = repo / "prereg.md"
            prereg_body = (
                "# Pre-registration\n"
                "Study: study-alpha\n"
                "Allowed cards: G4\n"
                "Allowed host: colab.google.com\n"
                "sealed_path: sealed-eval/item.json\n"
            ).encode("utf-8")
            prereg.write_bytes(prereg_body)
            _make_readonly(prereg)
            prereg_sha = _sha256_bytes(prereg_body)
            try:
                sealed_cfg = {
                    "preregistration_path": "prereg.md",
                    "preregistration_sha256": prereg_sha,
                    "allowed_cards": ["G4"],
                    "allowed_host": "colab.google.com",
                }

                # 2a: wrong sha256 -> SEALED_PREREG_INVALID
                bad_sha = dict(sealed_cfg, preregistration_sha256="0" * 64)
                spec_bad_sha = WindowSpec.from_mapping(
                    _minimal_spec_dict(["sealed-eval/item.json"], sealed=bad_sha), base_dir=repo
                )
                with self.assertRaises(Refused) as ctx:
                    stage_inputs(spec_bad_sha, root / "b_sha.tar.gz")
                self.assertEqual(ctx.exception.code, "SEALED_PREREG_INVALID")

                # 2b: writable pre-registration file -> SEALED_PREREG_INVALID
                _make_writable(prereg)
                spec_valid = WindowSpec.from_mapping(
                    _minimal_spec_dict(["sealed-eval/item.json"], sealed=sealed_cfg), base_dir=repo
                )
                with self.assertRaises(Refused) as ctx:
                    stage_inputs(spec_valid, root / "b_writable.tar.gz")
                self.assertEqual(ctx.exception.code, "SEALED_PREREG_INVALID")
                _make_readonly(prereg)

                # 2c: study id missing -> SEALED_PREREG_INVALID
                bad_study = _minimal_spec_dict(["sealed-eval/item.json"], sealed=sealed_cfg)
                bad_study["project"]["study"] = "other-study"
                spec_bad_study = WindowSpec.from_mapping(bad_study, base_dir=repo)
                with self.assertRaises(Refused) as ctx:
                    stage_inputs(spec_bad_study, root / "b_study.tar.gz")
                self.assertEqual(ctx.exception.code, "SEALED_PREREG_INVALID")

                # 2d: unlisted sealed path -> SEALED_PREREG_INVALID
                spec_unlisted = WindowSpec.from_mapping(
                    _minimal_spec_dict(["sealed-eval/item.json", "sealed-eval/extra.json"], sealed=sealed_cfg),
                    base_dir=repo,
                )
                with self.assertRaises(Refused) as ctx:
                    stage_inputs(spec_unlisted, root / "b_unlisted.tar.gz")
                self.assertEqual(ctx.exception.code, "SEALED_PREREG_INVALID")

                # 2e: glob in pre-registration paths -> SEALED_PREREG_INVALID
                glob_prereg = repo / "prereg_glob.md"
                glob_bytes = (
                    b"study: study-alpha\n"
                    b"allowed_cards: G4\n"
                    b"allowed_host: colab.google.com\n"
                    b"sealed_path: sealed-eval/*.json\n"
                )
                glob_prereg.write_bytes(glob_bytes)
                _make_readonly(glob_prereg)
                try:
                    spec_glob = WindowSpec.from_mapping(
                        _minimal_spec_dict(
                            ["sealed-eval/item.json"],
                            sealed=dict(sealed_cfg, preregistration_path="prereg_glob.md",
                                        preregistration_sha256=_sha256_bytes(glob_bytes)),
                        ),
                        base_dir=repo,
                    )
                    with self.assertRaises(Refused) as ctx:
                        stage_inputs(spec_glob, root / "b_glob.tar.gz")
                    self.assertEqual(ctx.exception.code, "SEALED_PREREG_INVALID")
                finally:
                    _make_writable(glob_prereg)

                # Item 8: prose-only mention without structured study/cards/host -> SEALED_PREREG_INVALID
                prose_prereg = repo / "prereg_prose.md"
                prose_bytes = (
                    b"# Note\n"
                    b"This disclaimer does not cover study-alpha on G4 at colab.google.com.\n"
                    b"sealed_path: sealed-eval/item.json\n"
                )
                prose_prereg.write_bytes(prose_bytes)
                _make_readonly(prose_prereg)
                try:
                    spec_prose = WindowSpec.from_mapping(
                        _minimal_spec_dict(
                            ["sealed-eval/item.json"],
                            sealed=dict(sealed_cfg, preregistration_path="prereg_prose.md",
                                        preregistration_sha256=_sha256_bytes(prose_bytes)),
                        ),
                        base_dir=repo,
                    )
                    with self.assertRaises(Refused) as ctx:
                        stage_inputs(spec_prose, root / "b_prose.tar.gz")
                    self.assertEqual(ctx.exception.code, "SEALED_PREREG_INVALID")
                finally:
                    _make_writable(prose_prereg)

                other_study_prereg = repo / "prereg_other_study.md"
                other_bytes = (
                    b"study: other-study\n"
                    b"allowed_cards: G4\n"
                    b"allowed_host: colab.google.com\n"
                    b"sealed_path: sealed-eval/item.json\n"
                    b"# Prose mention: not study-alpha\n"
                )
                other_study_prereg.write_bytes(other_bytes)
                _make_readonly(other_study_prereg)
                try:
                    spec_other = WindowSpec.from_mapping(
                        _minimal_spec_dict(
                            ["sealed-eval/item.json"],
                            sealed=dict(sealed_cfg, preregistration_path="prereg_other_study.md",
                                        preregistration_sha256=_sha256_bytes(other_bytes)),
                        ),
                        base_dir=repo,
                    )
                    with self.assertRaises(Refused) as ctx:
                        stage_inputs(spec_other, root / "b_other.tar.gz")
                    self.assertEqual(ctx.exception.code, "SEALED_PREREG_INVALID")
                finally:
                    _make_writable(other_study_prereg)

                # Item 6: pre-registration binds resolved path location, never just relative filename
                (repo / "sealed-a").mkdir()
                sealed_a_item = repo / "sealed-a" / "items.jsonl"
                sealed_a_item.write_text('{"id": 1}\n', encoding="utf-8")
                elsewhere = root / "elsewhere" / "sealed-b-holdout"
                elsewhere.mkdir(parents=True)
                (elsewhere / "items.jsonl").write_text('{"id": 99}\n', encoding="utf-8")
                loc_prereg = repo / "prereg_loc.md"
                loc_bytes = (
                    b"study: study-alpha\n"
                    b"allowed_cards: G4\n"
                    b"allowed_host: colab.google.com\n"
                    b"sealed_path: sealed-a/items.jsonl\n"
                )
                loc_prereg.write_bytes(loc_bytes)
                _make_readonly(loc_prereg)
                try:
                    loc_sealed_cfg = dict(
                        sealed_cfg,
                        preregistration_path="prereg_loc.md",
                        preregistration_sha256=_sha256_bytes(loc_bytes),
                    )
                    spec_ok_loc = WindowSpec.from_mapping(
                        _minimal_spec_dict(["items.jsonl"], root="sealed-a", sealed=loc_sealed_cfg),
                        base_dir=repo,
                    )
                    _, loc_rec = stage_inputs(
                        spec_ok_loc, root / "b_loc_ok.tar.gz", actual_card="G4", live=True, cli_allow_sealed=True
                    )
                    self.assertEqual(loc_rec["resolved_paths"], [str(sealed_a_item.resolve())])
                    self.assertEqual(len(loc_rec["files"]), 1)
                    self.assertEqual(loc_rec["files"][0]["resolved_path"], str(sealed_a_item.resolve()))
                    self.assertEqual(loc_rec["files"][0]["sha256"], _sha256_bytes(sealed_a_item.read_bytes()))

                    spec_bad_loc = WindowSpec.from_mapping(
                        _minimal_spec_dict(["items.jsonl"], root=str(elsewhere), sealed=loc_sealed_cfg),
                        base_dir=repo,
                    )
                    with self.assertRaises(Refused) as ctx:
                        stage_inputs(
                            spec_bad_loc, root / "b_loc_bad.tar.gz", actual_card="G4", live=True, cli_allow_sealed=True
                        )
                    self.assertEqual(ctx.exception.code, "SEALED_PREREG_INVALID")
                finally:
                    _make_writable(loc_prereg)

                # Item 3 (FIX-3): fenced code blocks in Markdown cannot add allowed_cards; duplicate fields refuse.
                for fence in ("```", "~~~"):
                    fenced_prereg = repo / ("prereg_fence_%s.md" % ("bt" if fence == "```" else "tl"))
                    fenced_bytes = (
                        "# Study G4 pre-registration\n"
                        "study: study-alpha\n"
                        "allowed_cards: G4\n"
                        "allowed_host: colab.google.com\n"
                        "sealed_path: sealed-eval/item.json\n\n"
                        "## Example of a different study's config\n"
                        f"{fence}yaml\n"
                        "study: study-alpha\n"
                        "allowed_cards: A100\n"
                        f"{fence}\n"
                    ).encode("utf-8")
                    fenced_prereg.write_bytes(fenced_bytes)
                    _make_readonly(fenced_prereg)
                    try:
                        fenced_cfg_claim_a100 = {
                            "preregistration_path": fenced_prereg.name,
                            "preregistration_sha256": _sha256_bytes(fenced_bytes),
                            "allowed_cards": ["G4", "A100"],
                            "allowed_host": "colab.google.com",
                        }
                        spec_fenced_a100 = WindowSpec.from_mapping(
                            _minimal_spec_dict(["sealed-eval/item.json"], sealed=fenced_cfg_claim_a100),
                            base_dir=repo,
                        )
                        with self.assertRaises(Refused) as ctx:
                            stage_inputs(
                                spec_fenced_a100, root / "b_fenced_a100.tar.gz", actual_card="A100", live=True,
                                cli_allow_sealed=True,
                            )
                        self.assertEqual(ctx.exception.code, "SEALED_DESTINATION_REFUSED")

                        fenced_cfg_g4 = dict(fenced_cfg_claim_a100, allowed_cards=["G4"])
                        spec_fenced_g4 = WindowSpec.from_mapping(
                            _minimal_spec_dict(["sealed-eval/item.json"], sealed=fenced_cfg_g4),
                            base_dir=repo,
                        )
                        with self.assertRaises(Refused) as ctx:
                            stage_inputs(
                                spec_fenced_g4, root / "b_fenced_g4_to_a100.tar.gz", actual_card="A100", live=True,
                                cli_allow_sealed=True,
                            )
                        self.assertEqual(ctx.exception.code, "SEALED_DESTINATION_REFUSED")

                        _, ok_rec = stage_inputs(
                            spec_fenced_g4, root / ("b_fenced_g4_%s.tar.gz" % fenced_prereg.stem),
                            actual_card="G4", live=True, cli_allow_sealed=True,
                        )
                        self.assertEqual(ok_rec["destination"]["allowed_cards"], ["G4"])
                    finally:
                        _make_writable(fenced_prereg)

                for dup_line in (
                    b"allowed_cards: A100\n",
                    b"study: study-alpha\n",
                    b"allowed_host: colab.google.com\n",
                    b"sealed_paths: [sealed-eval/extra.json]\n",
                ):
                    dup_raw = prereg_body + dup_line
                    with self.assertRaises(Refused) as ctx:
                        _parse_preregistration(Path("dup.md"), dup_raw)
                    self.assertEqual(ctx.exception.code, "SEALED_PREREG_INVALID")

                dup_json = b'{"study": "s1", "study": "s1", "allowed_cards": ["G4"], "allowed_host": "colab.google.com", "sealed_paths": ["a.txt"]}'
                with self.assertRaises(Refused) as ctx:
                    _parse_preregistration(Path("dup.json"), dup_json)
                self.assertEqual(ctx.exception.code, "SEALED_PREREG_INVALID")

                # Follow-up Item 1: 4-space indented fence inside ```markdown does NOT close the fence prematurely.
                indented_prereg = repo / "prereg_indented_fence.md"
                indented_bytes = (
                    "study: study-alpha\n"
                    "allowed_host: colab.google.com\n"
                    "sealed_path: sealed-eval/item.json\n\n"
                    "## Example of another study's config\n"
                    "```markdown\n"
                    "    ```\n"
                    "allowed_cards: A100\n"
                    "```\n\n"
                    "allowed_cards: G4\n"
                ).encode("utf-8")
                indented_prereg.write_bytes(indented_bytes)
                _make_readonly(indented_prereg)
                try:
                    ind_cfg = {
                        "preregistration_path": indented_prereg.name,
                        "preregistration_sha256": _sha256_bytes(indented_bytes),
                        "allowed_cards": ["G4", "A100"],
                        "allowed_host": "colab.google.com",
                    }
                    spec_ind_a100 = WindowSpec.from_mapping(
                        _minimal_spec_dict(["sealed-eval/item.json"], sealed=ind_cfg),
                        base_dir=repo,
                    )
                    with self.assertRaises(Refused) as ctx:
                        stage_inputs(
                            spec_ind_a100, root / "b_ind_a100.tar.gz", actual_card="A100", live=True,
                            cli_allow_sealed=True,
                        )
                    self.assertEqual(ctx.exception.code, "SEALED_DESTINATION_REFUSED")

                    spec_ind_g4 = WindowSpec.from_mapping(
                        _minimal_spec_dict(["sealed-eval/item.json"], sealed=dict(ind_cfg, allowed_cards=["G4"])),
                        base_dir=repo,
                    )
                    _, ok_ind = stage_inputs(
                        spec_ind_g4, root / "b_ind_g4.tar.gz", actual_card="G4", live=True, cli_allow_sealed=True,
                    )
                    self.assertEqual(ok_ind["destination"]["allowed_cards"], ["G4"])
                finally:
                    _make_writable(indented_prereg)

                # Item 7: directory without any `.git` above the spec treats inputs.root as outside-repo
                no_repo = root / "no_git_dir"
                holdout_dir = no_repo / "holdout-items"
                holdout_dir.mkdir(parents=True)
                (holdout_dir / "items.jsonl").write_text('{"id": 2}\n', encoding="utf-8")
                no_repo_spec = WindowSpec.from_mapping(
                    _minimal_spec_dict(["items.jsonl"], root="./holdout-items"),
                    base_dir=no_repo,
                )
                with self.assertRaises(Refused) as ctx:
                    stage_inputs(no_repo_spec, root / "b_norepo.tar.gz")
                self.assertEqual(ctx.exception.code, "SEALED_DATA_REFUSED")

                # 3a: wrong card destination -> SEALED_DESTINATION_REFUSED
                with self.assertRaises(Refused) as ctx:
                    stage_inputs(spec_valid, root / "b_card.tar.gz", actual_card="T4", live=True, cli_allow_sealed=True)
                self.assertEqual(ctx.exception.code, "SEALED_DESTINATION_REFUSED")

                # 3b: wrong host destination -> SEALED_DESTINATION_REFUSED
                with self.assertRaises(Refused) as ctx:
                    stage_inputs(spec_valid, root / "b_host.tar.gz", actual_card="G4",
                                 actual_host="other.example.com", live=True, cli_allow_sealed=True)
                self.assertEqual(ctx.exception.code, "SEALED_DESTINATION_REFUSED")

                # 4: live run without --allow-sealed -> ALLOW_SEALED_REQUIRED
                with self.assertRaises(Refused) as ctx:
                    stage_inputs(spec_valid, root / "b_flag.tar.gz", actual_card="G4", live=True, cli_allow_sealed=False)
                self.assertEqual(ctx.exception.code, "ALLOW_SEALED_REQUIRED")

                # Happy verified live sealed staging + recorded metadata
                bundle = root / "bundle.tar.gz"
                staged, sealed_rec = stage_inputs(
                    spec_valid, bundle, actual_card="G4", live=True, cli_allow_sealed=True
                )
                self.assertEqual([s.dst for s in staged], ["sealed-eval/item.json"])
                self.assertEqual(sealed_rec["preregistration_sha256"], prereg_sha)
                self.assertEqual(sealed_rec["sealed_files"], ["sealed-eval/item.json"])
                self.assertTrue(sealed_rec["destination"]["verified"])
                with tarfile.open(bundle, "r:gz") as tf:
                    self.assertEqual(tf.getnames(), ["sealed-eval/item.json"])
            finally:
                _make_writable(prereg)

            # Traversal, missing file, bad root, and symlink still refused
            with self.assertRaises(Refused) as ctx:
                WindowSpec.from_mapping(_minimal_spec_dict(["../secret.txt"]), base_dir=repo)
            self.assertEqual(ctx.exception.code, "INPUT_PATH_OUTSIDE_ROOT")

            spec_missing = WindowSpec.from_mapping(_minimal_spec_dict(["does-not-exist.txt"]), base_dir=repo)
            with self.assertRaises(Refused) as ctx:
                stage_inputs(spec_missing, root / "bm.tar.gz")
            self.assertEqual(ctx.exception.code, "INPUT_FILE_MISSING")

            bad_root_data = _minimal_spec_dict(["ok.txt"], root="no-such-dir")
            with self.assertRaises(Refused) as ctx:
                stage_inputs(WindowSpec.from_mapping(bad_root_data, base_dir=repo), root / "br.tar.gz")
            self.assertEqual(ctx.exception.code, "INPUT_ROOT_INVALID")

            sym_spec = WindowSpec.from_mapping(_minimal_spec_dict(["ok.txt"]), base_dir=repo)
            with mock.patch("colab_runner.manifest._is_link", side_effect=[False, True]):
                with self.assertRaises(Refused) as ctx:
                    stage_inputs(sym_spec, root / "bs.tar.gz")
                self.assertEqual(ctx.exception.code, "INPUT_SYMLINK_REFUSED")

            script = render_vm_script(spec_valid, resolve_card("G4"), bundle_filename="b.tar.gz")
            self.assertIn("export OMP_NUM_THREADS=4", script)
            self.assertIn("CR_CARD_MISMATCH:", script)


class AdditionalCardCliRunnerTest(unittest.TestCase):
    def test_pool_keys_ledger_cli_wrappers_and_runner_checks(self):
        self.assertIsNone(pool_key_for_session_row({}))
        self.assertEqual(pool_key_for_session_row({"hardware": "T4", "shape": "Standard"}), "T4")
        self.assertEqual(pool_key_for_session_row({"hardware": "A100", "shape": "Standard"}), "A100_40GB")
        self.assertEqual(pool_key_for_session_row({"hardware": "A100", "shape": "High-RAM"}), "A100_80GB")
        self.assertEqual(pool_key_for_session_row({"hardware": "A100 80GB"}), "A100_80GB")
        self.assertEqual(pool_key_for_session_row({"hardware": "A100 40GB"}), "A100_40GB")
        self.assertIsNone(pool_key_for_session_row({"hardware": "UNKNOWN"}))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corrupt = root / "bad.json"
            corrupt.write_text("{bad json", encoding="utf-8")
            self.assertEqual(_load_json_dict(corrupt), {})

            ledger_p = root / "ledger.json"
            ledger = StudyLedger(ledger_p)
            ledger.record_window("", {"card": "G4"})
            corrupt_ledger = root / "corrupt_ledger.json"
            corrupt_ledger.write_text("[1, 2]", encoding="utf-8")
            StudyLedger(corrupt_ledger).record_window(
                "st", {"card_class": "gpu", "opened": True, "card": "L4", "window_id": "w", "session": "s"}
            )
            self.assertEqual(json.loads(corrupt_ledger.read_text(encoding="utf-8"))["studies"]["st"]["card"], "L4")

            # Colab CLI wrappers: CPU, TPU (--tpu), A100_80GB (--high-mem), upload, sessions, restart, usage
            calls: list[list[str]] = []
            cli = Colab(["colab"])
            with mock.patch.object(cli, "run", side_effect=lambda args, timeout=60.0: calls.append(list(args)) or CliResult(0, "")):
                cli.new_session("s1", card="CPU", shape=None, cli_flag="--cpu")
                cli.new_session("s2", card="V5E1", shape="standard", cli_flag="--tpu")
                cli.new_session("s3", card="A100", shape="high-mem", cli_flag="--gpu")
                cli.upload("s1", "a", "/content/a")
                cli.sessions()
                cli.restart_kernel("s1")
                cli.usage()
            self.assertEqual(calls[0], ["new", "--high-mem", "-s", "s1"])
            self.assertEqual(calls[1], ["new", "--tpu", "v5e1", "-s", "s2"])
            self.assertEqual(calls[2], ["new", "--gpu", "A100", "--high-mem", "-s", "s3"])
            self.assertEqual(calls[3][:4], ["upload", "-s", "s1", "a"])
            self.assertEqual(calls[4], ["sessions"])
            self.assertEqual(calls[5], ["restart-kernel", "-s", "s1"])
            self.assertEqual(calls[6], ["usage"])
            self.assertEqual(parse_sessions_output("header without bracket\n"), [])

            # Runner opened_monotonic & pre_opened=True file out_dir refusals
            file_out = root / "existing_file"
            file_out.write_text("x", encoding="utf-8")
            with self.assertRaises(Refused) as ctx:
                Runner(Colab(), "s1", root / "o1").run(script="/content/x.sh", wall_s=60, opened_monotonic=float("nan"))
            self.assertEqual(ctx.exception.code, "SETTING_INVALID")
            with self.assertRaises(Refused) as ctx:
                Runner(Colab(), "s1", file_out, pre_opened=True).run(script="/content/x.sh", wall_s=60)
            self.assertEqual(ctx.exception.code, "OUT_DIR_INVALID")

            # JSON/TOML pre-registration parsers and WindowSpec edge validations
            json_prereg = json.dumps({
                "study": "s1", "allowed_cards": ["G4"], "allowed_host": "colab.google.com", "sealed_paths": ["a/b.txt"]
            }).encode("utf-8")
            self.assertEqual(_parse_preregistration(Path("p.json"), json_prereg)["sealed_paths"], ["a/b.txt"])
            with self.assertRaises(Refused) as ctx:
                _parse_preregistration(Path("p.json"), b"{bad")
            self.assertEqual(ctx.exception.code, "SEALED_PREREG_INVALID")
            toml_prereg = (
                b'study = "s1"\nallowed_cards = ["G4"]\nallowed_host = "colab.google.com"\n'
                b'sealed_paths = ["a/b.txt"]\n'
            )
            self.assertEqual(_parse_preregistration(Path("p.toml"), toml_prereg)["sealed_paths"], ["a/b.txt"])
            with self.assertRaises(Refused) as ctx:
                _parse_preregistration(Path("p.toml"), b"=[")
            self.assertEqual(ctx.exception.code, "SEALED_PREREG_INVALID")

            scalar_vram = _minimal_spec_dict()
            scalar_vram["compute"]["min_vram_mib"] = 16000
            self.assertEqual(WindowSpec.from_mapping(scalar_vram, base_dir=root).vram_floor_for(resolve_card("G4")), 16000)

            arr_json = root / "arr.json"
            arr_json.write_text("[1, 2]", encoding="utf-8")
            with self.assertRaises(Refused) as ctx:
                WindowSpec.from_file(arr_json)
            self.assertEqual(ctx.exception.code, "SPEC_INVALID")

            legacy = _minimal_spec_dict()
            legacy["inputs"]["allow_sealed"] = True
            with self.assertRaises(Refused) as ctx:
                WindowSpec.from_mapping(legacy, base_dir=root)
            self.assertEqual(ctx.exception.code, "SPEC_INVALID")

            no_run = _minimal_spec_dict()
            no_run["job"]["run"] = []
            with self.assertRaises(Refused) as ctx:
                WindowSpec.from_mapping(no_run, base_dir=root)
            self.assertEqual(ctx.exception.code, "SPEC_INVALID")

            # Unknown keys/tables (including removed [publish] / project.data_class) refuse upfront with SPEC_INVALID
            unknown_cases = [
                lambda d: d.__setitem__("publish", {"enabled": True}),
                lambda d: d["project"].__setitem__("data_class", "public"),
                lambda d: d["compute"].__setitem__("extra_budget", 1.0),
                lambda d: d["inputs"].__setitem__("extra_flag", True),
                lambda d: d["inputs"].__setitem__("files", [{"src": "a.txt", "dst": "a.txt", "mode": "0644"}]),
                lambda d: d["job"].__setitem__("after", ["echo hi"]),
                lambda d: d["outputs"].__setitem__("upload", True),
                lambda d: d["inputs"].__setitem__(
                    "sealed",
                    {
                        "preregistration_path": "p.md",
                        "preregistration_sha256": "0" * 64,
                        "allowed_cards": ["G4"],
                        "allowed_host": "colab.google.com",
                        "extra": 1,
                    },
                ),
            ]
            for mutate in unknown_cases:
                bad_u = _minimal_spec_dict()
                mutate(bad_u)
                with self.assertRaises(Refused) as ctx_u:
                    WindowSpec.from_mapping(bad_u, base_dir=root)
                self.assertEqual(ctx_u.exception.code, "SPEC_INVALID")
            for stale_mut in unknown_cases[:2]:
                bad_stale = _minimal_spec_dict()
                stale_mut(bad_stale)
                with self.assertRaises(Refused) as ctx_s:
                    WindowSpec.from_mapping(bad_stale, base_dir=root)
                self.assertIn("hf upload", ctx_s.exception.message)

            for bad_parts in (0, -2, True, 1.5, "2"):
                bad_dp = _minimal_spec_dict()
                bad_dp["outputs"]["download_parts"] = bad_parts
                with self.assertRaises(Refused) as ctx_dp:
                    WindowSpec.from_mapping(bad_dp, base_dir=root)
                self.assertEqual(ctx_dp.exception.code, "SPEC_INVALID")

            good_dp = _minimal_spec_dict()
            good_dp["outputs"]["download_parts"] = 5
            self.assertEqual(WindowSpec.from_mapping(good_dp, base_dir=root).download_parts, 5)

    def test_mixed_in_repo_and_sealed_directory_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kit = root / "kit-repo"
            (kit / ".git").mkdir(parents=True)
            (kit / "job.sh").write_text("echo ok\n", encoding="utf-8")
            ext = root / "sealed-ext"
            (ext / "sub").mkdir(parents=True)
            (ext / "sub" / "a.txt").write_text("alpha\n", encoding="utf-8")
            (ext / "empty").mkdir()
            prereg = ext / "prereg.json"
            prereg_bytes = json.dumps({
                "study": "demo", "allowed_cards": ["G4"], "allowed_host": "colab.google.com", "sealed_paths": ["sub"],
            }).encode("utf-8")
            prereg.write_bytes(prereg_bytes)
            _make_readonly(prereg)
            try:
                spec = WindowSpec.from_mapping({
                    "schema_version": 1,
                    "project": {"repo": "o/r", "study": "demo", "job": "j"},
                    "compute": {"card": "G4", "shape": "standard", "max_rate": 12.0, "cap": 8.0, "wall_s": 900},
                    "inputs": {
                        "root": "..",
                        "files": ["kit-repo/job.sh", {"src": "sealed-ext/sub", "dst": "sub"}],
                        "sealed": {
                            "preregistration_path": "../sealed-ext/prereg.json",
                            "preregistration_sha256": _sha256_bytes(prereg_bytes),
                            "allowed_cards": ["G4"],
                            "allowed_host": "colab.google.com",
                        },
                    },
                    "job": {"run": ["bash kit-repo/job.sh"]},
                }, base_dir=kit)
                staged, sealed_rec = stage_inputs(spec, root / "mix.tar.gz", actual_card="G4", live=True, cli_allow_sealed=True)
                self.assertEqual(sealed_rec["sealed_files"], ["sealed-ext/sub"])
                self.assertEqual([f["dst"] for f in sealed_rec["files"]], ["sub/a.txt"])
                self.assertEqual([s.dst for s in staged], ["kit-repo/job.sh", "sub/a.txt"])
                (kit / "empty").mkdir()
                (kit / "sub").mkdir()
                (kit / "sub" / "a.txt").write_text("k\n", encoding="utf-8")
                for bad_src, code in (("kit-repo/empty", "INPUT_FILE_MISSING"), ("kit-repo/missing", "INPUT_FILE_MISSING")):
                    bad_spec = WindowSpec.from_mapping({
                        "schema_version": 1, "project": {"repo": "o/r", "study": "demo", "job": "j"},
                        "compute": {"card": "G4", "shape": "standard", "max_rate": 12.0, "cap": 8.0, "wall_s": 900},
                        "inputs": {"root": "..", "files": [bad_src]}, "job": {"run": ["echo"]},
                    }, base_dir=kit)
                    with self.assertRaises(Refused) as ctx:
                        stage_inputs(bad_spec, root / "bad.tar.gz")
                    self.assertEqual(ctx.exception.code, code)
                sym_spec = WindowSpec.from_mapping({
                    "schema_version": 1, "project": {"repo": "o/r", "study": "demo", "job": "j"},
                    "compute": {"card": "G4", "shape": "standard", "max_rate": 12.0, "cap": 8.0, "wall_s": 900},
                    "inputs": {"root": "..", "files": ["kit-repo/sub"]}, "job": {"run": ["echo"]},
                }, base_dir=kit)
                with mock.patch("colab_runner.manifest._is_link", side_effect=lambda p: p.name == "a.txt"):
                    with self.assertRaises(Refused) as ctx:
                        stage_inputs(sym_spec, root / "sym.tar.gz")
                    self.assertEqual(ctx.exception.code, "INPUT_SYMLINK_REFUSED")
            finally:
                _make_writable(prereg)


class TpuOpenFixTest(unittest.TestCase):
    def test_tpu_new_session_passes_extended_http_timeout_and_fallback(self):
        from colab_runner.colab_cli import Colab, _resolve_colab_python
        from colab_runner.launcher import launch_window

        self.assertFalse(hasattr(Colab, "unassign_orphans"))
        self.assertIsNone(_resolve_colab_python(["a", "b"], {}))
        self.assertIsNone(_resolve_colab_python(["definitely-no-such-binary-xyz"], {"PATH": ""}))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "colab"
            fake_bin.write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            empty_bin = root / "empty-colab"
            empty_bin.write_text("", encoding="utf-8")
            empty_bin.chmod(0o755)
            txt_bin = root / "txt-colab"
            txt_bin.write_text("echo no shebang\n", encoding="utf-8")
            txt_bin.chmod(0o755)
            direct_bin = root / "direct-colab"
            direct_bin.write_text(f"#!{sys.executable}\n", encoding="utf-8")
            direct_bin.chmod(0o755)
            self.assertIsNone(_resolve_colab_python([str(empty_bin)], {}))
            self.assertIsNone(_resolve_colab_python([str(txt_bin)], {}))
            self.assertEqual(_resolve_colab_python([str(direct_bin)], {}), sys.executable)

            seen_sh: list[tuple[list[str], float, bool]] = []
            c_sh = Colab(argv=(str(fake_bin),), env={"PATH": f"{tmp}:{os.environ.get('PATH', '')}"})
            with mock.patch.object(
                c_sh, "run",
                side_effect=lambda args, timeout=60.0, *, raw_argv=False: (seen_sh.append((list(args), timeout, raw_argv)), CliResult(0, "", ""))[1],
            ):
                res = c_sh.new_session("tpu-s1", card="v5e1", cli_flag="--tpu", timeout=300.0)
            self.assertTrue(res.ok)
            self.assertTrue(c_sh.last_tpu_shim_used)
            full_argv, t_val, is_raw = seen_sh[0]
            self.assertTrue(is_raw)
            self.assertEqual(t_val, 300.0)
            self.assertTrue(Path(full_argv[0]).name.startswith("python"))
            self.assertEqual(full_argv[3:], ["tpu-s1", "v5e1", "295.0"])

            with mock.patch("pathlib.Path.read_text", side_effect=OSError("perm")):
                self.assertIsNone(_resolve_colab_python([str(fake_bin)], {"PATH": tmp}))

            seen_multi: list[tuple[list[str], float]] = []
            logs: list[str] = []
            c_multi = Colab(argv=(sys.executable, "fake_colab.py"), log=logs.append)
            with mock.patch.object(
                c_multi, "run",
                side_effect=lambda args, timeout=60.0, *, raw_argv=False: (seen_multi.append((list(c_multi.argv) + list(args), timeout)), CliResult(1, "", "412"))[1],
            ):
                with mock.patch.object(c_multi, "sessions", return_value=CliResult(0, "[colab] No active sessions found on server.\n", "")):
                    with mock.patch.object(c_multi, "usage", return_value=CliResult(0, "Current balance: 10.00 compute units\nUsage rate: 0.00/hr\nActive assignments: 0\n", "")):
                        with mock.patch.object(c_multi, "stop", return_value=CliResult(0, "", "")):
                            (root / ".git").mkdir()
                            (root / "job.py").write_text("print('ok')\n", encoding="utf-8")
                            spec_p = root / "spec.json"
                            spec_p.write_text(json.dumps({
                                "schema_version": 1,
                                "project": {"repo": "o/r", "study": "tpu-fb", "job": "tpu-open", "description": "test"},
                                "compute": {"card": "V5E1", "shape": "standard", "max_rate": 4.0, "cap": 5.0, "wall_s": 600, "cleanup_bound_s": 1200},
                                "inputs": {"root": ".", "files": ["job.py"]}, "job": {"run": ["python3 job.py"]}, "outputs": {"collect": []},
                            }), encoding="utf-8")
                            fb_out = launch_window(spec_p, root / "out", card="V5E1", cap=5.0, max_rate=4.0, wall_s=600,
                                                   cleanup_bound_s=1200, state_dir=root / "st", colab=c_multi, sleep=lambda _: None)
            self.assertFalse(c_multi.last_tpu_shim_used)
            self.assertEqual(fb_out["tpu_timeout_shim"], "fallback_default_cli")
            self.assertEqual(seen_multi[0][0][:4], [sys.executable, "fake_colab.py", "new", "--tpu"])
            self.assertTrue(any("tpu open timeout shim unavailable" in m for m in logs))

    def _run_open_case(self, *, card="V5E1", wall_s=600, pre_rows="", after_sess=None, new_res=None, new_advance=30.0, root_dir: Path | None = None):
        from colab_runner.colab_cli import Colab
        from colab_runner.launcher import launch_window

        with (contextlib.nullcontext(root_dir) if root_dir is not None else tempfile.TemporaryDirectory()) as tmp:
            root = Path(tmp)
            (root / ".git").mkdir(exist_ok=True)
            (root / "job.py").write_text("print('ok')\n", encoding="utf-8")
            spec_p = root / "spec.json"
            spec_p.write_text(json.dumps({
                "schema_version": 1,
                "project": {"repo": "o/r", "study": "tpu-case", "job": "tpu-open", "description": "test"},
                "compute": {"card": card, "shape": "standard", "max_rate": 4.0, "cap": 5.0, "wall_s": wall_s, "cleanup_bound_s": 1200},
                "inputs": {"root": ".", "files": ["job.py"]}, "job": {"run": ["python3 job.py"]}, "outputs": {"collect": []},
            }), encoding="utf-8")
            t_now = [1000.0]

            def fake_clock():
                t_now[0] += 30.0
                return t_now[0]

            client = mock.MagicMock(spec=Colab)
            client.quarantine_dir = None
            client.log = None
            client.last_tpu_shim_used = None
            sess_seq = [CliResult(0, pre_rows or "[colab] No active sessions found on server.\n", ""),
                        after_sess if after_sess is not None else CliResult(1, "", "sessions read failed")]
            client.sessions.side_effect = lambda timeout=30.0: sess_seq.pop(0) if sess_seq else CliResult(0, pre_rows, "")
            client.usage.return_value = CliResult(0, "Current balance: 100.00 compute units\nUsage rate: 0.00/hr\nActive assignments: 0\n", "")

            def fake_new(session, *, card, shape=None, cli_flag="--gpu", timeout=180.0):
                t_now[0] += new_advance
                return new_res or CliResult(1, "", "Read timed out")

            client.new_session.side_effect = fake_new
            client.stop.return_value = CliResult(0, "[colab] Session not found.\n", "")
            logs: list[str] = []
            out_dir = root / "out"
            res = launch_window(
                spec_p, out_dir, card=card, cap=5.0, max_rate=4.0, wall_s=wall_s, cleanup_bound_s=1200,
                state_dir=root / "st", colab=client, clock=fake_clock, sleep=lambda _: None, log=logs.append,
            )
            return res, out_dir, logs, client, (out_dir / "stop_pending.json").is_file(), (out_dir / "stop_confirmed.json").is_file()

    def test_tpu_timeout_records_unknown_books_conservatively_and_touches_nothing(self):
        from colab_runner.colab_cli import TPU_OPEN_TIMEOUT_S, Colab
        from colab_runner.launcher import launch_window, status_window

        self.assertEqual(TPU_OPEN_TIMEOUT_S, 300.0)
        foreign_pre = "[?] gpu-other | Hardware: L4 | Shape: Standard | Variant: GPU\n"
        for pre_rows, nres in (
            (foreign_pre, CliResult(1, "", "ReadTimeout: timed out")),
            ("", CliResult(124, "", "timeout after 300.0s")),
            ("", CliResult(1, "", "Read timed out")),
            ("", CliResult(1, "", "Failed to issue POST: 504 Gateway Timeout")),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / ".git").mkdir()
                (root / "job.py").write_text("print('ok')\n", encoding="utf-8")
                spec_p = root / "spec.json"
                spec_p.write_text(json.dumps({
                    "schema_version": 1,
                    "project": {"repo": "o/r", "study": "tpu-unk", "job": "tpu-open", "description": "test"},
                    "compute": {"card": "V5E1", "shape": "standard", "max_rate": 4.0, "cap": 5.0, "wall_s": 600, "cleanup_bound_s": 1200},
                    "inputs": {"root": ".", "files": ["job.py"]}, "job": {"run": ["python3 job.py"]}, "outputs": {"collect": []},
                }), encoding="utf-8")
                t_now = [1000.0]
                client = mock.MagicMock(spec=Colab)
                client.quarantine_dir = None
                client.log = None
                client.last_tpu_shim_used = True
                client.sessions.return_value = CliResult(0, pre_rows or "[colab] No active sessions found on server.\n", "")
                client.usage.return_value = CliResult(0, "Current balance: 100.00 compute units\nUsage rate: 0.00/hr\nActive assignments: 0\n", "")
                client.new_session.return_value = nres
                client.stop.return_value = CliResult(0, "[colab] Session not found.\n", "")
                logs: list[str] = []
                out_dir = root / "out"
                res = launch_window(
                    spec_p, out_dir, card="V5E1", cap=5.0, max_rate=4.0, wall_s=600, cleanup_bound_s=1200,
                    state_dir=root / "st", colab=client, clock=lambda t=t_now: t.__setitem__(0, t[0] + 30.0) or t[0],
                    sleep=lambda _: None, log=logs.append,
                )
                self.assertEqual(client.sessions.call_count, 1)  # pre-open pool check only; zero post-open orphan scan
                self.assertEqual([c.args[0] for c in client.stop.call_args_list], [res["session"]])
                self.assertEqual(res["status"], "open_failed")
                self.assertEqual(res["opened"], "unknown")
                self.assertEqual(res["outcome_bucket"], "failed-Google")
                self.assertGreater(res["spend_ccu"], 0.0)
                self.assertFalse(res["session_stopped_confirmed"])
                self.assertFalse(res["session_gone_confirmed"])
                self.assertIsNone(res["closed_at"])
                self.assertTrue((out_dir / "stop_pending.json").is_file())
                self.assertTrue((out_dir / "session_open.json").is_file())
                self.assertFalse((out_dir / "stop_confirmed.json").exists())
                self.assertEqual(status_window(out_dir)["state"], "stop_pending")
                self.assertTrue(any(
                    "colab sessions" in ln and "colab_runner stop --out-dir" in ln
                    and "delete stop_pending.json by hand only after checking" in ln for ln in logs
                ))
                ledger = json.loads((root / "st" / "study_ledger.json").read_text(encoding="utf-8"))
                self.assertEqual(ledger["studies"]["tpu-unk"]["windows"][0]["opened"], "unknown")

    def test_cap_or_wall_shortened_tpu_open_and_non_timeout_503_412_gpu504(self):
        # Cap/wall-shortened TPU open timeout still marks unknown + stop_pending + conservative spend
        res_wall, _, _, client_w, has_pend, has_conf = self._run_open_case(
            card="V5E1", wall_s=150, new_res=CliResult(124, "", "timeout after 90.0s"), new_advance=150.0,
        )
        self.assertEqual(res_wall["status"], "wall")
        self.assertEqual(res_wall["opened"], "unknown")
        self.assertGreater(res_wall["spend_ccu"], 0.0)
        self.assertFalse(res_wall["session_stopped_confirmed"])
        self.assertFalse(res_wall["session_gone_confirmed"])
        self.assertEqual([c.args[0] for c in client_w.stop.call_args_list], [res_wall["session"]])
        self.assertTrue(has_pend)
        self.assertFalse(has_conf)

        # GPU 503/504 and TPU 412 never mark opened and leave foreign [?] sessions untouched
        foreign = "[?] gpu-foreign | Hardware: L4 | Shape: Standard | Variant: GPU\n"
        for card, err_txt, expect_bucket in (
            ("L4", "503 Service Unavailable", "refused-capacity"),
            ("L4", "504 Gateway Timeout", "failed-Google"),
            ("V5E1", "412 Allocation refused", "refused-capacity"),
        ):
            res, _, _, client, pend, conf = self._run_open_case(
                card=card, pre_rows=foreign, after_sess=CliResult(1, "", "read failed"), new_res=CliResult(1, "", err_txt),
            )
            self.assertEqual(res["status"], "open_failed")
            self.assertIs(res["opened"], False)
            self.assertEqual(res["spend_ccu"], 0.0)
            self.assertEqual(res["outcome_bucket"], expect_bucket)
            self.assertTrue(res["session_stopped_confirmed"])
            self.assertFalse(res["session_gone_confirmed"])  # failed sessions() read never confirms gone
            self.assertEqual([c.args[0] for c in client.stop.call_args_list], [res["session"]])
            self.assertFalse(pend)
            self.assertTrue(conf)

    def test_tpu_interrupt_mid_open_records_unknown_and_books_conservatively(self):
        from colab_runner.colab_cli import Colab
        from colab_runner.launcher import launch_window

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            (root / "job.py").write_text("print('ok')\n", encoding="utf-8")
            spec_p = root / "spec.json"
            spec_p.write_text(json.dumps({
                "schema_version": 1,
                "project": {"repo": "o/r", "study": "tpu-int", "job": "tpu-open", "description": "test"},
                "compute": {"card": "V5E1", "shape": "standard", "max_rate": 4.0, "cap": 5.0, "wall_s": 600, "cleanup_bound_s": 1200},
                "inputs": {"root": ".", "files": ["job.py"]}, "job": {"run": ["python3 job.py"]}, "outputs": {"collect": []},
            }), encoding="utf-8")
            t_now = [1000.0]
            client = mock.MagicMock(spec=Colab)
            client.quarantine_dir = None
            client.log = None
            client.last_tpu_shim_used = True
            client.sessions.return_value = CliResult(0, "[colab] No active sessions found on server.\n", "")
            client.usage.return_value = CliResult(0, "Current balance: 100.00 compute units\nUsage rate: 0.00/hr\nActive assignments: 0\n", "")

            def fake_interrupt(session, *, card, shape=None, cli_flag="--gpu", timeout=180.0):
                t_now[0] += 45.0
                raise KeyboardInterrupt()

            client.new_session.side_effect = fake_interrupt
            client.stop.side_effect = RuntimeError("stop rpc boom")  # prove stop_pending is already on disk
            out_dir = root / "out"
            with self.assertRaises(KeyboardInterrupt):
                launch_window(
                    spec_p, out_dir, card="V5E1", cap=5.0, max_rate=4.0, wall_s=600, cleanup_bound_s=1200,
                    state_dir=root / "st", colab=client, clock=lambda: t_now.__setitem__(0, t_now[0] + 10.0) or t_now[0],
                    sleep=lambda _: None,
                )
            outcome = json.loads((out_dir / "outcome.json").read_text(encoding="utf-8"))
            self.assertEqual(outcome["status"], "interrupted")
            self.assertEqual(outcome["opened"], "unknown")
            self.assertGreater(outcome["spend_ccu"], 0.0)
            self.assertFalse(outcome["session_stopped_confirmed"])
            self.assertFalse(outcome["session_gone_confirmed"])
            pend = json.loads((out_dir / "stop_pending.json").read_text(encoding="utf-8"))
            self.assertEqual(pend["reason"], "tpu_open_timeout_unknown")
            self.assertFalse((out_dir / "stop_confirmed.json").exists())
            self.assertEqual([c.args[0] for c in client.stop.call_args_list], [outcome["session"]])

    def test_stop_command_verifies_pending_tpu_timeout_only_on_evidence(self):
        from colab_runner.__main__ import main

        with tempfile.TemporaryDirectory() as persist_tmp:
            res, out_dir, _, _, _, _ = self._run_open_case(
                card="V5E1", new_res=CliResult(1, "", "Read timed out"), root_dir=Path(persist_tmp),
            )
            self.assertEqual(res["opened"], "unknown")

            # Failed stop must merge into stop_pending.json and keep reason/card/shape intact for later retry
            fail_cli = mock.MagicMock()
            fail_cli.stop.return_value = CliResult(1, "", "transient stop error")
            out_f, err_f = io.StringIO(), io.StringIO()
            with mock.patch("colab_runner.__main__.cli_from_env", return_value=fail_cli), \
                    mock.patch("time.sleep", return_value=None), \
                    contextlib.redirect_stdout(out_f), contextlib.redirect_stderr(err_f):
                rc_f = main(["stop", "--out-dir", str(out_dir)])
            self.assertEqual(rc_f, 2)
            self.assertIn("confirmed=False", out_f.getvalue())
            self.assertFalse((out_dir / "stop_confirmed.json").exists())
            merged_pend = json.loads((out_dir / "stop_pending.json").read_text(encoding="utf-8"))
            self.assertEqual(merged_pend["reason"], "tpu_open_timeout_unknown")
            self.assertEqual(merged_pend["card"], "V5E1")
            self.assertEqual(merged_pend["shape"], "standard")
            self.assertGreaterEqual(merged_pend["attempts"], 1)

            two_tpu = (
                "[?] tpu-foreign-1 | Hardware: V5E1 | Shape: Standard | Variant: TPU\n"
                "[?] tpu-foreign-2 | Hardware: V5E1 | Shape: Standard | Variant: TPU\n"
            )
            for sess_val, expect_rc, expect_conf in (
                (RuntimeError("sessions crashed"), 2, False),
                (CliResult(1, "", "sessions failed"), 2, False),
                (CliResult(0, "[?] tpu-leak | Hardware: V5E1 | Shape: Standard | Variant: TPU\n", ""), 2, False),
                (CliResult(0, two_tpu, ""), 2, False),
                (CliResult(0, "[?] other-l4 | Hardware: L4 | Shape: Standard | Variant: GPU\n", ""), 0, True),
            ):
                mock_cli = mock.MagicMock()
                mock_cli.stop.return_value = CliResult(0, "[colab] Session not found.\n", "")
                mock_cli.usage.return_value = CliResult(0, "Current balance: 100.00 compute units\nUsage rate: 0.00/hr\nActive assignments: 0\n", "")
                if isinstance(sess_val, Exception):
                    mock_cli.sessions.side_effect = sess_val
                else:
                    mock_cli.sessions.return_value = sess_val
                out_s, err_s = io.StringIO(), io.StringIO()
                with mock.patch("colab_runner.__main__.cli_from_env", return_value=mock_cli), \
                        contextlib.redirect_stdout(out_s), contextlib.redirect_stderr(err_s):
                    rc = main(["stop", "--out-dir", str(out_dir)])
                self.assertEqual(rc, expect_rc)
                self.assertIn(f"confirmed={expect_conf}", out_s.getvalue())
                self.assertEqual([c.args[0] for c in mock_cli.stop.call_args_list], [res["session"]])
                self.assertEqual((out_dir / "stop_pending.json").is_file(), not expect_conf)
                self.assertEqual((out_dir / "stop_confirmed.json").is_file(), expect_conf)

            updated = json.loads((out_dir / "outcome.json").read_text(encoding="utf-8"))
            self.assertEqual(updated["opened"], "unknown")
            self.assertGreater(updated["spend_ccu"], 0.0)
            self.assertTrue(updated["session_stopped_confirmed"])
            self.assertTrue(updated["session_gone_confirmed"])

            # Fallback when session_open.json was removed leaving stop_pending.json only
            (out_dir / "stop_confirmed.json").unlink(missing_ok=True)
            (out_dir / "stop_pending.json").write_text(json.dumps({
                "session": updated["session"], "reason": "tpu_open_timeout_unknown", "card": "V5E1", "shape": "standard",
            }), encoding="utf-8")
            mock_cli2 = mock.MagicMock()
            mock_cli2.stop.return_value = CliResult(0, "[colab] Session not found.\n", "")
            mock_cli2.usage.return_value = CliResult(0, "Current balance: 100.00 compute units\nUsage rate: 0.00/hr\nActive assignments: 0\n", "")
            mock_cli2.sessions.return_value = CliResult(0, "[colab] No active sessions found on server.\n", "")
            out_s2 = io.StringIO()
            with mock.patch("colab_runner.__main__.cli_from_env", return_value=mock_cli2), \
                    contextlib.redirect_stdout(out_s2), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(["stop", "--out-dir", str(out_dir)]), 0)
            self.assertIn("confirmed=True", out_s2.getvalue())

    def test_queue_cleanup_keeps_tpu_unknown_unconfirmed_until_verified(self):
        from colab_runner.colab_cli import Colab
        from colab_runner.queue import run_queue

        for leak_present in (True, False):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / ".git").mkdir()
                (root / "job.py").write_text("print('ok')\n", encoding="utf-8")
                for jname in ("j1", "j2"):
                    (root / f"{jname}.json").write_text(json.dumps({
                        "schema_version": 1,
                        "project": {"repo": "o/r", "study": "q-tpu", "job": jname, "description": "test"},
                        "compute": {"card": "V5E1", "shape": "standard", "max_rate": 4.0, "cap": 5.0, "wall_s": 600, "cleanup_bound_s": 1200},
                        "inputs": {"root": ".", "files": ["job.py"]}, "job": {"run": ["python3 job.py"]}, "outputs": {"collect": []},
                    }), encoding="utf-8")
                q_path = root / "queue.toml"
                q_path.write_text(
                    'out_root = "qout"\nstate_dir = "qst"\nline = "tpu-q"\n'
                    '[[jobs]]\nid = "j1"\nspec = "j1.json"\npurpose = "p1"\n'
                    + ('[[jobs]]\nid = "j2"\nspec = "j2.json"\npurpose = "p2"\n' if leak_present else ""),
                    encoding="utf-8",
                )
                t_now = [1000.0]
                client = mock.MagicMock(spec=Colab)
                client.quarantine_dir = None
                client.log = None
                client.last_tpu_shim_used = True
                sess_replies = [
                    CliResult(0, "[colab] No active sessions found on server.\n", ""),
                    CliResult(0, "[?] tpu-leak | Hardware: V5E1 | Shape: Standard | Variant: TPU\n" if leak_present else "[colab] No active sessions found on server.\n", ""),
                ]
                client.sessions.side_effect = lambda timeout=30.0, s=sess_replies: s.pop(0) if s else CliResult(0, "[colab] No active sessions found on server.\n", "")
                client.usage.return_value = CliResult(0, "Current balance: 100.00 compute units\nUsage rate: 0.00/hr\nActive assignments: 0\n", "")
                client.new_session.return_value = CliResult(1, "", "504 Gateway Timeout")
                client.stop.return_value = CliResult(0, "[colab] Session not found.\n", "")
                qres = run_queue(q_path, colab=client, clock=lambda t=t_now: t.__setitem__(0, t[0] + 30.0) or t[0], sleep=lambda _: None)
                j1_dir = Path(qres["jobs"][0]["out_dir"])
                out1 = json.loads((j1_dir / "outcome.json").read_text(encoding="utf-8"))
                self.assertEqual(out1["opened"], "unknown")
                self.assertGreater(qres["jobs"][0]["spend_ccu"], 0.0)
                self.assertEqual([c.args[0] for c in client.stop.call_args_list], [out1["session"], out1["session"]])
                if leak_present:
                    self.assertEqual(qres["halted_reason"], "STOP_NOT_CONFIRMED on j1")
                    self.assertEqual(qres["jobs"][1]["state"], "queued")
                    self.assertFalse(qres["jobs"][0]["session_stopped_confirmed"])
                    self.assertFalse(out1["session_stopped_confirmed"])
                    self.assertTrue((j1_dir / "stop_pending.json").is_file())
                    self.assertTrue((j1_dir / "session_open.json").is_file())
                    self.assertFalse((j1_dir / "stop_confirmed.json").exists())
                else:
                    self.assertIsNone(qres["halted_reason"])
                    self.assertTrue(qres["jobs"][0]["session_stopped_confirmed"])
                    self.assertTrue(out1["session_stopped_confirmed"])
                    self.assertFalse((j1_dir / "stop_pending.json").exists())
                    self.assertTrue((j1_dir / "stop_confirmed.json").is_file())


if __name__ == "__main__":
    unittest.main()
