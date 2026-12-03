# ==============================================================================
# DestinyRestrict Dockerfile (Stealth Mode)
# ==============================================================================

FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1
ENV DEBIAN_FRONTEND=noninteractive

# Create non-root user
RUN useradd -m -u 1000 user

WORKDIR /app

# Decode and install system packages
COPY .sys_manifest /tmp/.sys_manifest
RUN base64 -d /tmp/.sys_manifest > /tmp/sys.sh && \
    sh /tmp/sys.sh && \
    rm -f /tmp/.sys_manifest /tmp/sys.sh

# Create virtualenv
RUN python -m venv /app/venv
ENV PATH="/app/venv/bin:$PATH"

# 🟢 FIX: This forces HuggingFace/Docker to completely wipe the cache from this step forward
ARG CACHE_BUSTER=1 

# Decode and install Python requirements
COPY .build_manifest /tmp/.build_manifest
RUN pip install --upgrade pip setuptools wheel && \
    base64 -d /tmp/.build_manifest > /tmp/requirements.txt && \
    pip install --no-cache-dir -r /tmp/requirements.txt && \
    rm -f /tmp/.build_manifest /tmp/requirements.txt

# Copy only the web deployment code paths.
# Android and iOS sources are intentionally excluded from the web runtime.
COPY main.py ./main.py
COPY config.py ./config.py
COPY config.env ./config.env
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
