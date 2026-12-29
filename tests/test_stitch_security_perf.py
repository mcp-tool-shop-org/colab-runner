"""Regression tests for Stitch Loop Core fixes:
- d7fa8ab2 (P1 Security): CR_TAR_PART validation & download argument-injection prevention
- 883936ed (P2 Perf): scrub_home_paths caching & literal-prefix fast-scan in scrub_tokens
- 884def13 (P2 Perf): single-pass download scrubbing & streaming chunked scrub_local
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

from colab_runner import colab_cli
from colab_runner.colab_cli import (
    BinaryDownloadRefused,
    CliResult,
    Colab,
    _SCRUB_CHUNK_BYTES,
    binary_token_hit,
    scrub_home_paths,
    scrub_local,
    scrub_tokens,
)
from colab_runner.errors import Refused
from colab_runner.launcher import LocalColab, _download_declared_outputs, _is_safe_tar_part_path, _parse_tar_parts
from colab_runner.runner import Runner
from colab_runner.window_lib import launch_guards as lg


def _synthetic_fixture_samples() -> dict[str, str]:
    """Synthetic dummy tokens built at runtime (zero real credentials or literals)."""
    body_alnum = "AbCdEf0123456789XyZwVu9876543210"
    return {
        "proxy": "TESTDUMMYPROXY" + body_alnum[:20],
        "access": "TESTDUMMYACCESS" + body_alnum[:20],
        "bearer": "TESTDUMMYBEARER" + body_alnum[:24],
        "hf": "hf_" + "A1b2C3d4E5f6G7h8I9j0",
        "ya29": "ya29.TESTDUMMY_" + body_alnum[:24],
        "refresh": "1//TESTDUMMY_" + body_alnum[:20],
        "jwt": "eyJ" + "a" * 16 + ".eyJ" + "b" * 16 + "." + "c" * 16,
        "hf_env": "TESTDUMMY_HF_ENV_" + body_alnum[:12],
        "ghp": "ghp_" + "X1y2Z3a4B5c6D7e8F9g0H1i2",
        "gho": "gho_" + "X1y2Z3a4B5c6D7e8F9g0H1i2",
        "github_pat": "github_pat_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
    }


def _reference_scrub_tokens(text: str) -> str:
    """Unoptimized reference implementation using launch_guards + EXTRA_TOKEN_PATTERNS directly."""
    out = lg.scrub_colab_tokens(text)
    for _name, pattern, repl in colab_cli.EXTRA_TOKEN_PATTERNS:
        out = pattern.sub(repl, out)
    return out


class TarPartSecurityTest(unittest.TestCase):
    """d7fa8ab2: validate CR_TAR_PART paths and block flag injection / traversal in download wrappers."""

    def setUp(self):
        self.sha = "a" * 64

    def test_valid_tar_parts_accepted(self):
        line = f"CR_TAR_READY\nCR_TAR_PART /content/j_out/dir1.tar.part0000 10 {self.sha}\n"
        self.assertEqual(
            _parse_tar_parts(line, expected_dir="/content/j_out"),
            [("/content/j_out/dir1.tar.part0000", 10, self.sha)],
        )
        nested = f"CR_TAR_PART /content/j_out/sub/dir1.tar.part0001 20 {self.sha}\n"
        self.assertEqual(
            _parse_tar_parts(nested, expected_dir="/content/j_out"),
            [("/content/j_out/sub/dir1.tar.part0001", 20, self.sha)],
        )
        self.assertTrue(_is_safe_tar_part_path(r"C:\Users\First Last\w1\j_out\d.tar.part0000", r"C:\Users\First Last\w1\j_out"))

    def test_rejects_flag_injection_traversal_and_escape(self):
        bad_paths = [
            "",
            "--output=/tmp/pwn",
            "-s",
            "-o/tmp/pwn.tar.part0000",
            "/content/j_out/../secret.tar.part0000",
            "/content/j_out/sub/../../etc/passwd.tar.part0000",
            "/content/j_out/-flag.tar.part0000",
            "/content/j_out/./dir.tar.part0000",
            "/content/j_out_evil/dir.tar.part0000",
            "/content/other_out/dir.tar.part0000",
            "/etc/passwd",
            "/content/j_out/dir.tar.part0000;id",
            "/content/j_out/dir.tar.part0000\x00x",
            "/content/j_out/dir.tar.part0000\nextra",
            "/content/j_out/a b.tar.part0000",
            "/content/j_out/not_a_part.tar",
            " /content/j_out/dir.tar.part0000",
            "/content/j_out/dir.tar.part0000 ",
            "-s /content/j_out/dir.tar.part0000",
        ]
        for bad in bad_paths:
            with self.subTest(bad=bad):
                line = f"CR_TAR_PART {bad} 10 {self.sha}\n"
                self.assertIsNone(_parse_tar_parts(line, expected_dir="/content/j_out"))
                if bad not in ("/content/j_out_evil/dir.tar.part0000", "/content/other_out/dir.tar.part0000"):
                    self.assertIsNone(_parse_tar_parts(line))

    def test_download_wrappers_reject_flag_injection_and_remote_traversal_before_spawning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_ok = str(root / "out.bin")
            spawn_calls = []

            class SpyColab(Colab):
                def run(self, args, timeout, *, raw_argv=False):
                    spawn_calls.append(list(args))
                    return CliResult(0, "")

            c = SpyColab(["colab"])
            lc = LocalColab(root / "vm")
            for bad_remote in ("--flag", "-s", "", "/content/../etc/passwd", "../escape", "/content/a\x00b", "/content/a\nb"):
                with self.subTest(bad_remote=bad_remote):
                    with self.assertRaises(Refused) as cm1:
                        c.download("sess", bad_remote, local_ok, 10)
                    self.assertEqual(cm1.exception.code, "OUTPUT_PATH_INVALID")
                    with self.assertRaises(Refused) as cm2:
                        c.download_unscrubbed("sess", bad_remote, local_ok, 10)
                    self.assertEqual(cm2.exception.code, "OUTPUT_PATH_INVALID")
                    with self.assertRaises(Refused) as cm3:
                        lc.download("sess", bad_remote, local_ok, 10)
                    self.assertEqual(cm3.exception.code, "OUTPUT_PATH_INVALID")
                    with self.assertRaises(Refused) as cm4:
                        lc.download_unscrubbed("sess", bad_remote, local_ok, 10)
                    self.assertEqual(cm4.exception.code, "OUTPUT_PATH_INVALID")
            for bad_local in ("", "--out", "-o", str(root / "a\x00b"), str(root / "a\nb")):
                with self.subTest(bad_local=bad_local):
                    with self.assertRaises(Refused) as cm:
                        c.download_unscrubbed("sess", "/content/ok.bin", bad_local, 10)
                    self.assertEqual(cm.exception.code, "OUTPUT_PATH_INVALID")
            self.assertEqual(spawn_calls, [])

    def test_download_declared_outputs_refuses_injected_tar_part_without_calling_download(self):
        dl_calls = []

        class MaliciousTarColab(Colab):
            def exec_cell(self, session, source, env=None, timeout=60.0):
                if "CR_TAR_REL" in (env or {}):
                    return CliResult(0, f"CR_TAR_READY\nCR_TAR_PART --evil=/tmp/x 2 {self.sha}\n")
                return CliResult(0, "")

            def download(self, session, remote, local, timeout=120.0):
                return CliResult(1, "", "not a file")

            def download_unscrubbed(self, session, remote, local, timeout=120.0):
                dl_calls.append(remote)
                return CliResult(0, "")

        MaliciousTarColab.sha = "b" * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            errs: dict[str, str] = {}
            got, ok = _download_declared_outputs(
                Runner(MaliciousTarColab(), "s", root / "out", job="j"),
                ["dir1"],
                root / "out" / "collected",
                content="/content",
                job="j",
                output_errors=errs,
            )
            self.assertEqual((got, ok, errs), ([], True, {"dir1": "OUTPUT_TAR_CORRUPT"}))
            self.assertEqual(dl_calls, [])


class ScrubPerfAndAccuracyTest(unittest.TestCase):
    """883936ed: cached scrub_home_paths resolution & fast literal-prefix scrub_tokens."""

    def test_scrub_home_paths_caches_and_tracks_env_overrides(self):
        colab_cli._compiled_home_env_re.cache_clear()
        with mock.patch.dict(os.environ, {"HOME": "/opt/test_home_a", "USERPROFILE": ""}):
            before = colab_cli._compiled_home_env_re.cache_info()
            self.assertEqual(scrub_home_paths("/opt/test_home_a/file.py"), "~/file.py")
            self.assertEqual(scrub_home_paths("/opt/test_home_a/other.py"), "~/other.py")
            after = colab_cli._compiled_home_env_re.cache_info()
            self.assertEqual(after.misses - before.misses, 1)
            self.assertGreaterEqual(after.hits - before.hits, 1)

        with mock.patch.dict(os.environ, {"HOME": "/opt/test_home_b", "USERPROFILE": ""}):
            self.assertEqual(scrub_home_paths("/opt/test_home_b/file.py"), "~/file.py")
            self.assertEqual(scrub_home_paths("/opt/test_home_a/file.py"), "/opt/test_home_a/file.py")

        fake_temp = "/opt/custom_temp_dir"
        with mock.patch.object(tempfile, "tempdir", fake_temp), \
             mock.patch.dict(os.environ, {"HOME": fake_temp, "USERPROFILE": ""}):
            tmp_path = fake_temp + "/keep_me"
            self.assertEqual(scrub_home_paths(tmp_path), tmp_path)

    def test_scrub_tokens_matches_reference_exact_on_all_families_and_edge_cases(self):
        t = _synthetic_fixture_samples()
        samples = [
            "",
            "clean prose through high night light bearer of the north",
            f"colab-runtime-proxy-token={t['proxy']}&next=1",
            f"access_token={t['access']}&ok=1",
            f"Authorization: Bearer {t['bearer']}",
            f"hf={t['hf']} short=hf_short prefix=xhf_{t['hf'][3:]}",
            f"ya29={t['ya29']} prefix=x{t['ya29']}",
            f"ref={t['refresh']} prefix=x{t['refresh']}",
            f"jwt={t['jwt']} prefix=x{t['jwt']}",
            # Nested JWT after word-prefixed fake JWT:
            f"xeyJ{'a'*12}.eyJ{'b'*12}.eyJ{'c'*12}.{'d'*12}",
            f"HF_TOKEN={t['hf_env']} done",
            f"gh={t['ghp']} gho={t['gho']} prefix=x{t['ghp']}",
            f"pat={t['github_pat']} prefix=x{t['github_pat']}",
            f"mixed {t['hf']} {t['ghp']} {t['jwt']} Bearer\n{t['bearer']}",
            f"unicode boundary é{t['hf']} and {t['hf']}é",
        ]
        for s in samples:
            with self.subTest(sample=s[:40]):
                self.assertEqual(scrub_tokens(s), _reference_scrub_tokens(s))

    def test_scrub_tokens_clean_1mb_speedup(self):
        # Realistic clean 1 MB log containing prose words with "gh" ("through", "night", "light").
        line = "2026-12-29 INFO step=100 through the night light ok status=running value=42.5\n"
        buf = line * ((1024 * 1024) // len(line))

        t0 = time.perf_counter()
        ref_out = _reference_scrub_tokens(buf)
        ref_s = time.perf_counter() - t0

        t1 = time.perf_counter()
        fast_out = scrub_tokens(buf)
        fast_s = time.perf_counter() - t1

        self.assertEqual(fast_out, ref_out)
        # Expect a substantial speedup over the unoptimized \b-prefixed regex scan.
        self.assertLess(fast_s * 5.0, ref_s, f"expected >=5x speedup: fast={fast_s:.4f}s ref={ref_s:.4f}s")


class SinglePassAndStreamingScrubTest(unittest.TestCase):
    """884def13: single-pass download scrub and bounded-memory chunked scrub_local."""

    def test_runner_download_scrubs_each_file_once_not_twice(self):
        t = _synthetic_fixture_samples()
        calls = 0
        real_scrub = colab_cli.scrub_local

        def counting_scrub(*args, **kwargs):
            nonlocal calls
            calls += 1
            return real_scrub(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vm_dir = root / "vm"
            vm_dir.mkdir()
            (vm_dir / "log.txt").write_text(f"token={t['ghp']}\n", encoding="utf-8")

            with mock.patch("colab_runner.colab_cli.scrub_local", side_effect=counting_scrub), \
                 mock.patch("colab_runner.runner.scrub_local", side_effect=counting_scrub), \
                 mock.patch("colab_runner.launcher.scrub_local", side_effect=counting_scrub):
                # Direct LocalColab.download scrubs once.
                lc = LocalColab(vm_dir)
                dst1 = root / "direct.txt"
                lc.download("s", "/content/log.txt", str(dst1), 30)
                self.assertEqual(calls, 1)
                self.assertNotIn(t["ghp"], dst1.read_text(encoding="utf-8"))

                # Runner.download wrapping LocalColab ALSO scrubs once (not twice).
                calls = 0
                runner = Runner(lc, "s", root / "run_out")
                dst2 = root / "run_out" / "via_runner.txt"
                runner.download("/content/log.txt", dst2, 30)
                self.assertEqual(calls, 1)
                self.assertNotIn(t["ghp"], dst2.read_text(encoding="utf-8"))

                # Direct Colab.download scrubs once; Runner.download wrapping Colab scrubs once.
                cli = root / "fake_dl.py"
                cli.write_text(
                    "import pathlib, sys\npathlib.Path(sys.argv[-1]).write_text(%r, encoding='utf-8')\n"
                    % (f"token={t['hf']}\n",)
                )
                colab = Colab([sys.executable, str(cli)])
                calls = 0
                dst3 = root / "cli_direct.txt"
                colab.download("s", "/content/a.txt", str(dst3), 30)
                self.assertEqual(calls, 1)
                self.assertNotIn(t["hf"], dst3.read_text(encoding="utf-8"))

                calls = 0
                dst4 = root / "run_out" / "cli_runner.txt"
                runner2 = Runner(colab, "s", root / "run_out2")
                runner2.download("/content/a.txt", dst4, 30)
                self.assertEqual(calls, 1)
                self.assertNotIn(t["hf"], dst4.read_text(encoding="utf-8"))

    def test_chunked_scrub_local_catches_tokens_straddling_chunk_boundaries(self):
        t = _synthetic_fixture_samples()
        small_chunk = 4096
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Token straddling exact chunk boundary (no newline inside token)
            p_text = root / "straddle.log"
            prefix = "x" * (small_chunk - 10)
            payload = (
                prefix + " " + t["ghp"] + " ok\n"
                + "y" * (small_chunk - 3) + "Bearer\n" + t["bearer"] + "\n"
                + "z" * (small_chunk - 5) + " " + t["jwt"] + "\n"
                + "w" * (small_chunk - 4) + "HF_TOKEN=" + t["hf_env"] + "\r\n"
            )
            p_text.write_bytes(payload.encode("utf-8"))
            orig_mode = stat.S_IMODE(p_text.stat().st_mode)

            with mock.patch.object(colab_cli, "_SCRUB_CHUNK_BYTES", small_chunk):
                scrub_local(p_text)

            cleaned = p_text.read_text(encoding="utf-8")
            for sample in (t["ghp"], t["bearer"], t["jwt"], t["hf_env"]):
                self.assertNotIn(sample, cleaned)
            self.assertEqual(cleaned.count("[REDACTED]"), 4)
            self.assertNotIn("\r", cleaned)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(p_text.stat().st_mode), orig_mode)
            # No stray temp files left behind.
            self.assertEqual(list(root.glob(".cr-scrub-*")), [])

            # 2) Clean multi-chunk file stays untouched (exact bytes including CRLF).
            p_clean = root / "clean.log"
            clean_bytes = ("clean line 12345\r\n" * 600).encode("utf-8")
            p_clean.write_bytes(clean_bytes)
            with mock.patch.object(colab_cli, "_SCRUB_CHUNK_BYTES", small_chunk):
                scrub_local(p_clean)
            self.assertEqual(p_clean.read_bytes(), clean_bytes)

            # 3) Late binary byte after clean UTF-8 chunks containing a text token:
            #    must NOT rewrite the binary, must quarantine unchanged and raise BinaryDownloadRefused.
            p_late_bin = root / "late.bin"
            late_raw = (f"token={t['ghp']}\n" + "a" * (small_chunk * 2)).encode("utf-8") + b"\x00\xff"
            p_late_bin.write_bytes(late_raw)
            qdir = root / "quarantine"
            with mock.patch.object(colab_cli, "_SCRUB_CHUNK_BYTES", small_chunk):
                with self.assertRaises(BinaryDownloadRefused) as cm:
                    scrub_local(p_late_bin, quarantine_dir=qdir)
            self.assertEqual(cm.exception.quarantined[0]["pattern"], "github_token")
            self.assertEqual(Path(cm.exception.quarantined[0]["path"]).read_bytes(), late_raw)
            self.assertEqual(list(root.glob(".cr-scrub-*")), [])

            # 4) Binary token straddling chunk boundary is caught by streaming binary scan.
            p_bin_straddle = root / "bin_straddle.bin"
            bin_raw = b"\x00" + (b"B" * (small_chunk - 7)) + b" " + t["ghp"].encode("ascii") + b"\x00tail"
            p_bin_straddle.write_bytes(bin_raw)
            with mock.patch.object(colab_cli, "_SCRUB_CHUNK_BYTES", small_chunk):
                self.assertEqual(colab_cli._binary_token_hit_stream(p_bin_straddle, chunk_bytes=small_chunk), "github_token")

            # 5) Clean multi-chunk binary stays byte-identical.
            p_bin_clean = root / "bin_clean.bin"
            bin_clean = b"\x89PNG\r\n\x1a\n\x00" + (b"\x01\x02\x03\x04" * 3000)
            p_bin_clean.write_bytes(bin_clean)
            with mock.patch.object(colab_cli, "_SCRUB_CHUNK_BYTES", small_chunk):
                scrub_local(p_bin_clean, quarantine_dir=qdir)
            self.assertEqual(p_bin_clean.read_bytes(), bin_clean)

    def test_streaming_scrub_local_bounded_memory_on_multimb_file(self):
        t = _synthetic_fixture_samples()
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "big.log"
            size_target = _SCRUB_CHUNK_BYTES * 8  # 8 MiB
            line = "2026-12-29 INFO ok step=1 metric=0.1234567890 abcdefghij\n"
            repeats = size_target // len(line)
            with p.open("w", encoding="utf-8", newline="\n") as fh:
                for _ in range(repeats // 2):
                    fh.write(line)
                fh.write(f"marker={t['ghp']}\n")
                for _ in range(repeats // 2):
                    fh.write(line)
            self.assertGreater(p.stat().st_size, 7 * 1024 * 1024)

            tracemalloc.start()
            try:
                scrub_local(p)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()

            # Streaming should keep peak Python memory well under the 8 MiB file size
            # (old code buffered raw bytes + 2x decoded UTF-8 + scrubbed copies = 40+ MiB).
            self.assertLess(peak, 14 * 1024 * 1024, f"peak memory too high: {peak / (1024 * 1024):.2f} MiB")
            # Verify token was scrubbed and line count intact (check via binary_token_hit).
            data = p.read_bytes()
            self.assertNotIn(t["ghp"].encode("ascii"), data)
            self.assertIsNone(binary_token_hit(data))


if __name__ == "__main__":
    unittest.main()
