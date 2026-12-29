FROM python:3.12-slim

WORKDIR /app
COPY requirements-easy.txt .
RUN pip install --no-cache-dir -r requirements-easy.txt \
    && useradd -m -u 10001 aegis

COPY aegis_fastapi/ ./aegis_fastapi/
COPY easy-to-play/ ./easy-to-play/
COPY tests/test_aegis_fastapi.py ./tests/test_aegis_fastapi.py

RUN chown -R aegis:aegis /app
USER aegis

ENV AEGIS_HOST=0.0.0.0 \
    AEGIS_PORT=8799 \
    AEGIS_INIT_CONCURRENCY=2 \
    AEGIS_MAX_CONCURRENCY=8 \
    AEGIS_ALLOWED_ROOTS=/app

EXPOSE 8799

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8799/health', timeout=2)" || exit 1

CMD ["uvicorn", "aegis_fastapi.app:app", "--host", "0.0.0.0", "--port", "8799"]
