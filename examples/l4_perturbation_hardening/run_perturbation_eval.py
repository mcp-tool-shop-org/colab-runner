"""Worked example worker for Colab L4 (`L4`, standard) perturbation hardening evaluation.

Demonstrates two evaluation hardening practices motivated by studio trials:
1. Paired **GSM-NoOp** (irrelevant distractor clause injection) and **parametric** (numeric operand shift with
   recomputed ground truth) perturbations generated deterministically from `seed_items.jsonl`.
2. **Continuous log-prob margin scoring** (`margin = logp(gold) - max(logp(distractor))`), reporting paired continuous
   deltas (`delta_gsm_noop`, `delta_parametric`) instead of coarse binary 0/1 pass/fail accuracy. Binary grading creates
   large tie blocks when both arms pass easy items, erasing paired statistical power; continuous log-prob margins retain
   fine-grained sensitivity on every item.

Runs offline on `--mode local-cpu` (pure stdlib deterministic log-prob surrogate) and supports teacher-forced causal-LM
log-prob scoring on live L4 GPUs when `MODEL_ID` is supplied (or `L4_SMOKE_STUB=1` for dry verification).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import statistics
from pathlib import Path
from typing import Any


def _compute_answer(a: int, b: int, op: str) -> int:
    if op == "add":
        return a + b
    if op == "sub":
        return a - b
    if op == "mul":
        return a * b
    raise ValueError("unsupported op: %r" % (op,))


def build_variants(item: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Construct base, GSM-NoOp distractor, and parametric numeric variants for one seed item."""
    a, b, op = int(item["a"]), int(item["b"]), str(item["op"])
    base_gold = _compute_answer(a, b, op)
    base_prompt = str(item["template"]).format(a=a, b=b)
    noop_prompt = f"{base_prompt} {item['noop_clause']}"

    pa = a + int(item["delta_a"])
    pb = b + int(item["delta_b"])
    param_gold = _compute_answer(pa, pb, op)
    param_prompt = str(item["template"]).format(a=pa, b=pb)

    def _distractors(gold: int, x: int, y: int) -> list[str]:
        cands = [gold + 1, gold - 1, x + y, abs(x - y), gold + 3, gold + 5]
        out: list[str] = []
        for c in cands:
            if c != gold and str(c) not in out:
                out.append(str(c))
            if len(out) == 3:
                break
        return out

    return {
        "base": {
            "prompt": base_prompt,
            "gold": str(base_gold),
            "distractors": _distractors(base_gold, a, b),
        },
        "gsm_noop": {
            "prompt": noop_prompt,
            "gold": str(base_gold),
            "distractors": _distractors(base_gold, a, b),
        },
        "parametric": {
            "prompt": param_prompt,
            "gold": str(param_gold),
            "distractors": _distractors(param_gold, pa, pb),
        },
    }


def _surrogate_logp(prompt: str, candidate: str, *, is_gold: bool, variant: str) -> float:
    """Deterministic continuous log-probability surrogate for `--mode local-cpu` smoke verification."""
    h = int(hashlib.sha256(f"{variant}:{prompt}:{candidate}".encode("utf-8")).hexdigest()[:8], 16)
    jitter = ((h % 1000) / 1000.0) * 0.35
    if is_gold:
        penalty = {"base": 0.0, "gsm_noop": 0.42, "parametric": 0.18}[variant]
        p = max(0.05, min(0.97, 0.86 - penalty * 0.5 - jitter * 0.25))
    else:
        boost = {"base": 0.0, "gsm_noop": 0.08, "parametric": 0.04}[variant]
        p = max(0.01, min(0.45, 0.09 + boost + jitter * 0.18))
    return round(math.log(p), 6)


def _gpu_teacher_forced_logp(model: Any, tokenizer: Any, prompt: str, candidate: str) -> float:
    import torch  # type: ignore[import-not-found]

    full = f"{prompt}\nAnswer: {candidate}"
    prefix = f"{prompt}\nAnswer:"
    enc_full = tokenizer(full, return_tensors="pt").to(model.device)
    enc_pre = tokenizer(prefix, return_tensors="pt").to(model.device)
    prefix_len = enc_pre["input_ids"].shape[1]
    with torch.no_grad():
        logits = model(**enc_full).logits
        log_probs = torch.log_softmax(logits[:, :-1, :], dim=-1)
        target_ids = enc_full["input_ids"][:, 1:]
        tok_lp = log_probs.gather(-1, target_ids.unsqueeze(-1)).squeeze(-1)
        ans_lp = tok_lp[:, max(0, prefix_len - 1):]
        return float(ans_lp.sum().item())


