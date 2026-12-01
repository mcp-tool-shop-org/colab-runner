# Worked example: TPU v6e-1 batched evaluation

Ready-to-run Colab `V6E1` (`shape = "standard"`, `max_rate = 4.5`) template demonstrating the three studio TPU
readiness practices:

1. **Persistent compilation caches:** Declares `JAX_COMPILATION_CACHE_DIR=/content/xla_cache`,
   `JAX_PERSISTENT_CACHE_MIN_ENTRY_SIZE_BYTES=0`, `JAX_PERSISTENT_CACHE_MIN_COMPILE_TIME_SECS=1`, and
   `VLLM_CACHE_ROOT=/content/vllm_cache` in `[job].env` so compiled XLA executables are cached across buckets and
   reused rather than recompiled.
2. **Static prompt-length bucketing:** `run_tpu_eval.py` groups `prompts.jsonl` into power-of-2 static length buckets
   (`32, 64, 128, 256, 512`) so XLA compiles one executable per bucket shape instead of recompiling for every distinct
   prompt length, and emits one progress marker per finished bucket under `$CR_OUT_DIR/progress/bucket_NNNN`.
3. **TPU telemetry & VM gate:** Before setup runs on live `V6E1`, `colab-runner` verifies live TPU attachment and
   captures host `vcpus` and `ram_gib` in `vm_card.json` (failing cleanly with `card_mismatch` if no TPU is attached).
   The worker additionally runs a non-fatal `tpu-info` duty-cycle and HBM probe into `tpu_telemetry.json`.

## Plan only (zero `colab` calls)

```bash
python -m colab_runner launch --spec examples/tpu_v6e_batched_eval/colab-window.toml --out-dir runs/tpu-dry --dry
```

## Offline CPU smoke run (zero `colab` calls)

```bash
python -m colab_runner launch --spec examples/tpu_v6e_batched_eval/colab-window.toml --out-dir runs/tpu-cpu --local-cpu
python -m colab_runner status --out-dir runs/tpu-cpu
```

## Live TPU v6e-1 window (requires compute authorization)

```bash
python -m colab_runner launch \
  --spec examples/tpu_v6e_batched_eval/colab-window.toml \
  --out-dir runs/tpu-v6e-01 \
  --cap 5.0 --max-rate 4.5
```
