# Reproducible benchmark container

This folder holds an **optional** container definition for the Pedacito
small-model benchmark standard. It lives outside `pedacito/` so the Python core
keeps its zero-container dependency: nothing imports Docker or Podman, and
`pip install pedacito` never pulls a container runtime.

The image installs the project from this checkout, runs as an unprivileged
user, and writes every artifact under `/results`. It never phones home and
`pedacito bench submit` still refuses to upload anything; a submission JSON is
written locally for you to review and share.

## Build

Run from the repository root:

```bash
docker build -f bench_container/Dockerfile -t pedacito-bench .
```

The base image is `python:3.11-slim-bookworm` by default. For a byte-for-byte
reproducible build, pass a digest:

```bash
docker build \
  --build-arg PYTHON_IMAGE=python:3.11-slim-bookworm@sha256:<digest> \
  -f bench_container/Dockerfile -t pedacito-bench .
```

The container has no model server of its own. Point Pedacito at a reachable
OpenAI-compatible server with a mounted config file, for example a server on
the host network.

## Run

```bash
# all eight benchmarks, JSON on stdout, strict exit code
docker run --rm -v "$PWD/results:/results" pedacito-bench

# one benchmark
docker run --rm -v "$PWD/results:/results" \
  pedacito-bench rpn_expression_calc --json

# list without a model
docker run --rm -v "$PWD/results:/results" pedacito-bench --list

# package a run as a local, redacted leaderboard entry
docker run --rm -v "$PWD/results:/results" \
  pedacito-bench submit --from-run /results/run.json \
  --out /results/submission.json

# compare imported external harness reports
docker run --rm -v "$PWD/results:/results" \
  pedacito-bench submit --import-harness aider /results/.aider.results.json \
  --table
```

`entrypoint.py` forwards its arguments to the installed `pedacito bench` CLI
with an argv list, `shell=False`, `pedacito.safety.child_env`, and a hard
timeout (default 7200 seconds, override with `--timeout`). It also accepts
`--out-dir DIR` (default `$PEDC_BENCH_OUT` or `/results`).

## Offline use

The image build needs the dependencies declared in `pyproject.toml` once. After
that, runs are offline unless the mounted config points at a remote model
server. To stay fully air-gapped, mount a local server on a host network and
pre-populate the base image or a wheel cache for the build step.

## Files

| File | Purpose |
| --- | --- |
| `Dockerfile` | Builds the Python 3.11 image and the unprivileged runner |
| `entrypoint.py` | Stdlib-only argv runner with timeout and scrubbed environment |
| `README.md` | This guide |
