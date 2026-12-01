# Worked example: L4 perturbation hardening (continuous log-prob margins)

Ready-to-run Colab `L4` (`shape = "standard"`, `max_rate = 2.5`) template demonstrating:

1. **GSM-NoOp & parametric perturbations:** Each item in `seed_items.jsonl` deterministically expands into three paired
   variants: `base`, `gsm_noop` (injecting an irrelevant distractor clause with unchanged answer), and `parametric`
   (shifting numeric operands and recomputing ground truth).
2. **Continuous log-prob margin scoring:** Scores every variant via
   `logp_margin = logp(gold) - max(logp(distractors))` and records paired continuous deltas (`delta_margin_gsm_noop`,
   `delta_margin_parametric`). Unlike coarse binary 0/1 accuracy — which collapses paired differences into tie blocks
   whenever both conditions pass — continuous margins preserve sensitivity across every item.
3. **Offline smoke & live L4 path:** `--local-cpu` exercises the entire runner, VM host telemetry (`vm_card.json`),
   per-item progress markers (`progress/item_*`), and output collection with a stdlib deterministic log-prob surrogate.
   Live `L4` runs accept `--env MODEL_ID=<hf-model>` for teacher-forced causal-LM scoring (or `--env L4_SMOKE_STUB=1`
   for zero-download VM smoke verification).

## Plan only (zero `colab` calls)

```bash
python -m colab_runner launch --spec examples/l4_perturbation_hardening/colab-window.toml --out-dir runs/l4-dry --dry
```

## Offline CPU smoke run (zero `colab` calls)

```bash
python -m colab_runner launch --spec examples/l4_perturbation_hardening/colab-window.toml --out-dir runs/l4-cpu --local-cpu
python -m colab_runner status --out-dir runs/l4-cpu
```

## Live L4 window (requires compute authorization)

```bash
python -m colab_runner launch \
  --spec examples/l4_perturbation_hardening/colab-window.toml \
  --out-dir runs/l4-perturb-01 \
  --cap 4.0 --max-rate 2.5 \
  --env MODEL_ID=Qwen/Qwen2.5-7B-Instruct
```
