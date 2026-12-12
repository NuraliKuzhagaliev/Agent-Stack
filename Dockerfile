FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TAHRIR_DB=/data/tahrir.sqlite
WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY tahrir ./tahrir
COPY web ./web
RUN pip install --no-cache-dir . && mkdir -p /data && useradd --create-home --uid 10001 tahrir && chown tahrir /data
USER tahrir

EXPOSE 8000
CMD ["sh", "-c", "tahrir-mcp --http --host 0.0.0.0 --port ${PORT:-8000}"]
