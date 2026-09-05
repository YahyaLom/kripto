# kriptoBot - sunucu imaji (bot ve panel ayni imajdan calisir)
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=UTC

WORKDIR /app

# Bagimliliklar once: kod degisince pip adimi yeniden calismasin
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot/ ./bot/
COPY config/ ./config/

RUN mkdir -p /app/data /app/logs

# Varsayilan: testnet botu. Panel icin compose bu komutu degistirir.
CMD ["python", "-m", "bot.main", "--mode", "testnet"]
