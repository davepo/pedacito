# Releasing Pedacito

This is the checklist for cutting a Pedacito (`pdc`) release. It covers the
three-place version contract, the pre-flight gates, and the merge → tag →
single build/freeze → manual approval-gated exact-byte promotion sequence.

## Current release: v0.9.6 (prerelease)

| Item | State |
|---|---|
| Release branch | `v0.9.6-dev` (Prerelease: WP-9610–WP-9630 native/compatibility execution, strict billing, hosted economics, usage evidence, session cutover, supervision & scoped rescue, edit/budget/outbound hardening, completion verdicts, portability & pre-push CI, artifact integrity, strict grading confinement & bounded action telemetry; WP-9306 economy routing; WP-9309 partial G6c runner; WP-9319 release prep & Option 1A exact-byte promotion; post-freeze security & R05/I01/R03–R15 closeout fixes) |
| License | `AGPL-3.0-only` starting with v0.9.3. Preserve previous MIT releases and tags. |
| Version in the tree | `0.9.6` in `pyproject.toml` and `pedacito/__init__.py`, plus `PED_VERSION` in `pedacito/gui/static/sw.js` (bump all three together in this release; see step 2) |
| CHANGELOG | `## v0.9.6 — 2026-12-20 (Prerelease)` covers all v0.9.6 work packages and the deferred/blocked qualification items |
| Merged to `main`, tagged, built for upload, or published | No. Each of these happens only after the release is approved (steps 1, 5, 6 and 9 below) |
| Previous published release | `v0.9.5` prerelease (merged to `main`, tagged, and published to GitHub Releases & PyPI); its history lives in `CHANGELOG.md` |

Check PyPI and `git tag --list` before quoting what is published. This file
does not track the live state of either.

## The version lives in three places

The version is duplicated today, and the copies **must be bumped together
in the same commit**:

1. `pyproject.toml` — `[project] version`
2. `pedacito/__init__.py` — `__version__`
3. `pedacito/gui/static/sw.js` — `PED_VERSION` (the offline-shell service
   worker cache name; a stale value would serve users the old PWA shell)

`tests/test_release_hygiene.py` is the drift guard for the first two: it
parses both values, fails if they differ, and fails if `CHANGELOG.md` has no
`## v<version>` heading for that version.
`tests/test_wp9319_release_version.py` pins the `sw.js` `PED_VERSION` to
`__version__` (the same constant is also pinned by
`tests/test_gui_views_v082.py` and `tests/test_wp9022a_gui_modularization.py`).
`tests/test_v080_release_hygiene.py` and `tests/test_wp9023_release_gate.py`
pin the historical release contracts, so they must stay green as well. Run
them before every release commit.

## Release checklist

### 1. Confirm the release is approved

Do not merge, tag, build for upload or publish until the release is explicitly
approved. Until then, keep landing work on the release branch.

### 2. Bump the version in all three places

```bash
# Edit all three, in one commit:
#   pyproject.toml              -> [project] version = "X.Y.Z"
#   pedacito/__init__.py        -> __version__ = "X.Y.Z"
#   pedacito/gui/static/sw.js   -> const PED_VERSION = 'X.Y.Z';
git diff -- pyproject.toml pedacito/__init__.py pedacito/gui/static/sw.js
```

Do not hand-edit a built artifact. The build reads `pyproject.toml`; the
runtime `pdc --version` and the update checker read `__version__`; the
offline PWA shell cache name reads `PED_VERSION` from
`pedacito/gui/static/sw.js`.

### 3. Run the gates

```bash
python -m ruff check pedacito/ tests/
python scripts/quality_gate.py --all
python scripts/dogfood_smoke.py --all
python -m pytest -q tests/test_release_hygiene.py tests/test_v080_release_hygiene.py \
  tests/test_wp9023_release_gate.py tests/test_i18n_and_docs_integrity.py \
  tests/test_doc_sync.py tests/test_how.py tests/test_packaging_spdx_v042.py \
  tests/test_wp9308_layout_tui.py tests/test_v093_layout_overlaps.py
python -m pytest -q
```

