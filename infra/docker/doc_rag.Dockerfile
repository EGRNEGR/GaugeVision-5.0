FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app:/app/services/doc_rag

WORKDIR /app

COPY services/doc_rag/requirements.txt ./services/doc_rag/requirements.txt
RUN pip install --no-cache-dir -r ./services/doc_rag/requirements.txt

COPY shared ./shared
COPY services/doc_rag ./services/doc_rag

RUN mkdir -p /data/incidents /data/crops /data/doc_rag/documents /data/doc_rag/qdrant /data/doc_rag/generated_reports \
    && useradd -m -u 10001 gaugevision \
    && chown -R gaugevision:gaugevision /app /data

USER gaugevision

EXPOSE 8003

HEALTHCHECK --interval=20s --timeout=5s --start-period=25s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8003/health', timeout=3)" || exit 1

CMD ["python", "-m", "uvicorn", "services.doc_rag.api:app", "--host", "0.0.0.0", "--port", "8003"]
