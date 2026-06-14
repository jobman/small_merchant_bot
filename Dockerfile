FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml ./
COPY booking_bot ./booking_bot
RUN pip install --no-cache-dir .

RUN mkdir -p /app/data
CMD ["python", "-m", "booking_bot"]