All gates must pass. `scripts/quality_gate.py --all` runs the dead-code,
performance-budget, prompt-bloat and lazy-import checks; `--multiplier` scales
its timing budget on a slow machine. `scripts/dogfood_smoke.py --all` executes
the black-box journeys offline (add `--require-browser` when the GUI tier must
be covered, and `--json` for a machine-readable report). The full pytest suite
takes several minutes and is the final release gate. Run the drift guards alone
while iterating:

```bash
python -m pytest -q tests/test_release_hygiene.py tests/test_v080_release_hygiene.py
```

The i18n and docs guards check that every `Config` field is documented in
`docs/CONFIG.md` and `docs/es/CONFIG.md`, that every EN/ES mirror pair links to
each other, that every link and anchor resolves, and that `pedacito how` covers
each CLI subcommand, flag and GUI surface in both languages.

### 3b. Local pre-push checks and release rehearsal (WP-9622)

`scripts/pre_push_check.py` is the shared local engine (opt-in, per repository)
that catches CI failures before a push and rehearses the release merge. It is
documented in EN/ES: `docs/PRE_PUSH_CHECKS.md` and
`docs/es/PRE_PUSH_CHECKS.md`.

```bash
# Verify the isolation boundary (canary, denied network, control, credential scrub).
python scripts/pre_push_check.py selftest
# Detect workflow drift against the reviewed inventory.
python scripts/pre_push_check.py inventory
# Rehearse the intended merge before pushing it (plan first, then run).
python scripts/pre_push_check.py rehearse --merge-sha <merge-sha> --plan-only
python scripts/pre_push_check.py rehearse --merge-sha <merge-sha>
```

Rules that bind the release:

* The rehearsal runs on the intended local merge commit, before `git push
  origin main`. A missing required local prerequisite blocks the rehearsal;
  the full GitHub matrix and `pip-audit` are remote-only and stay pending.
* The release procedure requires this evidence even when the optional
  `pre-push` hook is absent or bypassed (`--no-verify`). The engine never
  installs hooks; the opt-in setup is in the EN/ES guide.
* Rehearsal evidence must match the exact merge SHA that is pushed and tagged;
  reuse only successful, deterministically matching results, never stale or
  mismatched ones.

### 4. Update CHANGELOG.md

Add a heading for the exact version, in the existing style:

```markdown
## vX.Y.Z — YYYY-MM-DD
```

Then list the notable changes below it. The drift-guard test fails when this
heading is missing, so this is not optional paperwork. Commit the version bump
and changelog together. Once approved, replace the prerelease heading with the
actual release date, remove the prerelease marker and update the status table
above. Keep the license change prominent in the release notes.

### 5. Merge the release branch into `main`

CI (`.github/workflows/ci.yml`) runs on pushes to `main`, `v*-dev` and
`release/*` branches and on pull requests. It does not run on arbitrary topic
branches, so the release merge must still be validated by the full CI matrix
before tagging.

```bash
git fetch origin
git status                     # must be clean
git switch main
git pull --ff-only origin main
git merge --no-ff <release-branch>
git push origin main
```

Wait for the CI matrix (Linux 3.11–3.14, Windows and macOS on 3.12) to pass,
then record the exact merge commit `C` that CI validated. The release tag,
CHANGELOG heading, `pyproject.toml` version, `pedacito/__init__.py`
`__version__` and `pedacito/gui/static/sw.js` `PED_VERSION` must all agree on
the canonical PEP 440 version (for example `v0.9.6` ↔ `0.9.6` or
`v0.9.6rc1` ↔ `0.9.6rc1`; never `v0.9.6-rc1`).

### 6. Tag the release

Tag exactly commit `C` that CI validated on `main`:

