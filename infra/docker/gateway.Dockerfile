FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

COPY gateway/requirements.txt ./gateway/requirements.txt
RUN pip install --no-cache-dir -r ./gateway/requirements.txt

COPY shared ./shared
COPY infra/go2rtc/ptt_manager.py ./infra/go2rtc/ptt_manager.py
COPY frontend ./frontend
COPY gateway ./gateway

RUN touch ./infra/__init__.py ./infra/go2rtc/__init__.py \
    && mkdir -p /data/incidents /data/crops /data/certs \
    && useradd -m -u 10001 gaugevision \
    && chown -R gaugevision:gaugevision /app /data

USER gaugevision

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, ssl, urllib.request; ctx = ssl._create_unverified_context(); scheme = 'https' if os.getenv('GATEWAY_SSL_CERTFILE') else 'http'; urllib.request.urlopen(f'{scheme}://127.0.0.1:8000/health', context=ctx, timeout=3)" || exit 1

CMD ["sh", "-c", "if [ -n \"${GATEWAY_SSL_CERTFILE:-}\" ] && [ -n \"${GATEWAY_SSL_KEYFILE:-}\" ]; then exec python -m uvicorn gateway.main:app --host 0.0.0.0 --port 8000 --ssl-certfile \"$GATEWAY_SSL_CERTFILE\" --ssl-keyfile \"$GATEWAY_SSL_KEYFILE\"; else exec python -m uvicorn gateway.main:app --host 0.0.0.0 --port 8000; fi"]
