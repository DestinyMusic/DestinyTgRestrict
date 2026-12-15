# ==============================================================================
# DestinyTgPortal Dockerfile
# ==============================================================================

FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1
ENV DEBIAN_FRONTEND=noninteractive
ENV MALLOC_ARENA_MAX=2

# Create non-root user
RUN useradd -m -u 1000 user

WORKDIR /app

# System packages
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    ffmpeg \
    sox \
    mediainfo \
    p7zip-full \
    coreutils \
    build-essential \
    gcc \
    g++ \
    python3-dev \
    git \
    curl \
    wget \
    ca-certificates \
    mkvtoolnix \
    fonts-freefont-ttf && \
    rm -rf /var/lib/apt/lists/*

# Tunnel binaries (cloudflared + ngrok) — cached across code rebuilds
RUN ARCH=$(dpkg --print-architecture) && \
    if [ "$ARCH" = "armhf" ]; then ARCH="arm"; fi && \
    curl -fsSL "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${ARCH}" -o /usr/local/bin/cloudflared && \
    chmod +x /usr/local/bin/cloudflared && \
    curl -fsSL "https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-${ARCH}.tgz" | tar -xz -C /usr/local/bin ngrok && \
    chmod +x /usr/local/bin/ngrok

# Create virtualenv
RUN python -m venv /app/venv

ENV PATH="/app/venv/bin:$PATH"

# Install Python requirements
COPY requirements.txt .

# 🟢 FIX: This forces HuggingFace/Docker to completely wipe the cache from this step forward
ARG CACHE_BUSTER=1

RUN pip install --upgrade pip setuptools wheel && \
    pip install --no-cache-dir -r requirements.txt

# Copy only the web deployment code paths.
# Android and iOS sources are intentionally excluded from the web runtime.
COPY main.py ./main.py
COPY Dockerfile ./Dockerfile
COPY config.py config.en[v] tunnel_manager.p[y] worker_pool.p[y] ./
COPY update.py ./update.py
COPY bot ./bot
COPY core ./core
COPY database ./database
COPY media ./media
COPY streaming ./streaming
COPY web ./web

# Permissions
RUN chown -R user:user /app

USER user

# Web server port
ENV PORT=8080

EXPOSE 8080

# Start bot
CMD ["python", "main.py"]
