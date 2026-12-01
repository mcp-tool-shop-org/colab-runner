"""Sample mini-module for `--local-cpu` rehearsal of the repo repro audit pipeline.

Contains one real boundary bug (`apply_discount` truncates `0 < percent < 1`
improperly when computing integer cents, and `split_evenly` drops remainder
instead of conserving total cents) plus one clean function (`clamp_rate`).
"""

from __future__ import annotations


def clamp_rate(value: float, low: float = 0.0, high: float = 100.0) -> float:
    """Clamp `value` into `[low, high]`."""
    if low > high:
        raise ValueError("low must not exceed high")
    return max(low, min(high, value))


def split_evenly(total_cents: int, parts: int) -> list[int]:
    """Split `total_cents` across `parts` recipients conserving the exact total."""
    if parts <= 0:
        raise ValueError("parts must be positive")
    if total_cents < 0:
        raise ValueError("total_cents must be non-negative")
    # Planted bug for deterministic local-cpu verification: drops remainder cents.
    base = total_cents // parts
    return [base for _ in range(parts)]
