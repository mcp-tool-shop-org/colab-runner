"""Atheris fuzz harness for colab_cli token scrubbers, byte twins, and session parser."""

from __future__ import annotations

import os
import re
import sys

import atheris

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

with atheris.instrument_imports():
    from colab_runner.colab_cli import (
        BYTE_TOKEN_PATTERNS,
        EXTRA_BYTE_TOKEN_PATTERNS,
        binary_token_hit,
        is_binary_bytes,
        parse_sessions_output,
        scrub,
        scrub_extra_tokens,
        scrub_home_paths,
        scrub_tokens,
        token_shaped,
    )

_KNOWN_PATTERN_NAMES = frozenset(name for name, _ in BYTE_TOKEN_PATTERNS) | frozenset(
    name for name, _ in EXTRA_BYTE_TOKEN_PATTERNS
)
_ALNUM = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


def _synth_token(fdp: atheris.FuzzedDataProvider, prefix: str, length: int = 24) -> str:
    chars = [_ALNUM[fdp.ConsumeIntInRange(0, len(_ALNUM) - 1)] for _ in range(length)]
    return prefix + "".join(chars)


def TestOneInput(data: bytes) -> None:
    fdp = atheris.FuzzedDataProvider(data)
    raw_len = fdp.ConsumeIntInRange(0, 512)
    raw = data[:raw_len] if raw_len else b""
    text = fdp.ConsumeUnicodeNoSurrogates(256)

    # 1. Text scrubbing invariants on arbitrary Unicode strings
    scrubbed = scrub(text)
    assert isinstance(scrubbed, str)
    assert isinstance(scrub_tokens(text), str)
    assert isinstance(scrub_extra_tokens(text), str)
    assert isinstance(scrub_home_paths(text), str)

    # Inject synthetic tokens alongside fuzzed surrounding text and verify redaction
    tok_hf = _synth_token(fdp, "hf_", 24)
    tok_ghp = _synth_token(fdp, "ghp_", 24)
    tok_bearer = "aB1" + _synth_token(fdp, "", 22)
    payload = f"{text} HF_TOKEN={tok_hf} Authorization: Bearer {tok_bearer} {tok_ghp}"
    redacted = scrub(payload)
    assert tok_hf[3:] not in redacted
    assert tok_ghp not in redacted
    assert tok_bearer not in redacted
    assert "[REDACTED]" in redacted

    # 2. Binary classification & byte-twin scanner
    bin_flag = is_binary_bytes(raw)
    assert isinstance(bin_flag, bool)
    if b"\x00" in raw:
        assert bin_flag is True
    utf8_bytes = text.replace("\x00", " ").encode("utf-8")
    assert is_binary_bytes(utf8_bytes) is False

    shaped = token_shaped(raw[:64])
    assert isinstance(shaped, bool)

    hit = binary_token_hit(raw)
    assert hit is None or hit in _KNOWN_PATTERN_NAMES

    # Byte-twin binary scan must catch injected synthetic tokens inside binary frames
    bin_poison = b"\x89PNG\r\n\x1a\n\x00" + tok_hf.encode("ascii") + b"\x00" + raw[:32]
    assert binary_token_hit(bin_poison) is not None
    bearer_poison = b"\x00Bearer " + tok_bearer.encode("ascii") + b"\x00"
    assert binary_token_hit(bearer_poison) == "Bearer"

    # 3. `colab sessions` table parser never crashes and returns well-typed rows
    rows = parse_sessions_output(text)
    assert isinstance(rows, list)
    for row in rows:
        assert isinstance(row, dict)
        assert "session" in row and "hardware" in row and "shape" in row

    # Synthesize valid session rows from fuzzed fields
    hw = fdp.ConsumeUnicodeNoSurrogates(16).replace("|", " ").replace("\n", " ")
    sh = fdp.ConsumeUnicodeNoSurrogates(16).replace("|", " ").replace("\n", " ")
    sid = re.sub(r"[\[\]\r\n]+", "", fdp.ConsumeUnicodeNoSurrogates(16)) or "s1"
    line = f"[{sid}] ep-{sid} | Hardware: {hw} | Shape: {sh} | Variant: GPU\n"
    parsed_rows = parse_sessions_output(line)
    assert len(parsed_rows) == 1
    assert parsed_rows[0]["session"] == sid


if __name__ == "__main__":
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()
