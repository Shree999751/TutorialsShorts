FROM node:22-slim AS pot_builder
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /pot
RUN git clone --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git . \
    && cd server \
    && npm ci --no-audit --no-fund \
    && npx tsc \
    && npm prune --omit=dev

FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY --from=pot_builder /usr/local/bin/node /usr/local/bin/node
COPY --from=pot_builder /pot/server/build /opt/bgutil-pot/build
COPY --from=pot_builder /pot/server/node_modules /opt/bgutil-pot/node_modules
COPY --from=pot_builder /pot/server/package.json /opt/bgutil-pot/package.json

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py index.html favicon.svg manifest.webmanifest sw.js icon-192.png icon-512.png ./
COPY backend ./backend
RUN python -m compileall -q app.py backend

EXPOSE 8000

CMD ["sh", "-c", "node /opt/bgutil-pot/build/main.js --host 127.0.0.1 >/tmp/pot.log 2>&1 & uvicorn app:app --host 0.0.0.0 --port ${PORT:-8000}"]
