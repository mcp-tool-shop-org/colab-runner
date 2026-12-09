"""Atheris fuzz harness for colab_runner.cards and colab_runner.manifest parsers."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import atheris

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

with atheris.instrument_imports():
    from colab_runner.cards import (
        CARDS,
        CardSpec,
        pool_key_for_card,
        pool_key_for_session_row,
        resolve_card,
        validate_card_and_shape,
    )
    from colab_runner.errors import Refused
    from colab_runner.manifest import WindowSpec, _parse_preregistration

_CARDS_AND_FUZZ = ("CPU", "T4", "L4", "G4", "A100", "A100_80GB", "V5E1", "V6E1", "H100")
_SHAPES_AND_FUZZ = (None, "", "standard", "high-mem", "High-RAM", "Standard", "invalid")


def TestOneInput(data: bytes) -> None:
    fdp = atheris.FuzzedDataProvider(data)
    card_txt = fdp.ConsumeUnicodeNoSurrogates(24)
    shape_txt = fdp.ConsumeUnicodeNoSurrogates(24)

    # 1. Card catalog resolution and shape validation must return CardSpec or raise Refused
    try:
        spec = resolve_card(card_txt)
        assert isinstance(spec, CardSpec)
        assert spec.available is True
        assert spec.name in CARDS
    except Refused:
        pass

    picked_card = _CARDS_AND_FUZZ[fdp.ConsumeIntInRange(0, len(_CARDS_AND_FUZZ) - 1)]
    picked_shape = _SHAPES_AND_FUZZ[fdp.ConsumeIntInRange(0, len(_SHAPES_AND_FUZZ) - 1)]
    for c_in, s_in in ((card_txt, shape_txt), (picked_card, picked_shape)):
        try:
            spec, clean_shape = validate_card_and_shape(c_in, s_in)
            assert isinstance(spec, CardSpec)
            assert clean_shape in (None, "standard", "high-mem")
            if spec.name == "G4":
                assert clean_shape == "standard"
            pkey = pool_key_for_card(spec, clean_shape)
            assert isinstance(pkey, str) and len(pkey) > 0
        except Refused:
            pass

    # 2. Session-row pool key mapping
    pkey_row = pool_key_for_session_row({"hardware": card_txt, "shape": shape_txt})
    assert pkey_row is None or isinstance(pkey_row, str)

    # 3. Pre-registration parser across .md / .json / .toml formats
    prereg_bytes = data[:512]
    for suffix in ("prereg.md", "prereg.json", "prereg.toml"):
        try:
            parsed = _parse_preregistration(Path(suffix), prereg_bytes)
            assert isinstance(parsed, dict)
            assert "study" in parsed and "allowed_cards" in parsed and "sealed_paths" in parsed
        except Refused:
            pass

    # 4. WindowSpec.from_mapping on fuzzed structured JSON or synthetic mappings
    raw_json = fdp.ConsumeUnicodeNoSurrogates(256)
    mapping = None
    try:
        decoded = json.loads(raw_json)
        if isinstance(decoded, dict):
            mapping = decoded
    except ValueError:
        mapping = None

    if mapping is None:
        mapping = {
            "schema_version": 1 if fdp.ConsumeBool() else fdp.ConsumeIntInRange(-2, 5),
            "project": {
                "repo": fdp.ConsumeUnicodeNoSurrogates(24),
                "study": fdp.ConsumeUnicodeNoSurrogates(24),
                "job": fdp.ConsumeUnicodeNoSurrogates(24),
            },
            "compute": {
                "card": picked_card if fdp.ConsumeBool() else card_txt,
                "shape": picked_shape if picked_shape is not None else shape_txt,
                "max_rate": fdp.ConsumeFloatInRange(-5.0, 50.0),
                "cap": fdp.ConsumeFloatInRange(-5.0, 100.0),
                "wall_s": fdp.ConsumeFloatInRange(-10.0, 7200.0),
            },
            "inputs": {"root": ".", "files": [fdp.ConsumeUnicodeNoSurrogates(32)]},
            "job": {"run": [fdp.ConsumeUnicodeNoSurrogates(32)] if fdp.ConsumeBool() else []},
            "outputs": {"collect": [fdp.ConsumeUnicodeNoSurrogates(32)]},
        }

    try:
        ws = WindowSpec.from_mapping(mapping, base_dir=Path("."))
        assert isinstance(ws, WindowSpec)
        assert ws.schema_version == 1
        assert len(ws.run_commands) >= 1
    except Refused:
        pass


if __name__ == "__main__":
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()
