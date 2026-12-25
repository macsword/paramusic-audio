FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=7860 \
    CACHE_DIR=/tmp/pm-cache \
    CACHE_MAX_MB=1024 \
    XDG_CACHE_HOME=/tmp/yt-dlp-cache

RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg \
      curl \
      ca-certificates \
      git \
      gnupg \
    && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# Build bgutil PO Token HTTP server (runs locally on 127.0.0.1:4416)
RUN git clone --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil \
    && cd /opt/bgutil/server \
    && npm ci --no-audit --no-fund \
    && npx tsc \
    && chmod -R a+rX /opt/bgutil

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -U -r /app/requirements.txt

COPY app.py start.sh /app/
RUN chmod +x /app/start.sh && chmod -R a+rX /app

EXPOSE 7860

CMD ["/app/start.sh"]
