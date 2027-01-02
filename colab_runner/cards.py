"""Platform card catalog, shape validation, study ledger, and VM GPU assertions.

Measured Colab Ultimate plan pool facts (dated 2026-12-09):
- Total active sessions across the account: 20.
- Per-accelerator pool ceilings: 3 each for A100 40 GB (`Standard`), A100 80 GB (`High-RAM`), G4 (RTX PRO 6000 96 GB),
  and L4; 2 for T4; 5 for CPU.
- H100 is unavailable on the plan (refused up front with CARD_UNAVAILABLE).
- Shape rules (from installed `google-colab-cli` `colab_cli/client.py:92-118`, `colab_cli/commands/session.py:52-171`):
  - CPU always opens with `--high-mem` and takes no `--shape`;
  - L4 and G4 are Standard-only (`G4` paired with `google-colab-cli >= 0.8.1` fixing upstream `#345`);
  - V5E1/V6E1 are in `HIGH_MEM_ONLY_ACCELERATORS` where `--high-mem` is ignored by the CLI (`resolve_assign_shape`
    returns `None`) and `colab sessions` displays `Shape: Standard`; `colab new` opens them via `--tpu v5e1|v6e1`;
  - T4 and A100 require an explicit `standard` or `high-mem` shape (there is no silent default).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from colab_runner.errors import Refused
from colab_runner.runner import write_json_atomic

PLATFORM_FACTS_UPDATED = "2026-12-09"
TOTAL_SESSION_CEILING = 20
CARD_CHECK_FAIL_RC = 42


@dataclass(frozen=True)
class CardSpec:
    """Platform specifications, CLI flag, catalog rate floor, and GPU assertion thresholds for one card type."""

    name: str
    cli_gpu: str
    cli_flag: str  # "--cpu" | "--gpu" | "--tpu"
    card_class: str  # "cpu" | "gpu"
    available: bool
    pool_ceiling: int
    shapes: tuple[str, ...]
    default_rate: Optional[float]
    min_rate: float
    min_vram_mib: int
    min_compute_cap: tuple[int, int]
    name_tokens: tuple[str, ...]


CARDS: dict[str, CardSpec] = {
    "CPU": CardSpec(
        name="CPU",
        cli_gpu="CPU",
        cli_flag="--cpu",
        card_class="cpu",
        available=True,
        pool_ceiling=5,
        shapes=(),
        default_rate=0.26,
        min_rate=0.26,
        min_vram_mib=0,
        min_compute_cap=(0, 0),
        name_tokens=(),
    ),
    "T4": CardSpec(
        name="T4",
        cli_gpu="T4",
        cli_flag="--gpu",
        card_class="gpu",
        available=True,
        pool_ceiling=2,
        shapes=("standard", "high-mem"),
        default_rate=None,
        min_rate=1.07,
        min_vram_mib=14000,
        min_compute_cap=(7, 5),
        name_tokens=("T4",),
    ),
    "L4": CardSpec(
        name="L4",
        cli_gpu="L4",
        cli_flag="--gpu",
        card_class="gpu",
        available=True,
        pool_ceiling=3,
        shapes=("standard",),
        default_rate=None,
        min_rate=1.00,
        min_vram_mib=21500,
        min_compute_cap=(8, 9),
        name_tokens=("L4",),
    ),
    "G4": CardSpec(
        name="G4",
        cli_gpu="G4",
        cli_flag="--gpu",
        card_class="gpu",
        available=True,
        pool_ceiling=3,
        shapes=("standard",),
        default_rate=None,
        min_rate=10.05,
        min_vram_mib=90000,
        min_compute_cap=(8, 9),
        name_tokens=("RTX PRO 6000", "G4"),
    ),
    "A100": CardSpec(
        name="A100",
        cli_gpu="A100",
        cli_flag="--gpu",
        card_class="gpu",
        available=True,
        pool_ceiling=3,
        shapes=("standard", "high-mem"),
        default_rate=None,
        min_rate=1.00,
        min_vram_mib=38000,
        min_compute_cap=(8, 0),
        name_tokens=("A100",),
    ),
    "A100_80GB": CardSpec(
        name="A100_80GB",
        cli_gpu="A100",
        cli_flag="--gpu",
        card_class="gpu",
        available=True,
        pool_ceiling=3,
        shapes=("high-mem",),
        default_rate=None,
        min_rate=1.00,
        min_vram_mib=76000,
        min_compute_cap=(8, 0),
        name_tokens=("A100",),
    ),
    "V5E1": CardSpec(
        name="V5E1",
        cli_gpu="v5e1",
        cli_flag="--tpu",
        card_class="gpu",
        available=True,
        pool_ceiling=1,
        shapes=("standard",),
        default_rate=None,
        min_rate=1.00,
        min_vram_mib=0,
        min_compute_cap=(0, 0),
        name_tokens=("V5E", "V5LITEPOD"),
    ),
    "V6E1": CardSpec(
        name="V6E1",
        cli_gpu="v6e1",
        cli_flag="--tpu",
        card_class="gpu",
        available=True,
        pool_ceiling=1,
        shapes=("standard",),
        default_rate=None,
        min_rate=1.00,
        min_vram_mib=0,
        min_compute_cap=(0, 0),
        name_tokens=("V6E", "TRILLIUM"),
    ),
    "H100": CardSpec(
        name="H100",
        cli_gpu="H100",
        cli_flag="--gpu",
        card_class="gpu",
        available=False,
        pool_ceiling=0,
        shapes=("standard", "high-mem"),
        default_rate=None,
        min_rate=1.00,
        min_vram_mib=76000,
        min_compute_cap=(9, 0),
        name_tokens=("H100",),
    ),
}

_CARD_ALIASES = {
    "A100-80GB": "A100_80GB",
    "A100 80GB": "A100_80GB",
    "A100_40GB": "A100",
    "A100-40GB": "A100",
}


def resolve_card(card: str) -> CardSpec:
    """Resolve and validate a card name against the catalog, refusing unknown or unavailable cards."""
    key = (card or "").strip().upper()
    key = _CARD_ALIASES.get(key, key)
    spec = CARDS.get(key)
    if spec is None:
        raise Refused("CARD_UNKNOWN", "unknown Colab card %r" % (card,))
    if not spec.available:
        raise Refused("CARD_UNAVAILABLE", "card %s is currently unavailable on the Colab plan" % spec.name)
    return spec


def validate_card_and_shape(card: str, shape: Optional[str]) -> tuple[CardSpec, Optional[str]]:
    """Validate card availability and machine shape compatibility before any `colab` call."""
    spec = resolve_card(card)
    clean_shape = shape.strip().lower() if isinstance(shape, str) and shape.strip() else None
    if spec.card_class == "cpu":
        if clean_shape is not None:
            raise Refused(
                "SHAPE_NOT_FOR_CPU",
                "CPU card always opens with --high-mem and does not accept shape=%r" % clean_shape,
            )
        return spec, None
    if clean_shape is None:
        raise Refused(
            "SHAPE_REQUIRED",
            "card %s requires an explicit shape ('standard' or 'high-mem')" % spec.name,
        )
    if clean_shape not in ("standard", "high-mem"):
        raise Refused("SHAPE_INVALID", "invalid shape %r: expected 'standard' or 'high-mem'" % clean_shape)
    if clean_shape == "high-mem" and spec.shapes == ("standard",):
        raise Refused(
            "SHAPE_HIGH_MEM_UNAVAILABLE",
            "%s only opens in Standard shape on Colab; pass shape='standard'" % spec.name,
        )
    if clean_shape == "standard" and spec.shapes == ("high-mem",):
        raise Refused(
            "SHAPE_STANDARD_UNAVAILABLE",
            "%s only opens in High-RAM shape on Colab; pass shape='high-mem'" % spec.name,
        )
    return spec, clean_shape


def shape_row_label(shape: str) -> str:
    """Return the `colab sessions` Shape column label expected for a requested shape."""
    return "High-RAM" if shape == "high-mem" else "Standard"


def pool_key_for_card(spec: CardSpec, shape: Optional[str]) -> str:
    """Return the exact per-tier pool key (separating A100 40 GB `Standard` from A100 80 GB `High-RAM`)."""
    if spec.name == "A100_80GB" or (spec.name == "A100" and shape == "high-mem"):
        return "A100_80GB"
    if spec.name == "A100":
        return "A100_40GB"
    return spec.name


def pool_key_for_session_row(row: Mapping[str, Optional[str]]) -> Optional[str]:
    """Derive the pool key strictly from a parsed `colab sessions` row's `Hardware:` and `Shape:` fields."""
    hw = (row.get("hardware") or "").strip().upper()
    sh = (row.get("shape") or "").strip()
    if not hw:
        return None
    if hw == "CPU" or hw == "NONE":
        return "CPU"
    if hw in ("T4", "L4", "G4", "V5E1", "V6E1", "H100"):
        return hw
    if hw == "A100":
        return "A100_80GB" if sh.lower() == "high-ram" else "A100_40GB"
    if hw in ("A100 80GB", "A100-80GB", "A100_80GB"):
        return "A100_80GB"
    if hw in ("A100 40GB", "A100-40GB", "A100_40GB"):
        return "A100_40GB"
    return None


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _window_locks_gpu(w: Any) -> bool:
    """Return True when a recorded window entry represents an opened GPU window (legacy entries default opened)."""
    if not isinstance(w, dict):
        return False
    opened_val = w.get("opened")
    opened = True if opened_val is None else bool(opened_val)
    if not opened:
        return False
    card_class = w.get("card_class")
    if card_class is None:
        return str(w.get("card") or "").strip().upper() != "CPU"
    return card_class == "gpu"


