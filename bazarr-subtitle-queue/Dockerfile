FROM python:3.12-alpine

RUN addgroup -S -g 1000 subtitlequeue \
    && adduser -S -D -H -u 1000 -G subtitlequeue subtitlequeue \
    && mkdir -p /state \
    && chown 1000:1000 /state

WORKDIR /app
COPY queue.py /app/queue.py

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER 1000:1000
ENTRYPOINT ["python3", "/app/queue.py"]
