FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements-portal.txt .
RUN pip install --no-cache-dir -r requirements-portal.txt

COPY app.py .
COPY portal/ ./portal/
COPY logo.png .

ENV PORT=8080

CMD exec gunicorn --bind 0.0.0.0:${PORT} --workers 1 --threads 8 --timeout 180 app:app