class StudyLedger:
    """Records per-study GPU card commitments and run outcomes so one study never mixes cards (e.g. G4 and A100)."""

    def __init__(self, ledger_file: Path):
        self.ledger_file = Path(ledger_file)

    def check_card(self, study: str, card: str) -> None:
        """Refuse switching or pooling GPU cards within one study (CPU runs never lock a GPU card)."""
        spec = resolve_card(card)
        if spec.card_class == "cpu" or not study:
            return
        data = _load_json_dict(self.ledger_file)
        studies = data.get("studies", {})
        entry = studies.get(study) if isinstance(studies, dict) else None
        if isinstance(entry, dict) and entry.get("card") and entry["card"] != spec.name:
            raise Refused(
                "CARD_MIX_REFUSED",
                "study %r is already locked to %s; cannot run on %s without starting a separate study"
                % (study, entry["card"], spec.name),
            )

    def reserve_card(
        self,
        study: str,
        card: str,
        *,
        session: str,
        window_id: str,
        at: Optional[str] = None,
    ) -> None:
        """Lock `study` to `card` atomically before `colab new` runs, refusing mixed cards across windows."""
        spec = resolve_card(card)
        if spec.card_class == "cpu" or not study:
            return
        data = _load_json_dict(self.ledger_file)
        studies = data.setdefault("studies", {})
        if not isinstance(studies, dict):
            studies = {}
            data["studies"] = studies
        entry = studies.setdefault(study, {"card": None, "reservations": [], "windows": []})
        if entry.get("card") and entry["card"] != spec.name:
            raise Refused(
                "CARD_MIX_REFUSED",
                "study %r is already locked to %s; cannot run on %s without starting a separate study"
                % (study, entry["card"], spec.name),
            )
        entry["card"] = spec.name
        reservations = entry.setdefault("reservations", [])
        reservations.append({
            "window_id": window_id,
            "session": session,
            "card": spec.name,
            "at": at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        write_json_atomic(self.ledger_file, data)

    def release_reservation(self, study: str, *, window_id: str) -> None:
        """Release a failed-open reservation and clear the study card lock if no GPU window ever opened."""
        if not study or not self.ledger_file.is_file():
            return
        data = _load_json_dict(self.ledger_file)
        studies = data.get("studies")
        entry = studies.get(study) if isinstance(studies, dict) else None
        if not isinstance(entry, dict):
            return
        reservations = entry.get("reservations")
        if isinstance(reservations, list):
            entry["reservations"] = [
                r for r in reservations if isinstance(r, dict) and r.get("window_id") != window_id
            ]
        else:
            entry["reservations"] = []
        raw_windows = entry.get("windows")
        windows = raw_windows if isinstance(raw_windows, list) else []
        opened_gpu = any(_window_locks_gpu(w) for w in windows)
        if not entry["reservations"] and not opened_gpu:
            entry["card"] = None
        write_json_atomic(self.ledger_file, data)

    def record_window(self, study: str, outcome: Mapping[str, Any]) -> None:
        """Append or update a closed window summary in the study ledger, keeping lock if unstopped."""
        if not study:
            return
        data = _load_json_dict(self.ledger_file)
        studies = data.setdefault("studies", {})
        if not isinstance(studies, dict):
            studies = {}
            data["studies"] = studies
        entry = studies.setdefault(study, {"card": None, "reservations": [], "windows": []})
        wid = outcome.get("window_id")
        opened = bool(outcome.get("opened"))
        stopped_confirmed = bool(outcome.get("session_stopped_confirmed"))
        can_release_res = opened or stopped_confirmed
        if isinstance(entry.get("reservations"), list):
            if can_release_res:
                entry["reservations"] = [
                    r for r in entry["reservations"] if isinstance(r, dict) and r.get("window_id") != wid
                ]
        else:
            entry["reservations"] = []
        windows = entry.setdefault("windows", [])
        if not isinstance(windows, list):
            windows = []
            entry["windows"] = windows
        rec_item = {
            "window_id": wid,
            "session": outcome.get("session"),
            "card": outcome.get("card"),
            "card_class": outcome.get("card_class"),
            "shape": outcome.get("shape"),
            "status": outcome.get("status"),
            "opened": "unknown" if outcome.get("opened") == "unknown" else opened,
            "session_stopped_confirmed": stopped_confirmed,
            "opened_at": outcome.get("opened_at"),
            "closed_at": outcome.get("closed_at"),
            "spend_ccu": outcome.get("spend_ccu"),
        }
        updated = False
        if wid is not None:
            for idx, existing in enumerate(windows):
                if isinstance(existing, dict) and existing.get("window_id") == wid:
                    windows[idx] = rec_item
                    updated = True
                    break
        if not updated:
            windows.append(rec_item)
        opened_gpu = any(_window_locks_gpu(w) for w in windows)
        if outcome.get("card_class") == "gpu" and (opened or not can_release_res) and not entry.get("card"):
            entry["card"] = outcome.get("card")
        elif not entry["reservations"] and not opened_gpu:
            entry["card"] = None
        write_json_atomic(self.ledger_file, data)


def vm_card_check_py(spec: CardSpec, *, min_vram_mib: Optional[int] = None) -> str:
    """Return a self-contained stdlib Python snippet that captures host vCPUs/RAM and verifies GPU or TPU hardware."""
    vram_floor = int(spec.min_vram_mib if min_vram_mib is None else min_vram_mib)
    min_cc = list(spec.min_compute_cap)
    tokens = list(spec.name_tokens)
    accel_type = "cpu" if spec.cli_flag == "--cpu" else ("tpu" if spec.cli_flag == "--tpu" else "gpu")
    header = (
        "import glob, json, os, re, shutil, subprocess, sys\n"
        "from pathlib import Path\n"
        f"want_card = {spec.name!r}\n"
        f"accel_type = {accel_type!r}\n"
        f"tokens = {tokens!r}\n"
        "out_dir = Path(os.environ.get('CR_OUT_DIR') or '.')\n"
        "out_dir.mkdir(parents=True, exist_ok=True)\n"
        "vcpus = os.cpu_count()\n"
        "ram_gib = None\n"
        "try:\n"
        "    for _ln in Path('/proc/meminfo').read_text(encoding='utf-8', errors='replace').splitlines():\n"
        "        if _ln.startswith('MemTotal:'):\n"
        "            ram_gib = round(int(_ln.split()[1]) / (1024.0 * 1024.0), 2)\n"
        "            break\n"
        "except (OSError, ValueError):\n"
        "    pass\n"
        "if ram_gib is None and hasattr(os, 'sysconf'):\n"
        "    try:\n"
        "        _pages, _psize = os.sysconf('SC_PHYS_PAGES'), os.sysconf('SC_PAGE_SIZE')\n"
        "        if _pages > 0 and _psize > 0:\n"
        "            ram_gib = round((_pages * _psize) / (1024.0 ** 3), 2)\n"
        "    except (ValueError, OSError):\n"
        "        pass\n"
        "rec = {'requested_card': want_card, 'accelerator_type': accel_type, 'ok': False, 'reason': '', "
        "'vcpus': vcpus, 'ram_gib': ram_gib, 'gpu_name': None, 'vram_mib': None, 'compute_cap': None, "
        "'tpu_detected': None, 'tpu_chip': None, 'tpu_signals': []}\n"
        "def _write():\n"
        "    (out_dir / 'vm_card.json').write_text(json.dumps(rec, indent=2) + '\\n', encoding='utf-8')\n"
        "def _fail(msg):\n"
        "    rec['reason'] = msg\n"
        "    _write()\n"
        "    print('CR_CARD_MISMATCH: ' + msg, flush=True)\n"
        f"    raise SystemExit({CARD_CHECK_FAIL_RC})\n"
    )
    if accel_type == "cpu":
        return header + (
            "rec['ok'] = True\n"
            "_write()\n"
            "print(f'CR_CARD_OK: {want_card} (vcpus={vcpus}, ram_gib={ram_gib})', flush=True)\n"
        )
    if accel_type == "tpu":
        return header + (
            "signals = []\n"
            "chip_texts = []\n"
            "dev_dir = (os.environ.get('CR_TPU_DEV_DIR') or '/dev').strip() or '/dev'\n"
            "for _p in sorted(glob.glob(os.path.join(dev_dir, 'accel*'))):\n"
            "    signals.append('dev:' + os.path.basename(_p))\n"
            "for _p in sorted(glob.glob(os.path.join(dev_dir, 'vfio', '*'))):\n"
            "    if os.path.basename(_p).isdigit():\n"
            "        signals.append('vfio:' + os.path.basename(_p))\n"
            "for _ev in ('TPU_NAME', 'COLAB_TPU_ADDR', 'TPU_ACCELERATOR_TYPE'):\n"
            "    _v = (os.environ.get(_ev) or '').strip()\n"
            "    if _v:\n"
            "        signals.append('env:' + _ev)\n"
            "        if _ev == 'TPU_ACCELERATOR_TYPE':\n"
            "            chip_texts.append(_v)\n"
            "if (os.environ.get('PJRT_DEVICE') or '').strip().upper() == 'TPU':\n"
            "    signals.append('env:PJRT_DEVICE=TPU')\n"
            "_env_ti = (os.environ.get('CR_TPU_INFO') or '').strip()\n"
            "ti = _env_ti if (_env_ti and os.path.isabs(_env_ti) and os.path.exists(_env_ti)) else shutil.which(_env_ti or 'tpu-info')\n"
            "if ti:\n"
            "    try:\n"
            "        _tp = subprocess.run([ti], capture_output=True, text=True, timeout=15)\n"
            "        _out = (_tp.stdout or '').strip()\n"
            "        _low = _out.lower()\n"
            "        if _tp.returncode == 0 and _out and not any(k in _low for k in ('no tpu', '0 chips', 'tpu chips: 0', 'no devices', 'no accelerator')):\n"
            "            signals.append('tpu-info')\n"
            "            chip_texts.append(_out)\n"
            "    except (OSError, subprocess.SubprocessError):\n"
            "        pass\n"
            "if not signals and os.environ.get('CR_TPU_SKIP_JAX') != '1':\n"
            "    try:\n"
            "        import jax\n"
            "        _devs = jax.devices('tpu')\n"
            "        if _devs:\n"
            "            _dk = str(getattr(_devs[0], 'device_kind', 'tpu'))\n"
            "            signals.append(f'jax:{len(_devs)}:{_dk}')\n"
            "            chip_texts.append(_dk)\n"
            "    except Exception:\n"
            "        pass\n"
            "rec['tpu_signals'] = signals\n"
            "if not signals:\n"
            "    rec['tpu_detected'] = False\n"
            "    _fail(f'no live TPU device detected on VM for {want_card} (checked /dev/accel*, /dev/vfio/[0-9]*, TPU env, tpu-info, jax)')\n"
            "rec['tpu_detected'] = True\n"
            "_known = ('V2', 'V3', 'V4', 'V5E', 'V5LITEPOD', 'V5P', 'V6E', 'TRILLIUM')\n"
            "_corpus = ' '.join(chip_texts).upper()\n"
            "_matched = [g for g in _known if re.search(r'(?<![A-Z0-9])' + g + r'(?![A-Z])', _corpus)]\n"
            "if _matched:\n"
            "    rec['tpu_chip'] = ','.join(_matched)\n"
            "elif (os.environ.get('TPU_ACCELERATOR_TYPE') or '').strip():\n"
            "    rec['tpu_chip'] = os.environ['TPU_ACCELERATOR_TYPE'].strip()\n"
            "if _matched and tokens and not any(t.upper() in _matched for t in tokens):\n"
            "    _fail(f'expected TPU matching {tokens} for {want_card}, got {rec[\"tpu_chip\"]!r}')\n"
            "rec['ok'] = True\n"
            "_write()\n"
            "print(f'CR_CARD_OK: {want_card} -> tpu ({signals}, vcpus={vcpus}, ram_gib={ram_gib})', flush=True)\n"
        )
    return header + (
        f"min_vram = {vram_floor!r}\n"
        f"min_cc = tuple({min_cc!r})\n"
        "_env_smi = (os.environ.get('CR_NVIDIA_SMI') or '').strip()\n"
        "smi = _env_smi if (_env_smi and os.path.isabs(_env_smi) and os.path.exists(_env_smi)) else shutil.which(_env_smi or 'nvidia-smi')\n"
        "if not smi:\n"
        "    _fail('nvidia-smi not found on VM for requested GPU ' + want_card)\n"
        "proc = subprocess.run([smi, '--query-gpu=name,memory.total,compute_cap', '--format=csv,noheader,nounits'], "
        "capture_output=True, text=True)\n"
        "if proc.returncode != 0 or not proc.stdout.strip():\n"
        "    _fail('nvidia-smi failed: ' + (proc.stderr or proc.stdout).strip())\n"
        "first = proc.stdout.strip().splitlines()[0]\n"
        "parts = [p.strip() for p in first.split(',')]\n"
        "if len(parts) < 3:\n"
        "    _fail('unexpected nvidia-smi row: ' + first)\n"
        "name = parts[0]\n"
        "try:\n"
        "    vram = int(float(parts[1]))\n"
        "    cc_parts = parts[2].split('.')\n"
        "    cc = (int(cc_parts[0]), int(cc_parts[1]) if len(cc_parts) > 1 else 0)\n"
        "except ValueError:\n"
        "    _fail('unparseable nvidia-smi metrics: ' + first)\n"
        "rec['gpu_name'] = name\n"
        "rec['vram_mib'] = vram\n"
        "rec['compute_cap'] = parts[2]\n"
        "if tokens and not any(t.upper() in name.upper() for t in tokens):\n"
        "    _fail(f'expected GPU matching {tokens} for {want_card}, got {name!r}')\n"
        "if vram < min_vram:\n"
        "    _fail(f'VRAM {vram} MiB below minimum {min_vram} MiB for {want_card} ({name})')\n"
        "if cc < min_cc:\n"
        "    _fail(f'compute capability {parts[2]} below minimum {min_cc[0]}.{min_cc[1]} for {want_card}')\n"
        "rec['ok'] = True\n"
        "_write()\n"
        "print(f'CR_CARD_OK: {want_card} -> {name} ({vram} MiB, cc={parts[2]}, vcpus={vcpus}, ram_gib={ram_gib})', flush=True)\n"
    )


__all__ = [
    "CARDS",
    "CARD_CHECK_FAIL_RC",
    "CardSpec",
    "PLATFORM_FACTS_UPDATED",
    "StudyLedger",
    "TOTAL_SESSION_CEILING",
    "pool_key_for_card",
    "pool_key_for_session_row",
    "resolve_card",
    "shape_row_label",
    "validate_card_and_shape",
    "vm_card_check_py",
]
