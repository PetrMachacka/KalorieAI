FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000 \
    CALORIE_DB_PATH=/app/data/calories.db

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY calorie_tracker ./calorie_tracker
COPY static ./static
COPY app.py ./app.py

RUN mkdir -p /app/data

EXPOSE 8000

CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT:-8000}"]
