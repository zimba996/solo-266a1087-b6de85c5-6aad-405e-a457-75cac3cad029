# Shared firmware compilation cache service.
# GCC + python:3.11-slim based; cache and work directories are volumes so
# artifacts survive container restarts.
FROM python:3.11-slim

# GCC (build-essential pulls a full toolchain; gcc alone is sufficient here).
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY src ./src

ENV PYTHONPATH=/app/src \
    CC_CACHE_ROOT=/data/cache \
    CC_WORK_ROOT=/data/work \
    CC_JOB_ROOT=/data/jobs \
    CC_MAX_PARALLEL_BUILDS=4

RUN mkdir -p /data/cache /data/work /data/jobs

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=3s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health').status==200 else 1)"

CMD ["python", "-m", "cc_cache"]