```bash
git switch main
git pull --ff-only origin main
git rev-parse main             # must equal C
git tag -a vX.Y.Z -m "pedacito vX.Y.Z" C
git push origin vX.Y.Z
```

Check `git tag --list` first and never move an existing tag. The tag push
triggers the Release workflow **build job only** (validate tag/version,
single build with `SOURCE_DATE_EPOCH`, isolated-wheel SBOMs, Sigstore/SLSA
signing, integrity manifest, bundle upload). A tag push never publishes to
PyPI or GitHub Releases.

### 7. Build once, freeze the prebuilt bundle, and record its manifest

Build the exact release bytes **once** from a clean disposable export of
commit `C` (never mutate tracked files such as `README.md`, and never rebuild
during publication). Pin the build environment and use the commit timestamp:

```bash
# Disposable export of exact commit C (outside the checkout).
rm -rf /tmp/pedacito-release-C && mkdir -p /tmp/pedacito-release-C
git archive C | tar -x -C /tmp/pedacito-release-C
cd /tmp/pedacito-release-C
export SOURCE_DATE_EPOCH="$(git -C <repo> show -s --format=%ct C)"
export PYTHONHASHSEED=0 TZ=UTC
rm -rf dist build
python -m pip install --upgrade build twine
python -m build
python -m twine check dist/*
ls -l dist/
```

`dist/` must contain exactly the new version in both forms:

- `pedacito-X.Y.Z.tar.gz` (sdist)
- `pedacito-X.Y.Z-py3-none-any.whl` (wheel)

The Release workflow's tag-push build job produces the same verified bundle
artifact (`release-bundle-vX.Y.Z`) with no `README.md` rewrite and with
SBOMs generated from an isolated venv containing that exact wheel. Freeze the
integrity manifest with the trusted validator from `main` (the validator
rejects non-canonical tags, non-PEP 440 versions and wheel/sdist metadata
mismatches):

```bash
python <repo>/scripts/evidence_validator.py manifest record \
  --dist dist \
  --commit C \
  --release vX.Y.Z \
  --immutable \
  --storage-uri "<immutable-bundle-uri>" \
  --out dist/artifact-manifest.json
python <repo>/scripts/evidence_validator.py manifest verify \
  --manifest dist/artifact-manifest.json \
  --dist dist
python <repo>/scripts/ci_preflight.py wheel --root . --dist dist
```

`manifest verify` checks every artifact's SHA-256 and size, the wheel
`METADATA` version, and independently extracts the sdist to verify its
`PKG-INFO` version. Record the exact `wheel_sha256` and `sdist_sha256` in the
owner-approved qualification plan and run G6a/G6c/G6d/G6e against that exact
wheel. Any byte change requires fresh qualification; a regenerated
self-consistent manifest is not accepted as a replacement.

### 8. Validate the prebuilt bundle before promotion

Confirm the wheel bundles the package data it needs (the locales, the GUI
assets, the `how` JSON data, the architecture library and the runtime
modules), and check the license expression, license files and third-party
notices in both the wheel and sdist:

```bash
python -m zipfile -l dist/pedacito-X.Y.Z-py3-none-any.whl | grep -E \
  "locales/(en|es)\.json|gui/static/(app\.js|views/)|data/how/|arch_library\.json|interleaved\.py|session_store\.py|sqlite_store\.py|grounding_gate\.py|rlm_exec\.py|evolve\.py|personas/packs\.py|secrets_store\.py"
unzip -p dist/*.whl '*/METADATA' | grep '^License-Expression: AGPL-3.0-only'
python -m zipfile -l dist/*.whl | grep -E 'dist-info/licenses/(LICENSE|THIRD_PARTY_NOTICES)'
tar -tzf dist/*.tar.gz | grep -E '/(LICENSE|THIRD_PARTY_NOTICES)$'
python -m twine check dist/*
```

