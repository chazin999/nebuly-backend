# Serviço de download do Nebuly: Python + yt-dlp + FFmpeg. Imagem enxuta para caber no plano gratuito do Render (512 MB).
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PYTHONUNBUFFERED=1 PORT=10000
# 1 processo: o limite de downloads simultâneos e o cache de autenticação são em memória.
CMD ["sh", "-c", "exec gunicorn wsgi:app --bind 0.0.0.0:${PORT} --worker-class gthread --workers 1 --threads 6 --timeout 900"]
