# ==============================================================================
# DestinyTgPortal Dockerfile
# ==============================================================================

FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive \
    MALLOC_ARENA_MAX=2 \
    MALLOC_TRIM_THRESHOLD_=65536

# Create non-root user & writable app directory up front
RUN useradd -m -u 1000 user && mkdir -p /app && chown user:user /app

WORKDIR /app

# System packages
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    ffmpeg \
    sox \
    mediainfo \
    p7zip-full \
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

# Switch to non-root BEFORE creating venv so chown -R never duplicates /app/venv
USER user

RUN python -m venv /app/venv
ENV PATH="/app/venv/bin:$PATH"

# Install Python requirements
COPY --chown=user:user requirements.txt .

# 🟢 FIX: Forces HuggingFace/Docker to rebuild from this step when CACHE_BUSTER changes
ARG CACHE_BUSTER=1

RUN pip install --upgrade pip setuptools wheel && \
    pip install --no-cache-dir -r requirements.txt

# Copy only the web deployment code paths.
# Android and iOS sources are intentionally excluded from the web runtime.
COPY --chown=user:user main.py Dockerfile update.py ./
COPY --chown=user:user config.py config.en[v] worker_pool.p[y] ./
COPY --chown=user:user bot ./bot
COPY --chown=user:user core ./core
COPY --chown=user:user database ./database
COPY --chown=user:user media ./media
COPY --chown=user:user streaming ./streaming
COPY --chown=user:user web ./web

# Web server port
ENV PORT=8080

EXPOSE 8080

# Start bot
CMD ["python", "main.py"]
