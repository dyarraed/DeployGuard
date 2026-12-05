FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv-tool

FROM python:3.14.5-slim-trixie@sha256:c845af9399020c7e562969a13689e929074a10fd057acd1b1fad06a2fb068e97 AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

RUN groupadd --gid 10001 deployguard \
    && useradd --uid 10001 \
        --gid deployguard \
        --no-log-init \
        --no-create-home \
        --home-dir /nonexistent \
        --shell /usr/sbin/nologin \
        deployguard

FROM base AS dependencies

COPY --from=uv-tool /uv /usr/local/bin/uv

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_NO_CACHE=1

COPY pyproject.toml uv.lock ./

RUN uv sync --locked \
    --no-dev \
    --no-install-project \
    --python /usr/local/bin/python \
    --no-python-downloads \
    --no-build

FROM dependencies AS test

RUN uv sync --locked \
    --no-install-project \
    --python /usr/local/bin/python \
    --no-python-downloads \
    --no-build

COPY deployguard ./deployguard
COPY tests ./tests

RUN chown -R 10001:10001 /app

USER 10001:10001

RUN /opt/venv/bin/python -B -W always -m pytest tests -q --durations=5

FROM base AS runtime

ENV PATH="/opt/venv/bin:${PATH}" \
    DEPLOYGUARD_DB_PATH=/data/deployguard.db \
    DEPLOYGUARD_DB_TIMEOUT_SECONDS=1.0

COPY --from=dependencies /opt/venv /opt/venv
COPY deployguard ./deployguard

RUN mkdir -p /data \
    && chown 10001:10001 /data \
    && chmod 0750 /data

USER 10001:10001

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD ["/opt/venv/bin/python", "-c", "import sys\nimport urllib.request\ntry:\n    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n    with opener.open('http://127.0.0.1:8000/health', timeout=2) as response:\n        healthy = response.status == 200\nexcept Exception:\n    healthy = False\nif not healthy:\n    print('healthcheck_failed')\nsys.exit(0 if healthy else 1)"]

EXPOSE 8000

CMD ["/opt/venv/bin/python", "-B", "-m", "deployguard.server", "--host", "0.0.0.0", "--port", "8000"]

