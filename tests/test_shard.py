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


if __name__ == "__main__":
    unittest.main()
