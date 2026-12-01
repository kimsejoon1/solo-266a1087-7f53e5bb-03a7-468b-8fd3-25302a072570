FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VOLUMES_DIR=/app/volumes \
    HOME=/tmp

WORKDIR /app

RUN groupadd --system archive \
    && useradd --system --gid archive --home-dir /app --shell /usr/sbin/nologin archive

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app /app/app
COPY volumes /app/volumes
COPY scripts/build_sample_volumes.py /app/scripts/build_sample_volumes.py

RUN chown -R archive:archive /app
USER archive

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status == 200 else 1)"

CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "4", "--timeout", "60", "--access-logfile", "-", "wsgi:app"]
