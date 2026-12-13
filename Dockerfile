FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tzdata fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir "paho-mqtt>=2.1,<3" \
 && useradd --system --uid 10001 --no-create-home ringvc \
 && mkdir -p /data && chown ringvc /data
ENV PYTHONUNBUFFERED=1
WORKDIR /app
COPY ring_virtual_cam.py .
# Run as an unprivileged user. A new named volume mounted on /data inherits this ownership.
USER ringvc
CMD ["python3", "/app/ring_virtual_cam.py"]
