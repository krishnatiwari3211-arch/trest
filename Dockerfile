# Playwright image already ships Chromium + all native deps.
# 1.48.0 tag matches requirements.txt.
FROM mcr.microsoft.com/playwright/python:v1.48.0-jammy

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    HEADLESS=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py .

# Create the data dir, but do NOT use VOLUME here:
# Railway supports Railway Volumes only and rejects the Docker VOLUME instruction.
RUN mkdir -p /data

CMD ["python", "bot.py"]
