# syntax=docker/dockerfile:1.7
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    POETRY_VERSION=2.5.3 \
    POETRY_VIRTUALENVS_IN_PROJECT=true \
    POETRY_NO_INTERACTION=1

RUN pip install "poetry==${POETRY_VERSION}"
WORKDIR /app
COPY pyproject.toml poetry.lock ./
RUN poetry install --only main --no-root


FROM python:3.12-slim

LABEL org.opencontainers.image.title="port-ocean-oci" \
      org.opencontainers.image.description="Oracle Cloud Infrastructure integration for Port Ocean"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:${PATH}"

RUN groupadd --gid 10001 ocean && useradd --uid 10001 --gid ocean --no-create-home --shell /usr/sbin/nologin ocean

WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY .port ./.port
COPY oci_integration ./oci_integration
COPY integration.py main.py pyproject.toml ./

USER 10001:10001
EXPOSE 8000

# `ocean sail` loads ./.port/spec.json, ./integration.py and ./main.py
ENTRYPOINT ["ocean", "sail"]
