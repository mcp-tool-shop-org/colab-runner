# colab-runner: how it works

Mapped at 2026-12-29 from commit 55883ac by Atlas 1.28.0.

## What this is

4 parts, mostly Python (57 files), Astro (3), JavaScript (3), shell (3), CSS (2) and TypeScript (2). Work enters through 4 doors; the busiest is CI, which reaches 3 parts. It deploys a site to GitHub Pages.

## What changed since 2026-12-11 (20a3690)

- site/ is now read by tests/test_site_a11y.py.
- site/astro.config.mjs is now read by tests/test_site_a11y.py.
- site/package.json is now read by tests/test_site_a11y.py.
- And 5 more new writers and readers of places.
- site/src/components/MarkdownContent.astro is new and belongs to no part, so atlas check fails on it against the previous map.
- site/src/components/Search.astro is new and belongs to no part, so atlas check fails on it against the previous map.
- 3 files added and 12 changed content, across 3 parts.

## What comes in

1. **CI.** On a pull request to main; on a push to main touching 12 paths; or by hand. Runs scripts/check-audit-allowlist.mjs, scripts/check-audit-allowlist.test.mjs, scripts/ci_install_locked.sh and 31 more; checks colab_runner/, examples/ and fuzz/.
2. **Deploy site to GitHub Pages.** On a push to main touching 2 paths; or by hand. Runs site/astro.config.mjs and site/src/.
3. **OpenSSF Scorecard.** On a `branch_protection_rule` event; on a schedule (`37 14 * * 5`), Friday at 14:37 UTC; or by hand. Runs no file this map can see.
4. **colab_runner** (the package's entry, not published from here). Loads colab_runner/__init__.py.

## What happens through CI

1. The workflow runs verify.sh in the repository root, scripts/check-audit-allowlist.mjs, scripts/check-audit-allowlist.test.mjs, scripts/ci_install_locked.sh, tests/ in tests, and 3 files in 2 more places; it checks colab_runner/ in colab_runner, examples/ and fuzz/.
2. It writes to site/audit-report.json, which is not tracked.
3. It uploads coverage to Codecov.

## Who reads the results

CI writes only to site/audit-report.json, which is not tracked.

## The other doors

**Deploy site to GitHub Pages** runs site/astro.config.mjs and site/src/, and deploys the site on main.

**OpenSSF Scorecard** runs no file this map can see and uploads a SARIF report to code scanning.

**colab_runner** (the package's entry, not published from here) loads colab_runner/__init__.py.

## What breaks what

- **colab_runner** is imported only from tests, by 1 part (tests), and sits on the path of 2 doors.

## What tends to change together

- **colab_runner/colab_cli.py** and **colab_runner/runner.py** changed together in 10 of 14 commits, inside the colab_runner part.
- **colab_runner/cards.py** and **tests/test_cards_and_manifest.py** changed together in 5 of 8 commits, and the tests part imports the colab_runner part.
- **colab_runner/colab_cli.py** and **tests/test_tokens.py** changed together in 6 of 10 commits, and the tests part imports the colab_runner part.
- **colab_runner/launcher.py** and **colab_runner/manifest.py** changed together in 6 of 10 commits, inside the colab_runner part.
- **tests/test_cards_and_manifest.py** and **tests/test_launcher.py** changed together in 5 of 9 commits, inside the tests part.

1 file changed together with its own test, as expected.

Confidence is low: fewer than 25 source files reach 10 revisions in the window.

Window: 180 days; a pair counts from 3 shared commits, since 6 source files reach 10 revisions; the floor rises to 10 when 25 do.

## What no test touches

Every code part is imported by at least one test.

## Written but never read

No place this map can see is written, so none goes unread.

## Helpers that look duplicated

No two parts export a helper that looks alike.

## Generated, never hand-edited

Nothing in this repository writes to a tracked place this map can see.

## Hand-authored

People write .github/ and the repository root; 7 writes with paths built at run time may land here.

## Where to start

CI runs no code this map can follow; it only checks code, so there is no path of files to read in order.

## What this map cannot see

- 1 import could not be resolved: `tests/test_fuzz_corpus.py` imports a path built at run time.
- 7 writes and 17 reads use paths built at run time and are not named here.
- 3 writes go to places this repository does not track, so they are not listed as generated.
- 17 writes and 21 reads go to a path their caller passes, not to this repository.
- 1 write goes to a temporary directory or a path its caller passes, not to this repository.
- 54 files belong to no part: docs/reference.md, examples/l4_perturbation_hardening/README.md, examples/l4_perturbation_hardening/colab-window.toml and 51 more.
- Statistics confidence is low: fewer than 25 source files reach 10 revisions in the window.

Regenerate with `npx --yes @dogfood-lab/atlas map`.
