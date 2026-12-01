"""Two-stage open-weight bug-reproducer audit worker with hard sandbox verification.

Only candidate tests that:
  1. reference at least one real symbol from the target slice,
  2. do NOT monkeypatch/mock the target module,
  3. compile and import cleanly in an isolated scratch copy with stripped env, and
  4. fail on a genuine assertion or target-code exception (not a harness signature error)
survive into `verified_repros.json` and `repros/`. Everything else is discarded
automatically on the VM so zero false-positive noise returns home.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

from slice_repo import slice_repository

DEFAULT_MODEL_L4 = "Qwen/Qwen2.5-Coder-14B-Instruct"  # Apache-2.0, ungated; NF4 4-bit on L4 24 GiB, bf16 on A100 40 GiB
FALLBACK_MODEL_7B = "Qwen/Qwen2.5-Coder-7B-Instruct"  # bf16 fallback when 4-bit bitsandbytes is absent on <34 GiB VRAM

SENSITIVE_ENV_TOKENS = (
    "TOKEN",
    "SECRET",
    "KEY",
    "PASSWORD",
    "CREDENTIAL",
    "AUTH",
    "COLAB",
    "GOOGLE",
    "HF_",
    "HUGGING",
    "GITHUB",
    "NPM_",
    "OPENAI",
    "ANTHROPIC",
    "AWS_",
)

MOCK_PATTERNS = (
    re.compile(r"\bunittest\.mock\b"),
    re.compile(r"\bmock\.patch\b"),
    re.compile(r"\bmonkeypatch\.setattr\b"),
    re.compile(r"\bvi\.spyOn\b"),
    re.compile(r"\bjest\.mock\b"),
)

HARNESS_ERROR_PATTERNS = (
    re.compile(r"\bSyntaxError:"),
    re.compile(r"\bIndentationError:"),
    re.compile(r"\bModuleNotFoundError:"),
    re.compile(r"\bImportError:"),
    re.compile(r"\bNameError:"),
    re.compile(r"\bAttributeError: module "),
    re.compile(r"\bAttributeError: '(?:dict|list|tuple|str|int|float|bool|set)' object has no attribute "),
    re.compile(r"takes \d+ positional arguments? but \d+"),
    re.compile(r"missing \d+ required positional argument"),
    re.compile(r"got an unexpected keyword argument"),
    re.compile(r"\bReferenceError:"),
    re.compile(r"\bERR_MODULE_NOT_FOUND\b"),
    re.compile(r"error\[E\d+\]:"),
)

_PY_TRACE_FRAME_RE = re.compile(r'^\s*File "([^"]+)", line \d+, in ', re.MULTILINE)
_HARNESS_LOCAL_EXC_RE = re.compile(r"\b(?:AttributeError|TypeError):")

CODE_FENCE_RE = re.compile(r"```(?:python|py|javascript|js|mjs|ts|typescript|rust|rs)?\s*\n(.*?)```", re.DOTALL)


def scrubbed_subprocess_env() -> dict[str, str]:
    """Strip credentials and host tokens before running model-generated test code."""
    clean: dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if any(tok in ku for tok in SENSITIVE_ENV_TOKENS):
            continue
        clean[k] = v
    clean["PYTHONDONTWRITEBYTECODE"] = "1"
    clean["PYTHONNOUSERSITE"] = "1"
    return clean


def extract_code_block(raw_text: str) -> str:
    m = CODE_FENCE_RE.search(raw_text or "")
    return (m.group(1) if m else (raw_text or "")).strip()


def anti_cheese_check(code: str, slice_row: dict[str, Any]) -> str | None:
    """Return a discard reason if the candidate test is hollow or mocks the target."""
    if not code or len(code) < 20:
        return "discard_empty_candidate"
    for pat in MOCK_PATTERNS:
        if pat.search(code):
            return "discard_mocked_target"
    symbols = [s for s in (slice_row.get("symbols") or []) if isinstance(s, str) and len(s) >= 2]
    stem = Path(str(slice_row.get("path") or "")).stem
    if symbols:
        if not any(re.search(rf"\b{re.escape(sym)}\b", code) for sym in symbols):
            return "discard_unused_target"
    elif stem and not re.search(rf"\b{re.escape(stem)}\b", code):
        return "discard_unused_target"
    return None


def classify_failure(rc: int, combined_output: str, timed_out: bool) -> str:
    """Classify subprocess test execution into verified_repro or a specific discard bucket."""
    if timed_out:
        return "discard_timeout"
    if rc == 0:
        return "discard_passed_on_main"
    for pat in HARNESS_ERROR_PATTERNS:
        if pat.search(combined_output):
            return "discard_bad_harness"
    # If the final Python traceback frame is inside the candidate test itself and raised
    # AttributeError or TypeError (e.g. calling a hallucinated method like Adapter.normalize()),
    # discard it as a bad harness while preserving genuine AttributeError/TypeError inside target code.
    frames = _PY_TRACE_FRAME_RE.findall(combined_output)
    if frames and Path(frames[-1]).name == "test_repro_candidate.py" and _HARNESS_LOCAL_EXC_RE.search(combined_output):
        return "discard_bad_harness"
    return "verified_repro"


def _prepare_target_tree(target_src: Path, dest: Path) -> Path:
    if target_src.is_dir():
        shutil.copytree(target_src, dest, symlinks=False, ignore=shutil.ignore_patterns(".git", "__pycache__", "node_modules", "target"))
        return dest
    if target_src.is_file() and (target_src.name.endswith(".tar.gz") or target_src.name.endswith(".tgz") or target_src.name.endswith(".tar")):
        dest.mkdir(parents=True, exist_ok=True)
        with tarfile.open(target_src, "r:*") as tf:
            tf.extractall(dest, filter="data")
        return dest
    raise FileNotFoundError(f"Unsupported target source: {target_src}")


def run_baseline_check(target_dir: Path, language: str, baseline_cmd: str | None, timeout_s: int = 60) -> tuple[bool, str]:
    """Run a quick baseline verification so broken environments fail fast before GPU inference."""
    env = scrubbed_subprocess_env()
    if baseline_cmd:
        cmd = ["bash", "-lc", baseline_cmd] if os.name == "posix" else ["cmd", "/c", baseline_cmd]
    elif language == "python":
        env["PYTHONPATH"] = str(target_dir) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        cmd = [sys.executable, "-m", "unittest", "discover", "-s", str(target_dir), "-p", "test_*.py"]
    elif language in ("javascript", "typescript"):
        cmd = ["node", "--version"]
    elif language == "rust":
        cmd = ["cargo", "--version"]
    else:
        return False, f"unsupported language: {language}"
    try:
        res = subprocess.run(cmd, cwd=target_dir, env=env, capture_output=True, text=True, timeout=timeout_s, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"baseline failed: {exc}"
    out = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
    return res.returncode == 0, out[-1200:]


def verify_candidate(
    target_src: Path,
    slice_row: dict[str, Any],
    candidate_code: str,
    *,
    timeout_s: int = 20,
    test_runner_cmd: str | None = None,
) -> dict[str, Any]:
    """Execute one candidate repro test in an isolated scratch tree and classify the outcome."""
    cheese = anti_cheese_check(candidate_code, slice_row)
    if cheese is not None:
        return {"verdict": cheese, "returncode": None, "output": ""}

    lang = str(slice_row.get("language") or "python")
    with tempfile.TemporaryDirectory(prefix="repro_verify_") as tmp:
        scratch = Path(tmp) / "repo"
        _prepare_target_tree(target_src, scratch)
        env = scrubbed_subprocess_env()
        timed_out = False

        if lang == "python":
            test_file = scratch / "test_repro_candidate.py"
            test_file.write_text(candidate_code + "\n", encoding="utf-8")
            py_roots = [str(scratch)]
            if (scratch / "src").is_dir():
                py_roots.insert(0, str(scratch / "src"))
            env["PYTHONPATH"] = os.pathsep.join(py_roots)
            if test_runner_cmd:
                cmd = ["bash", "-lc", test_runner_cmd.replace("{test_file}", str(test_file))]
            else:
                cmd = [sys.executable, "-m", "unittest", "-v", str(test_file)]
        elif lang in ("javascript", "typescript"):
            ext = ".mjs" if lang == "javascript" else ".test.ts"
            test_file = scratch / f"repro_candidate{ext}"
            test_file.write_text(candidate_code + "\n", encoding="utf-8")
            if test_runner_cmd:
                cmd = ["bash", "-lc", test_runner_cmd.replace("{test_file}", str(test_file))]
            else:
                cmd = ["node", "--test", str(test_file)]
        else:
            return {"verdict": "discard_unsupported_lang", "returncode": None, "output": f"unsupported: {lang}"}

        try:
            res = subprocess.run(cmd, cwd=scratch, env=env, capture_output=True, text=True, timeout=timeout_s, check=False)
            rc = res.returncode
            combined = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            rc = -1
            combined = f"TIMEOUT after {timeout_s}s: {exc}"
        except OSError as exc:
            rc = -1
            combined = f"OS_ERROR: {exc}"

    verdict = classify_failure(rc, combined, timed_out)
    return {
        "verdict": verdict,
        "returncode": rc,
        "output": combined[-2000:],
    }


def build_prompt(slice_row: dict[str, Any]) -> list[dict[str, str]]:
    lang = slice_row["language"]
    if lang == "python":
        framework = "Python stdlib `unittest.TestCase` (import the real module directly; end with `if __name__ == '__main__': unittest.main()`)"
    else:
        framework = "Node.js built-in `node:test` + `node:assert/strict`"
    sys_msg = (
        "You are a precision bug-reproducer engineer. Inspect the source slice and look for ONE concrete, "
        "high-impact bug (off-by-one, conservation/math error, crash on valid boundary input, silent data loss, "
        "path traversal, or logic inversion). Rules:\n"
        "1. ONLY call functions, classes, methods, and parameter types that appear in the provided API signatures or code — never invent methods.\n"
        "2. Do NOT mock/monkeypatch the target module and do NOT write tests that probe live hardware/GPU/OS/network state (e.g. live nvidia-smi readings or wall clocks) against hardcoded expected numbers.\n"
        "3. Match the module's documented input format and types.\n"
        f"Return ONLY a single fenced code block containing a self-contained {framework} test that FAILS against "
        "the buggy implementation and would PASS once fixed. If you see no concrete bug, return an empty block."
    )
    sigs = slice_row.get("signatures") or []
    sig_block = "\n".join(sigs) if sigs else "(none)"
    sibling = (slice_row.get("sibling_test_excerpt") or "").strip()
    sibling_block = f"\n\nExisting test usage excerpt:\n```{lang}\n{sibling}\n```" if sibling else ""
    user_msg = (
        f"File: {slice_row['path']} (lines {slice_row['start_line']}-{slice_row['end_line']})\n"
        f"Public symbols: {', '.join(slice_row.get('symbols') or [])}\n"
        f"Exact API signatures:\n```{lang}\n{sig_block}\n```\n"
        f"Header imports:\n{slice_row.get('header') or '(none)'}"
        f"{sibling_block}\n\n"
        f"Code:\n```{lang}\n{slice_row['code']}\n```"
    )
    return [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}]


def _is_14b_or_larger(model_id: str) -> bool:
    m = re.search(r"(\d+(?:\.\d+)?)\s*[bB]\b", model_id)
    return bool(m and float(m.group(1)) >= 12.0)


def load_gpu_model(model_id: str, *, load_in_4bit: str = "auto") -> tuple[Any, Any, str]:
    """Load an Apache-2.0 open-weight coder model on GPU (bf16 on >=34 GiB, NF4 4-bit on L4 24 GiB)."""
    import torch  # type: ignore[import-not-found]
    from transformers import AutoModelForCausalLM, AutoTokenizer  # type: ignore[import-not-found]

    vram_gib = torch.cuda.get_device_properties(0).total_memory / (1024 ** 3) if torch.cuda.is_available() else 0.0
    mode = (load_in_4bit or "auto").strip().lower()
    want_4bit = mode in ("1", "true", "yes") or (mode == "auto" and vram_gib < 34.0 and _is_14b_or_larger(model_id))

    eff_model_id = model_id
    if want_4bit:
        try:
            import bitsandbytes  # noqa: F401  # type: ignore[import-not-found]
            from transformers import BitsAndBytesConfig  # type: ignore[import-not-found]

            qcfg = BitsAndBytesConfig(
                load_in_4bit=True,
                bnb_4bit_quant_type="nf4",
                bnb_4bit_use_double_quant=True,
                bnb_4bit_compute_dtype=torch.bfloat16,
            )
            tok = AutoTokenizer.from_pretrained(eff_model_id, trust_remote_code=False)
            model = AutoModelForCausalLM.from_pretrained(
                eff_model_id,
                quantization_config=qcfg,
                device_map={"": 0},
                trust_remote_code=False,
            )
            model.eval()
            return tok, model, f"{eff_model_id} (nf4-4bit)"
        except ImportError:
            if mode in ("1", "true", "yes"):
                raise
            print(
                f"[repro] bitsandbytes unavailable on {vram_gib:.1f} GiB VRAM; falling back to {FALLBACK_MODEL_7B} (bf16)",
                file=sys.stderr,
                flush=True,
            )
            eff_model_id = FALLBACK_MODEL_7B

    tok = AutoTokenizer.from_pretrained(eff_model_id, trust_remote_code=False)
    model = AutoModelForCausalLM.from_pretrained(
        eff_model_id,
        torch_dtype=torch.bfloat16,
        trust_remote_code=False,
    ).to("cuda")
    model.eval()
    return tok, model, f"{eff_model_id} (bf16)"


def generate_slice_candidates_gpu(
    row: dict[str, Any],
    tok: Any,
    model: Any,
    candidates_per_slice: int,
    max_new_tokens: int,
) -> list[str]:
    """Generate candidate failing repro tests for one slice on GPU (`L4` / `A100`)."""
    import torch  # type: ignore[import-not-found]

    messages = build_prompt(row)
    prompt = tok.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    enc = tok(prompt, return_tensors="pt").to(model.device)
    cands: list[str] = []
    for idx in range(candidates_per_slice):
        do_sample = idx > 0
        gen_kwargs: dict[str, Any] = {
            "max_new_tokens": max_new_tokens,
            "do_sample": do_sample,
            "pad_token_id": tok.eos_token_id,
        }
        if do_sample:
            gen_kwargs["temperature"] = 0.4
            gen_kwargs["top_p"] = 0.9
        with torch.no_grad():
            out = model.generate(**enc, **gen_kwargs)
        new_tokens = out[0][enc["input_ids"].shape[1]:]
        text = tok.decode(new_tokens, skip_special_tokens=True)
        cands.append(extract_code_block(text))
    return cands


def deterministic_local_cpu_candidates(slices: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Deterministic candidates for `--local-cpu` rehearsal (no GPU needed).

    Against the bundled `sample_target/ledger.py`, runs five realistic candidates
    proving the sandbox verifier discards 4/5 noise/cheese cases and keeps the
    single genuine bug repro. Against any other enqueued repo, runs one benign
    smoke candidate to exercise the full archive -> sandbox -> collect contract.
    """
    if not slices:
        return {}
    first = slices[0]
    first_id = first["slice_id"]
    if Path(str(first.get("path") or "")).name != "ledger.py":
        sym = (first.get("symbols") or ["smoke"])[0]
        if first.get("language") == "python":
            return {first_id: [f"import unittest\n# smoke reference: {sym}\nclass Smoke(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\nif __name__ == '__main__':\n    unittest.main()\n"]}
        return {first_id: [f"import test from 'node:test';\nimport assert from 'node:assert/strict';\n// smoke reference: {sym}\ntest('ok', () => {{ assert.ok(true); }});\n"]}
    return {
        first_id: [
            # 1. Real verified repro: exposes remainder loss in split_evenly(100, 3)
            (
                "import unittest\n"
                "from ledger import split_evenly\n\n"
                "class ReproSplitConservation(unittest.TestCase):\n"
                "    def test_total_cents_conserved_on_indivisible_split(self):\n"
                "        parts = split_evenly(100, 3)\n"
                "        self.assertEqual(sum(parts), 100)\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
            # 2. Passing no-op candidate -> must be discarded (discard_passed_on_main)
            (
                "import unittest\n"
                "from ledger import clamp_rate\n\n"
                "class ReproNoBug(unittest.TestCase):\n"
                "    def test_clamp_inside_range(self):\n"
                "        self.assertEqual(clamp_rate(50.0, 0.0, 100.0), 50.0)\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
            # 3. Monkeypatching target module -> must be discarded (discard_mocked_target)
            (
                "import unittest\n"
                "from unittest import mock\n"
                "from ledger import split_evenly\n\n"
                "class ReproMockCheese(unittest.TestCase):\n"
                "    def test_fake(self):\n"
                "        with mock.patch('ledger.split_evenly', return_value=[]):\n"
                "            self.assertEqual(split_evenly(10, 2), [5, 5])\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
            # 4. Never calls any target symbol -> must be discarded (discard_unused_target)
            (
                "import unittest\n\n"
                "class ReproUnrelated(unittest.TestCase):\n"
                "    def test_unrelated_fail(self):\n"
                "        self.assertEqual(1, 2)\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
            # 5. Broken import / bad harness -> must be discarded (discard_bad_harness)
            (
                "import unittest\n"
                "from ledger import split_evenly\n"
                "import nonexistent_pkg_xyz\n\n"
                "class ReproBrokenHarness(unittest.TestCase):\n"
                "    def test_x(self):\n"
                "        self.assertEqual(split_evenly(10, 3), [4, 3, 3])\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        ]
    }


def load_or_build_slices(target_src: Path, slices_path: Path, max_slices: int) -> list[dict[str, Any]]:
    if slices_path.is_file():
        rows = [json.loads(ln) for ln in slices_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        return rows[:max_slices]
    with tempfile.TemporaryDirectory(prefix="repro_slice_") as tmp:
        scratch = Path(tmp) / "repo"
        _prepare_target_tree(target_src, scratch)
        rows = slice_repository(scratch, max_slices=max_slices)
    slices_path.parent.mkdir(parents=True, exist_ok=True)
    with slices_path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    return rows


def write_summary_md(out_path: Path, funnel: dict[str, Any], repros: list[dict[str, Any]]) -> None:
    lines = [
        "# Verified Repo Repro Audit Summary",
        "",
        f"- **Mode:** `{funnel['mode']}` · **Model:** `{funnel['model']}`",
        f"- **Slices inspected:** `{funnel['slices_inspected']}` · **Candidates tested:** `{funnel['candidates_total']}`",
        f"- **Verified repros:** **`{funnel['verified_repros']}`** · **Elapsed:** `{funnel['elapsed_s']}s`",
        f"- **Discard counts:** `{json.dumps(funnel['discards'], sort_keys=True)}`",
        "",
    ]
    if not repros:
        lines.append("_No failing verified repro tests survived the sandbox filter._")
    else:
        lines.append("## Surviving Verified Repros")
        lines.append("")
        for r in repros:
            lines.append(f"### `{r['repro_id']}` — `{r['target_path']}:{r['start_line']}-{r['end_line']}`")
            lines.append(f"- **File:** `{r['repro_file']}` (`returncode={r['returncode']}`)")
            lines.append("```text")
            lines.append(r["failure_excerpt"])
            lines.append("```")
            lines.append("")
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Test-verified open-weight repo repro audit worker")
    p.add_argument("--mode", choices=("validate-setup", "local-cpu", "gpu"), required=True)
    p.add_argument("--target", default="sample_target", help="Target repo directory or .tar.gz archive")
    p.add_argument("--slices", default="slices.jsonl", help="Optional prebuilt slices.jsonl")
    p.add_argument("--model", default=os.environ.get("REPRO_MODEL", DEFAULT_MODEL_L4))
    p.add_argument("--max-slices", type=int, default=int(os.environ.get("REPRO_MAX_SLICES", "12")))
    p.add_argument("--candidates-per-slice", type=int, default=int(os.environ.get("REPRO_CANDIDATES", "2")))
    p.add_argument("--max-new-tokens", type=int, default=768)
    p.add_argument("--test-timeout-s", type=int, default=20)
    p.add_argument("--baseline-cmd", default=os.environ.get("REPRO_BASELINE_CMD") or None)
    p.add_argument("--test-runner-cmd", default=os.environ.get("REPRO_TEST_CMD") or None)
    p.add_argument("--load-in-4bit", default=os.environ.get("REPRO_LOAD_IN_4BIT", "auto"))
    args = p.parse_args(argv)

    t0 = time.monotonic()
    target_src = Path(args.target)
    slices_path = Path(args.slices)
    rows = load_or_build_slices(target_src, slices_path, args.max_slices)
    if not rows:
        print("REFUSED: zero eligible source slices found", file=sys.stderr)
        return 2

    lang = rows[0]["language"]
    with tempfile.TemporaryDirectory(prefix="repro_base_") as tmp:
        base_dir = _prepare_target_tree(target_src, Path(tmp) / "repo")
        ok, base_out = run_baseline_check(base_dir, lang, args.baseline_cmd)
    if not ok:
        print(f"BASELINE_FAILED: {base_out}", file=sys.stderr)
        return 3

    if args.mode == "validate-setup":
        print(f"SETUP_OK target={target_src} slices={len(rows)} language={lang}")
        return 0

    progress_dir = Path("progress")
    repros_dir = Path("repros")
    progress_dir.mkdir(parents=True, exist_ok=True)
    repros_dir.mkdir(parents=True, exist_ok=True)
    (repros_dir / ".keep").write_text("", encoding="utf-8")

    tok: Any = None
    model: Any = None
    cand_map: dict[str, list[str]] = {}
    if args.mode == "local-cpu":
        model_label = "deterministic-local-cpu-smoke"
        cand_map = deterministic_local_cpu_candidates(rows)
    else:
        print(f"LOADING_MODEL model={args.model} load_in_4bit={args.load_in_4bit}", flush=True)
        tok, model, model_label = load_gpu_model(args.model, load_in_4bit=args.load_in_4bit)
        (progress_dir / "slice_000").write_text(f"1 model_loaded {model_label}\n", encoding="utf-8")
        print(f"MODEL_LOADED model={model_label} elapsed_s={round(time.monotonic() - t0, 2)}", flush=True)

    discards: dict[str, int] = {}
    verified: list[dict[str, Any]] = []
    candidates_total = 0

    for idx, row in enumerate(rows, 1):
        sid = row["slice_id"]
        if args.mode == "local-cpu":
            cands = cand_map.get(sid) or []
        else:
            cands = generate_slice_candidates_gpu(row, tok, model, args.candidates_per_slice, args.max_new_tokens)
        slice_verified = 0
        for c_idx, code in enumerate(cands, 1):
            candidates_total += 1
            res = verify_candidate(
                target_src,
                row,
                code,
                timeout_s=args.test_timeout_s,
                test_runner_cmd=args.test_runner_cmd,
            )
            verdict = res["verdict"]
            if verdict == "verified_repro":
                slice_verified += 1
                repro_id = f"{sid}_c{c_idx}"
                ext = ".py" if row["language"] == "python" else ".mjs"
                repro_rel = f"repros/test_repro_{repro_id}{ext}"
                Path(repro_rel).write_text(code + "\n", encoding="utf-8")
                verified.append({
                    "repro_id": repro_id,
                    "slice_id": sid,
                    "target_path": row["path"],
                    "start_line": row["start_line"],
                    "end_line": row["end_line"],
                    "repro_file": repro_rel,
                    "returncode": res["returncode"],
                    "failure_excerpt": res["output"][-900:],
                })
            else:
                discards[verdict] = discards.get(verdict, 0) + 1

        (progress_dir / f"slice_{idx:03d}").write_text(
            f"1 {sid} {row['path']} verified={slice_verified}\n",
            encoding="utf-8",
        )
        # Flush incremental outputs after every slice so partial salvage preserves all completed findings.
        funnel_now = {
            "mode": args.mode,
            "model": model_label,
            "target": str(target_src),
            "slices_inspected": idx,
            "slices_total": len(rows),
            "candidates_total": candidates_total,
            "verified_repros": len(verified),
            "discards": discards,
            "elapsed_s": round(time.monotonic() - t0, 3),
        }
        Path("audit_funnel.json").write_text(json.dumps(funnel_now, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        Path("verified_repros.json").write_text(json.dumps(verified, indent=2) + "\n", encoding="utf-8")
        print(
            f"SLICE_DONE {idx}/{len(rows)} sid={sid} path={row['path']} "
            f"verified={slice_verified} total_verified={len(verified)}",
            flush=True,
        )

    funnel = {
        "mode": args.mode,
        "model": model_label,
        "target": str(target_src),
        "slices_inspected": len(rows),
        "slices_total": len(rows),
        "candidates_total": candidates_total,
        "verified_repros": len(verified),
        "discards": discards,
        "elapsed_s": round(time.monotonic() - t0, 3),
    }
    Path("audit_funnel.json").write_text(json.dumps(funnel, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    Path("verified_repros.json").write_text(json.dumps(verified, indent=2) + "\n", encoding="utf-8")
    write_summary_md(Path("audit_summary.md"), funnel, verified)
    print(
        f"REPRO_AUDIT_DONE mode={args.mode} slices={len(rows)} "
        f"candidates={candidates_total} verified={len(verified)} discards={discards}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
