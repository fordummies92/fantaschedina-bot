FROM python:3.11-slim
RUN apt-get update && apt-get install -y \
    tesseract-ocr \
    tesseract-ocr-ita \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY . .
# Un solo processo: coda delle foto e blocchi stanno in memoria
ENV OMP_THREAD_LIMIT=1
CMD exec gunicorn web:app --bind 0.0.0.0:${PORT:-8080} --workers 1 --threads 8 --timeout 120
