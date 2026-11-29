FROM node:22-bookworm-slim AS web
WORKDIR /build
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/index.html web/tsconfig.json web/vite.config.ts ./
COPY web/src ./src
RUN npm run build

FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOMESTOCK_DB=/data/homestock.db HOMESTOCK_DATA_DIR=/data/households
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng tesseract-ocr-chi-sim && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY agent_core ./agent_core
COPY homestock ./homestock
COPY --from=web /build/dist ./web/dist
RUN groupadd --system homestock && useradd --system --gid homestock homestock && mkdir /data && chown homestock:homestock /data
USER homestock
VOLUME ["/data"]
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "homestock.api:app", "--host", "0.0.0.0", "--port", "8000"]
