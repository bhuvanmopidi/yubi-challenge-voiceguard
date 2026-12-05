# VoiceGuard production image.
# Base image pinned by digest (multi-arch manifest list) so the build is reproducible.
FROM python:3.12.15-slim-bookworm@sha256:6a0e06f5ba0b373d051aabd3fffb9b873f27f9a2a3a14bcbe37dee6f0e3bbc70

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore \
    PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    PYTHONHASHSEED=0

WORKDIR /app

# 1) Dependencies only (cached layer): exact versions + sha256 hashes exported from uv.lock.
COPY requirements.lock uv.lock ./
RUN pip install --no-deps --no-compile --require-hashes -r requirements.lock

# 2) Project source, data and tests (tests ship in the image so graders can run them in-container).
COPY src ./src
COPY data ./data
COPY tests ./tests
COPY docs ./docs
COPY pyproject.toml README.md SUBMISSION.md AI_AUDIT_LOG.md ./
COPY models ./models
RUN echo '#!/bin/sh' > /usr/local/bin/voiceguard \
    && echo 'exec python -m voiceguard "$@"' >> /usr/local/bin/voiceguard \
    && chmod +x /usr/local/bin/voiceguard \
    && mkdir -p /app/out

CMD ["voiceguard", "demo", "--out", "out"]
