# Repo Repro Audit (`L4` / `A100` Test-Verified Bug-Reproducer Factory)

Turns spare Colab `L4` (`~2.33 CU/hr`) or `A100 40 GB` (`~8.16 CU/hr`) hours into a **zero-noise bug reproducer pipeline** for any repository:

1. **Hotspot Slicing (`slice_repo.py`):** Reads `atlas/structure.json` (when present) to prioritize untested files, skips tests/vendored trees, splits large modules into bounded windows, and extracts **AST public API signatures + 1-line docstrings + matching sibling test excerpts** so models see exact method names and input formats.
2. **Baseline Gate (`--mode validate-setup`):** Runs the target repo's test toolchain before loading weights so a broken environment stops immediately instead of burning compute units.
3. **Open-Weight Propose + Sandboxed Verify (`run_repro_audit.py`):**
   - Defaults to Apache-2.0 ungated `Qwen/Qwen2.5-Coder-14B-Instruct` (`bfloat16` on `A100 40 GB` / `G4 96 GB`; automatic `NF4 4-bit` via `bitsandbytes` on `L4 24 GB`, falling back cleanly to `Qwen/Qwen2.5-Coder-7B-Instruct` in `bf16` if `bitsandbytes` is absent).
   - Runs every candidate test in an isolated scratch copy with credentials stripped from the environment and a hard timeout.
   - **Auto-discards false positives on the VM:** tests that pass on `main`, fail to import/compile, raise harness-originated `AttributeError`/`TypeError` (hallucinated methods or wrong-type dict/primitive arguments), mock/monkeypatch the target module, or never call any symbol from the target slice never come home — while preserving genuine exceptions raised inside target library code.
   - Only **surviving, machine-verified failing repros** land in `collected/verified_repros.json`, `collected/audit_summary.md`, and `collected/repros/`.

## Rehearse locally at `$0`

```bash
python3 -m colab_runner launch --spec examples/repo_repro_audit/colab-window.toml --out-dir /tmp/repro-dry --dry
python3 -m colab_runner launch --spec examples/repo_repro_audit/colab-window.toml --out-dir /tmp/repro-cpu --local-cpu
```

In `--local-cpu` mode, the worker runs five realistic candidates against `sample_target/ledger.py` (one genuine conservation bug repro, one passing no-op, one target-mocking cheese test, one unused-target failure, and one broken-import harness) and verifies that **4/5 noise candidates are discarded and exactly 1 verified repro survives**.
