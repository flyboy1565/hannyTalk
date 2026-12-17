FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# System deps:
# - ca-certificates: TLS for Twitch/OAuth
# - espeak-ng: local Linux/WSLg TTS backend option (audio via PulseAudio/WSLg)
# - libpulse0/pulseaudio-utils: PulseAudio client libs/tools for WSLg playback (paplay)
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates espeak-ng libpulse0 pulseaudio-utils \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY app ./app

# Runtime data (config/tokens) is mounted here via docker-compose
RUN mkdir -p /app/data

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