def score_variant(
    variant_name: str,
    spec: dict[str, Any],
    *,
    scorer: Any = None,
) -> dict[str, Any]:
    """Compute continuous log-prob margin (`logp(gold) - max(logp(distractors))`) and binary accuracy."""
    if scorer is None:
        gold_lp = _surrogate_logp(spec["prompt"], spec["gold"], is_gold=True, variant=variant_name)
        dist_lps = [
            _surrogate_logp(spec["prompt"], d, is_gold=False, variant=variant_name)
            for d in spec["distractors"]
        ]
    else:
        gold_lp = scorer(spec["prompt"], spec["gold"])
        dist_lps = [scorer(spec["prompt"], d) for d in spec["distractors"]]
    best_dist_lp = max(dist_lps)
    margin = round(gold_lp - best_dist_lp, 6)
    return {
        "gold": spec["gold"],
        "gold_logp": round(gold_lp, 6),
        "best_distractor_logp": round(best_dist_lp, 6),
        "logp_margin": margin,
        "binary_correct": margin > 0.0,
    }


def _write_item_progress(out_dir: Path, idx: int) -> None:
    prog_dir = out_dir / "progress"
    prog_dir.mkdir(parents=True, exist_ok=True)
    tmp = prog_dir / f"item_{idx:04d}.tmp"
    tmp.write_text("1\n", encoding="utf-8")
    os.replace(tmp, prog_dir / f"item_{idx:04d}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="L4 GSM-NoOp & parametric perturbation continuous margin eval.")
    parser.add_argument("--mode", choices=("validate-setup", "local-cpu", "gpu"), default="local-cpu")
    args = parser.parse_args(argv)

    work_dir = Path(os.environ.get("CR_WORK_DIR") or ".").resolve()
    out_dir = Path(os.environ.get("CR_OUT_DIR") or (work_dir / "out")).resolve()
    seeds_path = work_dir / "seed_items.jsonl"
    items = [
        json.loads(line)
        for line in seeds_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    if args.mode == "validate-setup":
        print(f"[validate-setup] loaded {len(items)} perturbation seeds from {seeds_path.name}", flush=True)
        return 0

    scorer = None
    backend = "surrogate-cpu"
    if args.mode == "gpu" and os.environ.get("L4_SMOKE_STUB") != "1":
        model_id = (os.environ.get("MODEL_ID") or "").strip()
        if not model_id:
            raise SystemExit("MODEL_ID env var is required in --mode gpu (or set L4_SMOKE_STUB=1 for dry smoke)")
        import torch  # type: ignore[import-not-found]
        from transformers import AutoModelForCausalLM, AutoTokenizer  # type: ignore[import-not-found]

        tok = AutoTokenizer.from_pretrained(model_id)
        mod = AutoModelForCausalLM.from_pretrained(model_id, torch_dtype=torch.bfloat16, device_map="auto")
        mod.eval()
        scorer = lambda p, c: _gpu_teacher_forced_logp(mod, tok, p, c)
        backend = f"hf-causal-lm:{model_id}"
    elif args.mode == "gpu":
        backend = "gpu-smoke-stub"

    records: list[dict[str, Any]] = []
    for idx, item in enumerate(items, start=1):
        variants = build_variants(item)
        s_base = score_variant("base", variants["base"], scorer=scorer)
        s_noop = score_variant("gsm_noop", variants["gsm_noop"], scorer=scorer)
        s_param = score_variant("parametric", variants["parametric"], scorer=scorer)
        delta_noop = round(s_noop["logp_margin"] - s_base["logp_margin"], 6)
        delta_param = round(s_param["logp_margin"] - s_base["logp_margin"], 6)
        rec = {
            "id": item["id"],
            "base": s_base,
            "gsm_noop": s_noop,
            "parametric": s_param,
            "delta_margin_gsm_noop": delta_noop,
            "delta_margin_parametric": delta_param,
            "binary_tie_gsm_noop": s_base["binary_correct"] == s_noop["binary_correct"],
            "continuous_tie_gsm_noop": delta_noop == 0.0,
        }
        records.append(rec)
        _write_item_progress(out_dir, idx)
        print(
            f"[item] {idx}/{len(items)} id={item['id']} base_margin={s_base['logp_margin']:.3f} "
            f"delta_noop={delta_noop:+.3f} delta_param={delta_param:+.3f}",
            flush=True,
        )

    (work_dir / "item_scores.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8"
    )
    summary = {
        "schema_version": 1,
        "mode": args.mode,
        "backend": backend,
        "items_total": len(records),
        "mean_margin_base": round(statistics.fmean(r["base"]["logp_margin"] for r in records), 6),
        "mean_margin_gsm_noop": round(statistics.fmean(r["gsm_noop"]["logp_margin"] for r in records), 6),
        "mean_margin_parametric": round(statistics.fmean(r["parametric"]["logp_margin"] for r in records), 6),
        "mean_delta_gsm_noop": round(statistics.fmean(r["delta_margin_gsm_noop"] for r in records), 6),
        "mean_delta_parametric": round(statistics.fmean(r["delta_margin_parametric"] for r in records), 6),
        "binary_ties_gsm_noop": sum(1 for r in records if r["binary_tie_gsm_noop"]),
        "continuous_ties_gsm_noop": sum(1 for r in records if r["continuous_tie_gsm_noop"]),
    }
    (work_dir / "perturbation_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(
        f"[done] scored {len(records)} items (binary_ties={summary['binary_ties_gsm_noop']}, "
        f"continuous_ties={summary['continuous_ties_gsm_noop']})",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
