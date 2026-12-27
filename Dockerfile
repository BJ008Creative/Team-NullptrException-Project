FROM node:22-bookworm-slim AS frontend
WORKDIR /workspace
COPY frontend/ ./frontend/
COPY backend/data/ ./backend/data/
WORKDIR /workspace/frontend
RUN npm ci && npm run build

FROM python:3.12-slim
WORKDIR /app
COPY backend/ ./backend/
COPY alembic.ini ./
COPY --from=frontend /workspace/frontend/dist ./frontend/dist
RUN pip install --no-cache-dir -r backend/requirements.txt

CMD ["sh", "-c", "python -m alembic upgrade head && python -m backend.seed reference && exec uvicorn backend.main:app --host 0.0.0.0 --port \"${PORT:-8000}\" --proxy-headers --forwarded-allow-ips '*'"]
