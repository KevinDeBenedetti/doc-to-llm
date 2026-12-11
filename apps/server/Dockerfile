FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv

FROM python:3.13-slim@sha256:7249d5587b78209a006dc4a3b5340678f84ea729239193aa559962cd8c1fce50 AS base

COPY --from=uv /uv /uvx /bin/

# The virtualenv lives outside /app, so the dev bind mount on /app never hides it.
ENV DEBIAN_FRONTEND=noninteractive \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/app

# Debian fixes land before the base image is rebuilt. pip is never used (uv
# installs everything), and its vendored packages carry their own CVEs.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall -y pip

RUN groupadd --system app \
    && useradd --system --gid app --home-dir /app --no-create-home app

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

# /app stays owned by root, read-only for `app`: a compromised process cannot
# rewrite the code. Bytecode is compiled now, since nothing can write it later.
COPY main.py ./
COPY src/ ./src
RUN python -m compileall -q main.py src

# Logs go to stdout; a LOG_FILE, when set, belongs in this directory.
RUN install -d -o app -g app /var/log/doc-to-llm
# DATA_DIR in production: documents, job outputs and the job database, on a
# volume mounted here (a fresh named volume takes this owner).
RUN install -d -o app -g app /var/lib/doc-to-llm

FROM base AS dev
RUN uv sync --locked --no-install-project
USER app
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--reload", "--no-access-log"]

FROM base AS prod
# Refuses to start until API_KEYS is set. Behind a reverse proxy, set
# FORWARDED_ALLOW_IPS to its address so client IPs come from X-Forwarded-For.
ENV ENV=prod \
    DATA_DIR=/var/lib/doc-to-llm \
    WEB_CONCURRENCY=2 \
    FORWARDED_ALLOW_IPS=127.0.0.1
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"]
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port 8000 --workers \"$WEB_CONCURRENCY\" --proxy-headers --forwarded-allow-ips \"$FORWARDED_ALLOW_IPS\" --no-access-log"]
