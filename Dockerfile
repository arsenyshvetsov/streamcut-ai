FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 STREAMCUT_HOST=0.0.0.0 STREAMCUT_DATA=/data PORT=7860
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core espeak-ng libgomp1 && rm -rf /var/lib/apt/lists/*
COPY streamcut/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && pip check
RUN useradd --create-home --uid 10001 studio && install -d -o studio -g studio -m 700 /data
COPY streamcut/ /app/streamcut/
USER studio
EXPOSE 7860
CMD ["python", "streamcut/server.py"]
