# Contributing to colab-runner

Thank you for contributing to `colab-runner`.

## Prerequisites

- Linux or WSL (native Windows is refused at launch with `PLATFORM_UNSUPPORTED`)
- Python 3.11 or later
- Node.js 22+ (for `site/` Astro build, audit allowlist checks, and `atlas` checks)

## Development Setup

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
```

Or with `uv`:

```bash
uv venv --seed --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"
```

## Running Offline Tests and Checks

All unit tests run completely offline without invoking a live Colab VM or spending compute units:

```bash
bash verify.sh
```

`verify.sh` runs:
1. `python -m ruff check --select F,E9,B .`
2. `python -W error -m unittest discover -s tests`
3. `python -m colab_runner --version`

To check coverage (CI enforces a 90% floor):

```bash
python -m coverage run --source=colab_runner -m unittest discover -s tests
python -m coverage report --fail-under=90
```

To run the site and allowlist checks:

```bash
node --test scripts/check-audit-allowlist.test.mjs
cd site && npm ci && npm run build
```

## Code Conventions

- Keep functions focused, typed, and documented with concise docstrings.
- Never edit `colab_runner/window_lib/launch_guards.py` directly; it is vendored byte-for-byte (see `colab_runner/window_lib/PROVENANCE.md` and enforced by `tests/test_window_lib.py`).
- Register any new refusal/error code in `colab_runner/errors.py` (`CODES`) with a one-line `hint` and `retryable` flag (`tests/test_errors.py` enforces source-to-table parity).
- Never commit secrets, tokens, personal names, or local home-directory paths. Use synthetic runtime-generated tokens in tests.
- Never open live Colab sessions (`colab new` / `colab up`) inside automated tests.

## Pull Requests

1. Create a feature or fix branch from `main`.
2. Ensure `bash verify.sh` passes with zero warnings or errors and coverage stays at or above 90%.
3. If repository structure or file hashes change, regenerate `atlas/` (`npx --yes @dogfood-lab/atlas@1.28.0 map`) and verify `npx --yes @dogfood-lab/atlas@1.28.0 check`.
4. Open a pull request against `main` describing the change and how it was verified.

## Security Issues

Do not open a public issue for security vulnerabilities. See [SECURITY.md](SECURITY.md) for private reporting channels and response SLAs.