Both distributions must report `PASSED`, and `manifest verify` must report
`PASS` for the exact bundle. A failure stops the release: fix the source and
requalify; never upload an unchecked artifact.

### 9. Promote the exact bytes (manual approval-gated workflow)

Publication is performed by `.github/workflows/release.yml` through a manual
`workflow_dispatch` with owner-supplied expected commit and digests. Never
run a local `twine upload` or publish manually: PyPI publication uses OIDC
trusted publishing and the `release-publication` GitHub Actions environment
(configured by the owner with required reviewers). Trigger only after the
owner approval gate is confirmed:

```bash
gh workflow run release.yml --ref main \
  -f promote_tag=vX.Y.Z \
  -f expected_commit=C \
  -f expected_wheel_sha256=<wheel_sha256> \
  -f expected_sdist_sha256=<sdist_sha256> \
  -f build_run_id=<tag-build-run-id> \
  -f approve_publication=approve
```

The publish job fails closed before any upload on any mismatch: the tag must
resolve to `expected_commit`; `ci.yml` must have succeeded on that exact
commit; the explicit build run must be the successful tag-push Release run
carrying `release-bundle-vX.Y.Z`; the manifest must bind the tag, commit and
canonical PEP 440 version; actual wheel/sdist bytes and manifest digests must
equal the owner-approved expected SHA-256 values; and
`evidence_validator.py manifest verify` must pass. It then publishes only the
manifest-listed wheel and sdist to PyPI with `skip-existing: false`, and
creates the GitHub Release from the tagged commit's `CHANGELOG.md` section
without overwriting an existing release (`--clobber` is forbidden). Never
move or retag an existing release.

### 10. Verify `pdc update` and post-publication hashes

Verify the upgrade path from the last published version in a clean venv, not
the checkout's editable environment:

```bash
# Real prior-version install (clean venv).
python -m venv /tmp/pdc-prior
source /tmp/pdc-prior/bin/activate          # Windows: /tmp/pdc-prior\Scripts\activate
python -m pip install --upgrade pip
python -m pip install "pedacito==<last-published>"
pdc --version                               # <last-published>

# Upgrade it the way a user would, then check the new command.
python -m pip install --upgrade pedacito
pdc --version                               # X.Y.Z
XDG_CONFIG_HOME=/tmp/pdc-prior-config pdc update
# Expected: installed X.Y.Z, latest X.Y.Z, "You are up to date"
```

Confirm PyPI itself serves the new version, then record the published hashes
from PyPI/GitHub Release and verify them against the frozen manifest:

```bash
python - <<'PY'
import json, urllib.request
info = json.load(urllib.request.urlopen("https://pypi.org/pypi/pedacito/json"))["info"]
print(info["version"])
PY
cat > published.json <<'JSON'
{"wheel": "<published-wheel-sha256>", "sdist": "<published-sdist-sha256>"}
JSON
python scripts/evidence_validator.py manifest verify \
  --manifest <bundle>/artifact-manifest.json \
  --dist <bundle>/dist \
  --published published.json
```

`manifest verify --published` must report `PASS`; any hash mismatch is a
release incident, not a retry to ignore. The update-available branch (an
older install being told a newer version exists) needs a prior release that
already contains `pdc update`. A fresh `XDG_CONFIG_HOME` avoids the 24-hour
`update_check.json` cache when testing.

### 11. Finish the release

- Confirm the GitHub Release created by the approved workflow for the tag
  contains the manifest-listed wheel, sdist, SBOMs, signatures and
  `artifact-manifest.json`, and that its notes match the tagged commit's
  `CHANGELOG.md` section. Never manually re-upload assets or use `--clobber`.
- Confirm `pip install pedacito` and `pdc --version` in a fresh venv resolve to
  the new version.
- If the docs name the new version as the PyPI install (the `Quick install from
  PyPI` line in `docs/INSTALLATION.md` and `docs/es/INSTALLATION.md`), re-check
  that wording after the upload.
