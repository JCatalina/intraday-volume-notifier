# 面向 1 vCPU / 512 MiB 云主机、轻量应用服务器与 Cloud Run 的超轻量镜像
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONMALLOC=malloc \
    MALLOC_ARENA_MAX=2 \
    APP_HOST=0.0.0.0 \
    PORT=8080 \
    IVN_DATA_DIR=/app/data

WORKDIR /app

# 仅安装 3 个纯轻量运行时依赖，拒绝 numpy / pandas / pyarrow
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --create-home --shell /usr/sbin/nologin appuser

COPY main.py ./
COPY app/ ./app/
COPY web/ ./web/

RUN mkdir -p /app/data && chown -R appuser:appuser /app

USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; p=os.environ.get('PORT','8080'); urllib.request.urlopen(f'http://127.0.0.1:{p}/api/health', timeout=4)"

CMD ["python", "main.py"]
