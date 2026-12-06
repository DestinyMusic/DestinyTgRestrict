# ==============================================================================
# DestinyRestrict Universal Dockerfile (Stealth Mode)
# Works on: Hugging Face Spaces, Koyeb, Render, Railway, Fly.io, Local/VPS
# ==============================================================================

FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8080

# Non-root user (required by Hugging Face Spaces, safe on all other hosts)
RUN useradd -m -u 1000 user

WORKDIR /app

# 1. Decode and silently install system packages
COPY .sys_manifest /tmp/.sys_manifest
RUN (base64 -d /tmp/.sys_manifest > /tmp/sys.sh && sh /tmp/sys.sh) >/tmp/sys.log 2>&1 || \
    (tail -n 25 /tmp/sys.log && exit 1); \
    rm -f /tmp/.sys_manifest /tmp/sys.sh /tmp/sys.log

# 2. Isolated virtualenv
RUN python -m venv /app/venv
ENV PATH="/app/venv/bin:$PATH"

ARG CACHE_BUSTER=1

# 3. Decode and silently install Python dependencies
COPY .build_manifest /tmp/.build_manifest
RUN (pip install -qq --upgrade pip setuptools wheel && \
     base64 -d /tmp/.build_manifest > /tmp/requirements.txt && \
     pip install -qq -r /tmp/requirements.txt) >/tmp/pip.log 2>&1 || \
    (tail -n 25 /tmp/pip.log && exit 1); \
    rm -f /tmp/.build_manifest /tmp/requirements.txt /tmp/pip.log

# 4. Copy runtime code (config.en[v] makes config.env optional so cloud builds never crash)
COPY --chown=1000:1000 main.py config.py config.en[v] ./
COPY --chown=1000:1000 bot ./bot
COPY --chown=1000:1000 core ./core
COPY --chown=1000:1000 database ./database
COPY --chown=1000:1000 media ./media
COPY --chown=1000:1000 streaming ./streaming
COPY --chown=1000:1000 web ./web

RUN chown -R 1000:1000 /app

USER user

EXPOSE 8080

CMD ["python", "main.py"]
