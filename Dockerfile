FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    FARM_RERANK_HOST=0.0.0.0 \
    FARM_RERANK_PORT=8000 \
    FARM_RERANK_DB_PATH=/app/data/dispatch_ledger.sqlite3

WORKDIR /app

COPY src ./src
COPY configs ./configs
COPY sample_data ./sample_data
COPY tests ./tests
COPY requirements.txt ./requirements.txt
COPY pyproject.toml ./pyproject.toml

RUN mkdir -p /app/data

EXPOSE 8000

CMD ["python3", "-m", "farm_machinery_rerank", "serve", "--host", "0.0.0.0", "--port", "8000"]
