FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    OPENCV_IO_MAX_IMAGE_PIXELS=16777216

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends libglib2.0-0 libgl1 \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
    "fastapi>=0.115,<1" \
    "uvicorn[standard]>=0.30,<1" \
    "pydantic>=2.10,<3" \
    "httpx>=0.28,<1" \
    "aiosqlite>=0.20,<1" \
    "aiomqtt>=2.4,<3" \
    "numpy>=1.26" \
    "opencv-python-headless>=4.9"

COPY shared ./shared
COPY services/safety_cv ./services/safety_cv

RUN mkdir -p /data/crops \
    && useradd -m -u 10001 gaugevision \
    && chown -R gaugevision:gaugevision /app /data

USER gaugevision

EXPOSE 8002

HEALTHCHECK --interval=20s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8002/health', timeout=3)" || exit 1

CMD ["python", "-m", "uvicorn", "services.safety_cv.api:app", "--host", "0.0.0.0", "--port", "8002"]
