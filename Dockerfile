FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# Непривилегированный пользователь и единый каталог данных /data.
RUN groupadd --system bot && useradd --system --gid bot --home /app bot \
    && mkdir -p /data/media && chown -R bot:bot /app /data

ENV DB_PATH=/data/messages.db \
    MEDIA_DIR=/data/media
VOLUME ["/data"]

USER bot

CMD ["python", "-m", "app.bot"]
