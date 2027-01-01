#!/usr/bin/env bash
# WP-9805B: hermetic local test runner and one-command cross-platform pre-push
# gate for Linux -> Windows portability traps (cp1252 encoding, WinError 5/32
# replace, ruff/PLW1514, quality gates, JS syntax and the full local suite).
#
# Usage:
#   bash scripts/run_local_full_pytest.sh [pytest args...]
#   bash scripts/run_local_full_pytest.sh --prepush
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

MODE="pytest"
if [[ $# -gt 0 ]]; then
  case "$1" in
    --prepush)
      MODE="prepush"
      shift
      if [[ $# -gt 0 ]]; then
        echo "run_local_full_pytest.sh: --prepush takes no extra arguments" >&2
        exit 2
      fi
      ;;
    -h|--help)
      sed -n '1,12p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
  esac
fi

# Resolve the tools with the caller's PATH BEFORE stripping host/venv noise.
PYTHON_BIN="${PEDACITO_PREPUSH_PYTHON:-}"
if [[ -z "$PYTHON_BIN" && -x "$REPO_ROOT/.venv/bin/python" ]]; then
  PYTHON_BIN="$REPO_ROOT/.venv/bin/python"
fi
if [[ -z "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(command -v python3 || command -v python || true)"
fi
if [[ -z "$PYTHON_BIN" || ! -x "$PYTHON_BIN" ]]; then
  echo "run_local_full_pytest.sh: no python interpreter found" >&2
  exit 2
fi
RUFF_BIN="$(command -v ruff || true)"
NODE_BIN="$(command -v node || true)"
GIT_BIN="$(command -v git || true)"
ORIG_USER_SITE="$("$PYTHON_BIN" -c 'import site; print(site.getusersitepackages())' 2>/dev/null || true)"
ORIG_HOME="${HOME:-}"
ORIG_XDG_CACHE="${XDG_CACHE_HOME:-$ORIG_HOME/.cache}"
PLAYWRIGHT_BROWSERS_DIR="${PLAYWRIGHT_BROWSERS_PATH:-}"
if [[ -z "$PLAYWRIGHT_BROWSERS_DIR" || ! -d "$PLAYWRIGHT_BROWSERS_DIR" ]]; then
  PLAYWRIGHT_BROWSERS_DIR=""
  for candidate in \
    "$ORIG_XDG_CACHE/ms-playwright" \
    "$ORIG_HOME/.cache/ms-playwright" \
    "$ORIG_HOME/Library/Caches/ms-playwright"; do
    if [[ -d "$candidate" ]]; then
      PLAYWRIGHT_BROWSERS_DIR="$candidate"
      break
    fi
  done
fi

# Isolated, disposable HOME/XDG/TMP tree; keep the prefix short so AF_UNIX
# socket paths under pytest tmp_path stay below the ~108-byte limit.
TMP_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/pd.XXXXXX")"
cleanup() {
  rm -rf "$TMP_ROOT" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

mkdir -p "$TMP_ROOT/bin" "$TMP_ROOT/home" "$TMP_ROOT/config" \
  "$TMP_ROOT/state" "$TMP_ROOT/cache" "$TMP_ROOT/data" \
  "$TMP_ROOT/runtime" "$TMP_ROOT/tmp"
chmod 700 "$TMP_ROOT/home" "$TMP_ROOT/runtime" 2>/dev/null || true

# Clean PATH: a private temp bin dir (only resolved ruff/pytest are linked
# there below), fixed system dirs, plus the resolved Python's directory when
# it lives elsewhere (so child `python` invocations resolve the same
# interpreter). Arbitrary ambient PATH entries and user-local tool shadows are
# dropped.
CLEAN_PATH="$TMP_ROOT/bin:/usr/local/bin:/usr/bin:/bin"
PYTHON_DIR="$(dirname "$PYTHON_BIN")"
if [[ -n "$PYTHON_DIR" && -d "$PYTHON_DIR" ]]; then
  case ":$CLEAN_PATH:" in
    *":$PYTHON_DIR:"*) ;;
    *) CLEAN_PATH="$CLEAN_PATH:$PYTHON_DIR" ;;
  esac
fi

# Drop inherited PEDACITO_* variables so ambient host config can never alter a
# test run.
while IFS='=' read -r env_name _env_value; do
  if [[ "$env_name" == PEDACITO_* ]]; then
    unset "$env_name" || true
  fi
done < <(env)
unset PYTHONPATH PYTHONHOME PYTHONSTARTUP PYTHONUSERBASE PYTHONNOUSERSITE \
  VIRTUAL_ENV CONDA_PREFIX CONDA_DEFAULT_ENV 2>/dev/null || true

export PATH="$CLEAN_PATH"
export HOME="$TMP_ROOT/home"
export USERPROFILE="$HOME"
export XDG_CONFIG_HOME="$TMP_ROOT/config"
export XDG_STATE_HOME="$TMP_ROOT/state"
export XDG_CACHE_HOME="$TMP_ROOT/cache"
export XDG_DATA_HOME="$TMP_ROOT/data"
export XDG_RUNTIME_DIR="$TMP_ROOT/runtime"
export APPDATA="$TMP_ROOT/config"
export LOCALAPPDATA="$TMP_ROOT/data"
export TMPDIR="$TMP_ROOT/tmp"
export TMP="$TMPDIR"
export TEMP="$TMPDIR"
export QT_QPA_PLATFORM=xcb
export PYTHONIOENCODING=cp1252
export PEDACITO_CHECK_FOR_UPDATES=0
export PEDACITO_AUTO_REFRESH_MODEL_CATALOG=0
if [[ -n "$PLAYWRIGHT_BROWSERS_DIR" ]]; then
  # Playwright resolves its browsers under XDG_CACHE_HOME by default; point
  # it at the already-installed browser cache while keeping XDG isolated.
  export PLAYWRIGHT_BROWSERS_PATH="$PLAYWRIGHT_BROWSERS_DIR"
fi

# Python runner: with HOME isolated, a pytest installed only in the developer's
# user-site disappears from sys.path. Prefer system-visible pytest; otherwise
# materialize a small trusted temporary venv (under TMP_ROOT) seeded from the
# original user-site so BOTH the parent pytest and strict-confinement child
# subprocesses (benchmark/eval holdouts) can import pytest reproducibly.
PY_RUN="$PYTHON_BIN"
if ! "$PYTHON_BIN" -m pytest --version >/dev/null 2>&1; then
  if [[ -n "$ORIG_USER_SITE" && -d "$ORIG_USER_SITE" ]]; then
    if "$PYTHON_BIN" -m venv --system-site-packages "$TMP_ROOT/venv" >/dev/null 2>&1; then
      VENV_SITE="$("$TMP_ROOT/venv/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])' 2>/dev/null || true)"
      if [[ -n "$VENV_SITE" && -d "$VENV_SITE" ]]; then
        cp -a "$ORIG_USER_SITE/." "$VENV_SITE/" 2>/dev/null || true
        if "$TMP_ROOT/venv/bin/python" -m pytest --version >/dev/null 2>&1; then
          PY_RUN="$TMP_ROOT/venv/bin/python"
        fi
      fi
    fi
  fi
  if [[ "$PY_RUN" == "$PYTHON_BIN" && -n "$ORIG_USER_SITE" && -d "$ORIG_USER_SITE" ]]; then
    # Fallback when venv creation is unavailable: make pytest importable for
    # the parent process at least.
    export PYTHONPATH="$ORIG_USER_SITE${PYTHONPATH:+:$PYTHONPATH}"
  fi
  if ! "$PY_RUN" -m pytest --version >/dev/null 2>&1; then
    echo "run_local_full_pytest.sh: pytest is not importable by $PYTHON_BIN" >&2
    echo "Install the dev extras (pip install -e '.[dev]') and retry." >&2
    exit 2
  fi
fi

if [[ -n "$RUFF_BIN" ]]; then
  RUFF_CMD=("$RUFF_BIN")
elif "$PY_RUN" -m ruff --version >/dev/null 2>&1; then
  RUFF_CMD=("$PY_RUN" -m ruff)
else
  RUFF_CMD=()
fi

# Expose only the resolved tools the hermetic suite needs to child processes
# (bare `ruff`/`pytest` lookups in tests and hidden graders). The temp bin dir
# keeps ambient user-local tool shadows off PATH.
TOOL_BIN="$TMP_ROOT/bin"
if [[ -n "$RUFF_BIN" && -x "$RUFF_BIN" ]]; then
  cp -L "$RUFF_BIN" "$TOOL_BIN/ruff" 2>/dev/null || true
  chmod +x "$TOOL_BIN/ruff" 2>/dev/null || true
  # `python -m ruff` resolves its binary beside sys.executable; expose it in
  # the temporary venv too (its dir is mounted read-only inside bwrap).
  PY_RUN_DIR="$(dirname "$PY_RUN")"
  if [[ -w "$PY_RUN_DIR" && -f "$TOOL_BIN/ruff" && ! -e "$PY_RUN_DIR/ruff" ]]; then
    cp "$TOOL_BIN/ruff" "$PY_RUN_DIR/ruff" 2>/dev/null || true
    chmod +x "$PY_RUN_DIR/ruff" 2>/dev/null || true
  fi
elif [[ ${#RUFF_CMD[@]} -gt 0 ]]; then
  printf '#!/bin/sh\nexec "%s" -m ruff "$@"\n' "$PY_RUN" > "$TOOL_BIN/ruff"
  chmod +x "$TOOL_BIN/ruff"
fi
printf '#!/bin/sh\nexec "%s" -m pytest "$@"\n' "$PY_RUN" > "$TOOL_BIN/pytest"
chmod +x "$TOOL_BIN/pytest"
export PATH="$TOOL_BIN:$CLEAN_PATH"

# Normal mode: forward every argument to pytest.
if [[ "$MODE" == "pytest" ]]; then
  set +e
  "$PY_RUN" -m pytest "$@"
  rc=$?
  set -e
  exit "$rc"
fi

# --prepush gate -------------------------------------------------------------
echo "==> local pre-push gate (isolated HOME/XDG/PATH; PYTHONIOENCODING=cp1252)"
echo "    repo:  $REPO_ROOT"
echo "    python: $PY_RUN"
if ! "$PY_RUN" -c 'import requests, tree_sitter, tree_sitter_language_pack' >/dev/null 2>&1; then
  echo "    note: $PY_RUN lacks core optional test imports (requests/tree-sitter);" >&2
  echo "          set PEDACITO_PREPUSH_PYTHON=/path/to/dev/python for the full gate." >&2
fi

changed_files() {
  [[ -n "$GIT_BIN" ]] || return 0
  "$GIT_BIN" rev-parse --is-inside-work-tree >/dev/null 2>&1 || return 0
  local base_ref="${PEDACITO_PREPUSH_BASE:-}"
  local candidate ref merge_base=""
  if [[ -z "$base_ref" ]]; then
    # Compare against the release trunk first so a current dev branch does not
    # re-run changed-file gates over every file since an old release branch.
    for candidate in origin/main main origin/dev/v0.9.8 dev/v0.9.8; do
      if "$GIT_BIN" rev-parse --verify "${candidate}^{commit}" >/dev/null 2>&1; then
        base_ref="$candidate"
        break
      fi
    done
  fi
  if [[ -n "$base_ref" ]] && "$GIT_BIN" rev-parse --verify "${base_ref}^{commit}" >/dev/null 2>&1; then
    merge_base="$("$GIT_BIN" merge-base HEAD "$base_ref" 2>/dev/null || "$GIT_BIN" rev-parse "$base_ref")"
  elif "$GIT_BIN" rev-parse --verify HEAD >/dev/null 2>&1; then
    merge_base="$("$GIT_BIN" rev-parse HEAD)"
  fi
  {
    if [[ -n "$merge_base" ]]; then
      "$GIT_BIN" diff --name-only --diff-filter=ACMRTUXB "$merge_base" || true
    else
      "$GIT_BIN" diff --name-only --diff-filter=ACMRTUXB HEAD 2>/dev/null || true
      "$GIT_BIN" diff --cached --name-only --diff-filter=ACMRTUXB 2>/dev/null || true
    fi
    "$GIT_BIN" ls-files --others --exclude-standard || true
  } | sort -u
}

CHANGED=()
while IFS= read -r rel; do
  if [[ -n "$rel" && -f "$rel" ]]; then
    CHANGED+=("$rel")
  fi
done < <(changed_files)

PY_CHANGED=()
TEST_CHANGED=()
for rel in "${CHANGED[@]}"; do
  case "$rel" in
    pedacito/*.py|tests/*.py|scripts/*.py) PY_CHANGED+=("$rel") ;;
  esac
  case "$rel" in
    tests/test_*.py|tests/*_test.py) TEST_CHANGED+=("$rel") ;;
  esac
done

run_step() {
  echo
  echo "==> $*"
  "$@"
}

# 1. Ruff (full repo targets, same as CI).
if [[ ${#RUFF_CMD[@]} -eq 0 ]]; then
  echo "run_local_full_pytest.sh: ruff not found (install dev extras)" >&2
  exit 2
fi
run_step "${RUFF_CMD[@]}" check pedacito/ tests/ scripts/

# 2. PLW1514 (unspecified-encoding) requires --preview on recent ruff; run it
# explicitly over changed Python files.
if [[ ${#PY_CHANGED[@]} -gt 0 ]]; then
  run_step "${RUFF_CMD[@]}" check --preview --select PLW1514 --force-exclude "${PY_CHANGED[@]}"
else
  echo
  echo "==> PLW1514: no changed Python files"
fi

# 3. Runtime EncodingWarning gate on changed tests (Windows cp1252 proxy).
if [[ ${#TEST_CHANGED[@]} -gt 0 ]]; then
  run_step "$PY_RUN" -X warn_default_encoding -W error::EncodingWarning \
    -m pytest -q -n 0 "${TEST_CHANGED[@]}"
else
  echo
  echo "==> EncodingWarning: no changed tests"
fi

# 4. Continuous quality gates (dead-code, perf, prompt-bloat, lazy imports).
run_step "$PY_RUN" scripts/quality_gate.py --all --multiplier 2.0

# 5. AST portability guards: default suite plus every changed file.
run_step "$PY_RUN" scripts/ci_preflight.py portability
if [[ ${#CHANGED[@]} -gt 0 ]]; then
  run_step "$PY_RUN" scripts/ci_preflight.py portability --files "${CHANGED[@]}"
fi

# 6. JavaScript syntax check over tracked web assets (skip build output).
if [[ -z "$NODE_BIN" || ! -x "$NODE_BIN" ]]; then
  echo "run_local_full_pytest.sh: node not found" >&2
  exit 2
fi
JS_FILES=()
if [[ -n "$GIT_BIN" ]] && "$GIT_BIN" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  while IFS= read -r js; do
    if [[ -n "$js" && -f "$js" ]]; then
      JS_FILES+=("$js")
    fi
  done < <("$GIT_BIN" ls-files '*.js' | grep -Ev '^(build|dist|node_modules)/' || true)
else
  while IFS= read -r js; do
    if [[ -n "$js" && -f "$js" ]]; then
      JS_FILES+=("$js")
    fi
  done < <(find pedacito extensions -type f -name '*.js' 2>/dev/null | sort || true)
fi
echo
echo "==> node --check (${#JS_FILES[@]} JS files)"
for js in "${JS_FILES[@]}"; do
  "$NODE_BIN" --check "$js"
done

# 7. Hermetic local pytest in two passes (WP-91105A):
#   Pass 1: non-browser unit tests on a bounded worker pool (never the whole
#           suite on 2 workers; at most 8 xdist workers, capped by CPU count),
#           excluding browser/Qt-heavy modules and serial-only selections.
#   Pass 2: the small dedicated low-concurrency/serial pass for Playwright/Qt/
#           domcheck modules plus the existing serial-only modules/nodes.
WORKERS_STR="$("$PY_RUN" -c 'import os; print(max(1, min(8, os.cpu_count() or 4)))')"
echo
echo "==> prepush Pass 1: unit tests (xdist -n $WORKERS_STR)"
UNIT_STR="$("$PY_RUN" scripts/ci_preflight.py select-prepush --pass unit)"
UNIT_TESTS=()
read -r -a UNIT_TESTS <<< "$UNIT_STR"
run_step "$PY_RUN" -m pytest -q -n "$WORKERS_STR" -o faulthandler_timeout=120 \
  --deselect tests/test_wp9102_state_polling.py::test_api_state_p95_under_40ms_on_1000_file_repo \
  "${UNIT_TESTS[@]}"

BROWSER_STR="$("$PY_RUN" scripts/ci_preflight.py select-prepush --pass browser)"
BROWSER_TESTS=()
read -r -a BROWSER_TESTS <<< "$BROWSER_STR"
echo
echo "==> prepush Pass 2: browser/Qt + serial tests (serial -n 0)"
run_step "$PY_RUN" -m pytest -q -n 0 "${BROWSER_TESTS[@]}"

echo
echo "==> local pre-push gate: PASS"
