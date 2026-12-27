FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

WORKDIR /app

COPY pyproject.toml README.md alembic.ini ./
COPY alembic ./alembic
COPY app ./app
COPY data ./data
COPY scripts ./scripts
COPY evals ./evals

RUN pip install --no-cache-dir . && \
    useradd -m -u 10001 tutor && \
    chown -R tutor:tutor /app

USER tutor

EXPOSE 8000

CMD ["sh", "-c", "alembic upgrade head && python -m scripts.seed_data && uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
