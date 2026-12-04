FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    FREIGHT_LANE_PORT=8000 \
    FREIGHT_LANE_DATA_DIR=/app/data

WORKDIR /app

COPY requirements.txt pyproject.toml README.md ./
COPY src ./src
COPY configs ./configs
COPY sample_data ./sample_data
COPY tests ./tests

RUN mkdir -p /app/data

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).read()"

CMD ["python3", "-m", "freight_lane_features.cli", "serve", "--host", "0.0.0.0", "--port", "8000"]
