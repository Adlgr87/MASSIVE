# syntax=docker/dockerfile:1
# =============================================================================
# Dockerfile — MASSIVE UIL (multi-stage: wheels + frontend build + runtime)
#   Stage 1  builder-py    — pre-build python wheels (torch, torchdiffeq, …)
#   Stage 2  builder-fe    — build the React/Vite frontend into static files
#   Stage 3  runtime       — slim python:3.11-slim + nginx + supervisord
# =============================================================================

# --- Stage 1: Python wheels -------------------------------------------------
FROM python:3.11-slim AS builder-py
ENV DEBIAN_FRONTEND=noninteractive
WORKDIR /wheels

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential curl git libmagic1 poppler-utils ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /wheels/requirements.txt
# torch resolves to its CUDA build by default, pulling ~2.6 GB of nvidia-*
# wheels (torch 539 MB, cudnn 519 MB, cublas 405 MB, triton 286 MB…) into a
# simulator that runs on CPU. Default to the CPU index; the torch+cpu wheels
# carry a local version segment so pip prefers them over the same version on
# PyPI, and they pull no nvidia-* dependency. GPU builds opt in explicitly:
#   docker build --build-arg TORCH_INDEX="https://download.pytorch.org/whl/cu124" .
ARG TORCH_INDEX="https://download.pytorch.org/whl/cpu"
RUN python -m pip install --upgrade pip setuptools wheel \
    && pip wheel --wheel-dir=/wheels \
         --extra-index-url "${TORCH_INDEX}" \
         -r /wheels/requirements.txt

# --- Stage 2: Frontend build ------------------------------------------------
FROM node:20-alpine AS builder-fe
WORKDIR /src

COPY frontend/package.json frontend/package-lock.json /src/
RUN npm ci --prefer-offline

COPY frontend /src
RUN npm run build

# --- Stage 3: Runtime -------------------------------------------------------
FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1
ENV PIP_NO_CACHE_DIR=1
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

# OS deps: nginx + runtime libs needed by wheels (libmagic, poppler, ffmpeg)
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates curl libmagic1 poppler-utils ffmpeg \
        nginx supervisor \
    && rm -rf /var/lib/apt/lists/*

# Non-root user for app processes
RUN adduser --disabled-password --gecos "" appuser

# Install python deps from the builder wheel cache without copying the
# multi-GB wheel directory into a permanent image layer. Also install the
# package itself so console_scripts (`massive-cli`) and the `backend`/
# `massive_core`/`services` namespaces resolve in the container.
COPY requirements.txt /app/requirements.txt
RUN --mount=type=bind,from=builder-py,source=/wheels,target=/wheels \
    python -m pip install --upgrade pip setuptools \
    && pip install --no-index --find-links=/wheels -r /app/requirements.txt

# Frontend static files -> served by nginx
COPY --from=builder-fe /src/dist /usr/share/nginx/html
# nginx runtime config
COPY docker/nginx.conf /etc/nginx/nginx.conf
COPY docker/supervisord.conf /etc/supervisor/conf.d/supervisord.conf

# App sources (chown to appuser)
COPY . /app
RUN pip install --no-deps --no-build-isolation -e /app \
    && chown -R appuser:appuser /app /usr/share/nginx/html /var/log/nginx

# Grant nginx (running as appuser via supervisord) the right to bind :80
# without requiring root.
RUN setcap 'cap_net_bind_service=+ep' /usr/sbin/nginx

USER appuser

# Ports: 80 (nginx front), 8000 (FastAPI API)
EXPOSE 80 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD curl -f http://127.0.0.1:80/health || exit 1

CMD ["/usr/bin/supervisord", "-n", "-c", "/etc/supervisor/conf.d/supervisord.conf"]
