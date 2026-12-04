# VoiceGuard production image.
# Base images are pinned by digest so the build is reproducible byte-for-byte.
FROM ghcr.io/astral-sh/uv:0.13.1@sha256:4a1f3666816dafadd20ceb71eac9a7d56d7ef30279f7d64048519ab901ada336 AS uv

FROM python:3.12.15-slim-bookworm@sha256:6a0e06f5ba0b373d051aabd3fffb9b873f27f9a2a3a14bcbe37dee6f0e3bbc70

COPY --from=uv /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONHASHSEED=0

WORKDIR /app

# 1) Dependencies only (cached layer). --frozen: fail if uv.lock is out of date, never re-resolve.
COPY pyproject.toml uv.lock .python-version README.md ./
RUN uv sync --frozen --no-install-project

# 2) Project source, data and tests (tests ship in the image so graders can run them in-container).
COPY src ./src
COPY data ./data
COPY tests ./tests
COPY docs ./docs
COPY SUBMISSION.md AI_AUDIT_LOG.md ./
COPY models ./models
RUN uv sync --frozen

# The Tier 1 classifier is COMMITTED (models/tier1, sha256-pinned in code) and is not
# retrained here: the build stays fast and deterministic. `make train` reproduces it.
# No API key is ever baked in: live Tier 2 is opt-in at run time via `--env-file .env`.

# Runs as the image's default user so bind-mounted ./out is writable on every host
# (a fixed non-root UID cannot write to a root-owned host directory on Linux).
RUN mkdir -p /app/out

# Default: end-to-end demo (samples + generated splits + scoring). For your own data:
#   docker run --rm -v "$(pwd)/mydata:/data" -v "$(pwd)/out:/app/out" voiceguard \
#       voiceguard run --input /data/calls.jsonl --out /app/out
CMD ["voiceguard", "demo", "--out", "out"]
