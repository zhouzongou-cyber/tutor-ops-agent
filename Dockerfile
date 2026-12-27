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

RUN pip install --no-cache-dir --default-timeout=120 \
      -i https://mirrors.aliyun.com/pypi/simple/ \
      --extra-index-url https://pypi.org/simple . && \
    useradd -m -u 10001 tutor && \
    chown -R tutor:tutor /app

USER tutor

EXPOSE 7860

CMD ["sh", "-c", "(alembic upgrade head && python -m scripts.seed_data) || true; exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7860}"]
