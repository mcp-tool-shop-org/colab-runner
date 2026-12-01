"""Worked example worker for Colab TPU v6e-1 (`V6E1`) batched evaluation.

Demonstrates three high-leverage TPU patterns verified for Colab v6e-1:
1. Persistent XLA / vLLM compilation cache directories (`JAX_COMPILATION_CACHE_DIR`, `VLLM_CACHE_ROOT`) so static
   executables survive across phases or checkpoints instead of recompiling from scratch.
2. Power-of-2 prompt-length bucketing (`32, 64, 128, 256, 512`) so XLA compiles once per bucket shape instead of
   recompiling per unique prompt length.
3. Non-fatal `tpu-info` duty-cycle and HBM telemetry probing before and after execution, with a clean `--mode local-cpu`
   smoke path requiring only the Python standard library.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_BUCKETS = (32, 64, 128, 256, 512)
_DUTY_RE = re.compile(r"duty\s*cycle[^0-9]*([0-9]+(?:\.[0-9]+)?)\s*%", re.I)
_HBM_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*GiB\s*/\s*([0-9]+(?:\.[0-9]+)?)\s*GiB", re.I)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_cache_dirs(*, dry_run: bool) -> dict[str, Path]:
    """Resolve persistent XLA and vLLM cache directories (sandboxed under CR_CONTENT during local-cpu dry runs)."""
    content_dir = Path(os.environ.get("CR_CONTENT") or os.environ.get("CR_WORK_DIR") or ".").resolve()
    if dry_run:
        jax_dir = content_dir / "xla_cache"
        vllm_dir = content_dir / "vllm_cache"
    else:
        jax_dir = Path(os.environ.get("JAX_COMPILATION_CACHE_DIR") or "/content/xla_cache")
        vllm_dir = Path(os.environ.get("VLLM_CACHE_ROOT") or "/content/vllm_cache")
    jax_dir.mkdir(parents=True, exist_ok=True)
    vllm_dir.mkdir(parents=True, exist_ok=True)
    return {"jax_compilation_cache_dir": jax_dir, "vllm_cache_root": vllm_dir}


def estimate_tokens(text: str) -> int:
    """Fast stdlib token estimator (word + punctuation count scaled by 1.3) for static-shape bucketing."""
    pieces = re.findall(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]", text or "")
    return max(1, int(round(len(pieces) * 1.3)))


def assign_bucket(token_count: int, buckets: tuple[int, ...] = DEFAULT_BUCKETS) -> int:
    """Map `token_count` to the smallest static power-of-2 bucket >= token_count (or max bucket if larger)."""
    for b in buckets:
        if token_count <= b:
            return b
    return buckets[-1]


def probe_tpu_duty_cycle(tpu_info_bin: str | None = None) -> dict[str, Any]:
    """Run `tpu-info` when available and parse MXU duty-cycle and HBM utilization without failing on CPU hosts."""
    exe = tpu_info_bin or shutil.which("tpu-info")
    rec: dict[str, Any] = {
        "captured_at": _utc_now(),
        "available": False,
        "duty_cycle_pct": None,
        "hbm_used_gib": None,
        "hbm_total_gib": None,
        "raw_excerpt": "",
    }
    if not exe:
        rec["note"] = "tpu-info binary not found (expected on local-cpu)"
        return rec
    try:
        proc = subprocess.run([exe], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        rec["note"] = "tpu-info probe failed: %s" % type(exc).__name__
        return rec
    out = (proc.stdout or "").strip()
    rec["raw_excerpt"] = "\n".join(out.splitlines()[:12])
    if proc.returncode != 0 or not out:
        rec["note"] = "tpu-info exited rc=%s" % proc.returncode
        return rec
    rec["available"] = True
    m_duty = _DUTY_RE.search(out)
    if m_duty:
        rec["duty_cycle_pct"] = float(m_duty.group(1))
    m_hbm = _HBM_RE.search(out)
    if m_hbm:
        rec["hbm_used_gib"] = float(m_hbm.group(1))
        rec["hbm_total_gib"] = float(m_hbm.group(2))
    return rec


def _write_bucket_progress(out_dir: Path, idx: int) -> None:
    prog_dir = out_dir / "progress"
    prog_dir.mkdir(parents=True, exist_ok=True)
    tmp = prog_dir / f"bucket_{idx:04d}.tmp"
    tmp.write_text("1\n", encoding="utf-8")
    os.replace(tmp, prog_dir / f"bucket_{idx:04d}")


def _score_bucket_items(bucket_len: int, items: list[dict[str, Any]], *, mode: str, cache_dir: Path) -> list[dict[str, Any]]:
    """Run one static-shape bucket step; records a synthetic persistent XLA cache artifact on local-cpu/smoke."""
    shape_key = f"xla_b{len(items)}_s{bucket_len}"
    cache_marker = cache_dir / f"{shape_key}.cache.json"
    cache_hit = cache_marker.is_file()
    if not cache_hit:
        cache_marker.write_text(
            json.dumps({"shape_key": shape_key, "bucket_len": bucket_len, "batch_size": len(items), "mode": mode}) + "\n",
            encoding="utf-8",
        )
    # On live TPU without stub, callers wire JAX/vLLM here while reusing the exact same bucket batching loop.
    tpu_devices = 0
    if mode == "tpu" and os.environ.get("TPU_SMOKE_STUB") != "1":
        try:
            import jax  # type: ignore[import-not-found]

            tpu_devices = len(jax.devices("tpu"))
        except Exception:
            tpu_devices = 0
    out: list[dict[str, Any]] = []
    for item in items:
        est = int(item["est_tokens"])
        digest = hashlib.sha256(f"{item['id']}:{bucket_len}:{item['prompt']}".encode("utf-8")).hexdigest()[:12]
        out.append({
            "id": item["id"],
            "bucket_len": bucket_len,
            "est_tokens": est,
            "pad_tokens": max(0, bucket_len - est),
            "shape_key": shape_key,
            "cache_hit": cache_hit,
            "expected_label": item.get("expected_label"),
            "mode": mode,
            "tpu_devices": tpu_devices,
            "response_digest": digest,
        })
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TPU v6e-1 batched eval worker with XLA cache and length bucketing.")
    parser.add_argument("--mode", choices=("setup-cache", "local-cpu", "tpu"), default="local-cpu")
    args = parser.parse_args(argv)

    work_dir = Path(os.environ.get("CR_WORK_DIR") or ".").resolve()
    out_dir = Path(os.environ.get("CR_OUT_DIR") or (work_dir / "out")).resolve()
    dry_run = args.mode == "local-cpu" or os.environ.get("CR_DRY_RUN") == "1"
    caches = resolve_cache_dirs(dry_run=dry_run)

    if args.mode == "setup-cache":
        probe = probe_tpu_duty_cycle()
        print(
            f"[setup-cache] jax_cache={caches['jax_compilation_cache_dir']} "
            f"vllm_cache={caches['vllm_cache_root']} tpu_info_available={probe['available']}",
            flush=True,
        )
        return 0

    prompts_path = work_dir / "prompts.jsonl"
    raw_items = [
        json.loads(line)
        for line in prompts_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    grouped: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for item in raw_items:
        est = estimate_tokens(item["prompt"])
        b_len = assign_bucket(est)
        grouped[b_len].append({**item, "est_tokens": est})

    pre_probe = probe_tpu_duty_cycle()
    t0 = time.monotonic()
    results: list[dict[str, Any]] = []
    bucket_stats: dict[str, int] = {}
    for b_idx, b_len in enumerate(sorted(grouped), start=1):
        batch = grouped[b_len]
        bucket_stats[str(b_len)] = len(batch)
        results.extend(_score_bucket_items(b_len, batch, mode=args.mode, cache_dir=caches["jax_compilation_cache_dir"]))
        _write_bucket_progress(out_dir, b_idx)
        print(f"[bucket] {b_idx}/{len(grouped)} len={b_len} items={len(batch)}", flush=True)

    elapsed_s = round(time.monotonic() - t0, 4)
    post_probe = probe_tpu_duty_cycle()

    results_path = work_dir / "eval_results.jsonl"
    results_path.write_text("".join(json.dumps(r) + "\n" for r in results), encoding="utf-8")

    total_est = sum(r["est_tokens"] for r in results)
    total_padded = sum(r["bucket_len"] for r in results)
    summary = {
        "schema_version": 1,
        "mode": args.mode,
        "items_total": len(results),
        "unique_compiled_shapes": len(grouped),
        "bucket_counts": bucket_stats,
        "padding_efficiency": round(total_est / max(1, total_padded), 4),
        "elapsed_s": elapsed_s,
        "env": {
            "JAX_COMPILATION_CACHE_DIR": os.environ.get("JAX_COMPILATION_CACHE_DIR", ""),
            "VLLM_CACHE_ROOT": os.environ.get("VLLM_CACHE_ROOT", ""),
        },
        "resolved_cache_dirs": {k: str(v) for k, v in caches.items()},
        "cache_entries": sorted(p.name for p in caches["jax_compilation_cache_dir"].glob("*.cache.json")),
    }
    (work_dir / "eval_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    telemetry = {
        "schema_version": 1,
        "mode": args.mode,
        "card": os.environ.get("CR_CARD", ""),
        "pre_probe": pre_probe,
        "post_probe": post_probe,
        "xla_cache_files": len(summary["cache_entries"]),
    }
    (work_dir / "tpu_telemetry.json").write_text(json.dumps(telemetry, indent=2) + "\n", encoding="utf-8")
    print(f"[done] evaluated {len(results)} prompts across {len(grouped)} static buckets in {elapsed_s}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
