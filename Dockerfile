FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UDAAN_DATA_DIR=/data

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

COPY requirements-cloud.txt .
RUN pip install --no-cache-dir -r requirements-cloud.txt

COPY . .
RUN mkdir -p /data/uploads

VOLUME ["/data"]
EXPOSE 5000

CMD ["sh", "-c", "gunicorn --worker-class gthread --workers 1 --threads 16 --timeout 0 --bind 0.0.0.0:${PORT:-5000} app:app"]
