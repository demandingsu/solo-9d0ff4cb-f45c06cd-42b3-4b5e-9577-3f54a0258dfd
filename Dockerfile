FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TAPE_VOLUME=/data/volume.db \
    TAPE_HOST=0.0.0.0 \
    TAPE_PORT=8000

WORKDIR /app
COPY tape ./tape
COPY docker/entrypoint.py ./docker/entrypoint.py

RUN useradd --create-home --uid 10001 tape \
    && mkdir -p /data && chown -R tape:tape /data
USER tape

VOLUME /data
EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=15s --retries=5 \
    CMD python -c "import json,urllib.request,os; \
u='http://127.0.0.1:'+os.environ.get('TAPE_PORT','8000')+'/state'; \
d=json.load(urllib.request.urlopen(u, timeout=2)); assert d['ok'] and d['status']=='ready'"

ENTRYPOINT ["python", "/app/docker/entrypoint.py"]
