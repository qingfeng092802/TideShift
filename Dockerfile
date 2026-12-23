FROM python:3.13-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ENERGY_HOST=0.0.0.0 \
    ENERGY_PORT=8800

COPY requirements.txt pyproject.toml ./
RUN pip install --no-cache-dir -r requirements.txt

COPY src ./src
COPY backend ./backend
COPY web ./web
COPY data ./data
COPY evals ./evals
RUN pip install --no-cache-dir --no-deps -e .

EXPOSE 8800
CMD ["python", "backend/server.py"]
