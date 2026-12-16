FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        tini \
        tzdata \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements-web.txt pyproject.toml README.md ./
RUN pip install --no-cache-dir -r requirements-web.txt

COPY src/core ./src/core
COPY src/web ./src/web

RUN mkdir -p /data /import

ENV PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    TZ=Asia/Shanghai \
    DEDUP_HOST=0.0.0.0 \
    DEDUP_PORT=8080 \
    DEDUP_DATA_DIR=/data

VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=3)"

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "src.web"]
