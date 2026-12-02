# ABOUTME: Production image for the Mind Grapes Django app (local-prod over Tailscale).
# ABOUTME: uv-installed deps (no dev extras), source copied in, uvicorn workers, no reload.
#
# Differs from Dockerfile.dev: installs WITHOUT the dev extra, COPYs the app
# source in (no bind mount in prod), defaults to config.settings.production, and
# the entrypoint runs collectstatic in addition to migrate.

FROM python:3.12-slim AS app

# uv for dependency installation.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DJANGO_SETTINGS_MODULE=config.settings.production

WORKDIR /app

# Install deps first for layer caching. Runtime only — no dev extras.
COPY pyproject.toml uv.lock ./
RUN uv pip install --system --no-cache -r pyproject.toml

# App source (prod is not bind-mounted; .dockerignore keeps .venv/caches out).
COPY . /app

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh \
 && useradd -m -u 1000 appuser \
 && mkdir -p /app/staticfiles \
 && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

ENTRYPOINT ["entrypoint.sh"]
CMD ["uvicorn", "config.asgi:application", \
     "--host", "0.0.0.0", "--port", "8000", "--workers", "3"]

# Consolidation worker (#129): the app image plus spaCy and one model. Only the
# consolidation service builds this target; web never imports spaCy. torch (CPU
# wheel) is needed only by transformer (_trf) models.
FROM app AS worker
ARG SPACY_MODEL=en_core_web_trf
ARG SPACY_MODEL_VERSION=3.8.0
ENV SPACY_MODEL=${SPACY_MODEL}
USER root
RUN uv pip install --system --no-cache -r pyproject.toml --extra nlp \
 && if [ "${SPACY_MODEL%_trf}" != "${SPACY_MODEL}" ]; then \
      uv pip install --system --no-cache torch --index-url https://download.pytorch.org/whl/cpu; \
    fi \
 && uv pip install --system --no-cache \
      "https://github.com/explosion/spacy-models/releases/download/${SPACY_MODEL}-${SPACY_MODEL_VERSION}/${SPACY_MODEL}-${SPACY_MODEL_VERSION}-py3-none-any.whl"
USER appuser
