#!/bin/bash
# Arranca el contenedor Ace Stream con caché en RAM (tmpfs) para proteger el HDD.
set -euo pipefail

docker rm -f acestream-engine 2>/dev/null || true

docker run -d \
  --name acestream-engine \
  --restart=unless-stopped \
  --memory=2g \
  -p 127.0.0.1:6878:6878 \
  -p 8621:8621/tcp \
  -p 8621:8621/udp \
  --tmpfs /home/appuser/.ACEStream/cache:rw,size=1536m \
  --tmpfs /tmp:rw,size=256m \
  -e EXTRA_FLAGS="--live-cache-type memory" \
  ghcr.io/martinbjeldbak/acestream-http-proxy:latest
