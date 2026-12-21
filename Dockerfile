FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    KOMGAMAJ_DATA=/data \
    KOMGAMAJ_TOOLS=/app/tools \
    KOMGAMAJ_PORT=8580 \
    TZ=Europe/Paris

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --prefer-binary -r requirements.txt
COPY app/ /app/
RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 8580
CMD ["python", "/app/app.py"]
