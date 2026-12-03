# Reproducible small-model benchmark container (optional, outside pedacito/).
#
# Build from the repository root so the local package is copied:
#     docker build -f bench_container/Dockerfile -t pedacito-bench .
#
# The base tag is an argument so a reviewer can pin it to a digest without
# editing this file. The default tracks the same Python 3.11 line the project
# supports; pin a digest for a byte-for-byte reproducible build:
#     docker build --build-arg PYTHON_IMAGE=python:3.11-slim-bookworm@sha256:...
#
# The image installs only the project's declared dependencies. Nothing is
# downloaded at run time by Pedacito itself, and the container never uploads a
# leaderboard entry: results are written under /results for the caller to copy.
ARG PYTHON_IMAGE=python:3.11-slim-bookworm
FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PEDC_BENCH_OUT=/results

WORKDIR /app

# Install the package from this checkout (stdlib + pinned core deps only).
COPY pyproject.toml LICENSE README.md QUICKSTART.md MODEL_GUIDE.md TECHNIQUES.md CHANGELOG.md RELEASE.md README.es.md QUICKSTART.es.md MODEL_GUIDE.es.md TECHNIQUES.es.md /app/
COPY docs /app/docs
COPY pedacito /app/pedacito
RUN python -m pip install --no-cache-dir .

# The runner itself is stdlib-only and invokes the installed CLI with argv.
COPY bench_container /app/bench_container

# A dedicated unprivileged user owns the output volume.
RUN useradd --create-home --uid 10001 bench \
    && mkdir -p /results \
    && chown -R bench:bench /results /app
USER bench

VOLUME ["/results"]
ENTRYPOINT ["python", "/app/bench_container/entrypoint.py"]
CMD ["all", "--json", "--strict"]
