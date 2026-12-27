FROM python:3.13-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    ENERGY_HOST=0.0.0.0 \
    ENERGY_PORT=8800

COPY requirements.lock requirements-hil.txt ./
RUN pip install --no-cache-dir -r requirements.lock -r requirements-hil.txt

COPY src ./src
COPY backend ./backend
COPY edge ./edge
COPY simulators ./simulators
COPY config/market_rules ./config/market_rules
COPY config/sunspec ./config/sunspec
COPY web ./web
COPY data ./data
COPY evals ./evals
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /app/config /app/logs /app/data /app/.solve_cache \
    && chown -R appuser:appuser /app/config /app/logs /app/data /app/.solve_cache

USER appuser
EXPOSE 8800
HEALTHCHECK --interval=30s --timeout=5s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8800/api/healthz', timeout=3)"
CMD ["python", "backend/server.py"]
