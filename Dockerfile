FROM python:3.12-slim-bookworm

ARG INSTALL_PLAYWRIGHT=false
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright \
    DAFEIYU_DATA_DIR=/app/data

WORKDIR /app

COPY pyproject.toml ./
RUN pip install --no-cache-dir \
    "fastapi>=0.115.0,<1.0.0" \
    "uvicorn[standard]>=0.30.0,<1.0.0" \
    "httpx>=0.27.0,<1.0.0" \
    "pydantic>=2.7.0,<3.0.0" \
    "pyyaml>=6.0.1,<7.0.0" \
    "beautifulsoup4>=4.12.0,<5.0.0" \
    && if [ "$INSTALL_PLAYWRIGHT" = "true" ]; then \
         apt-get update && apt-get install -y --no-install-recommends libatomic1 \
         && pip install --no-cache-dir "playwright>=1.48.0,<2.0.0" \
         && python -m playwright install --with-deps chromium \
         && rm -rf /var/lib/apt/lists/*; \
       fi

COPY core/ ./core/
COPY sensors/ ./sensors/
COPY extensions/ ./extensions/
COPY console/ ./console/
COPY bridges/ ./bridges/
COPY tools/ ./tools/
COPY supervisor.py ./

RUN mkdir -p /app/data
VOLUME ["/app/data"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=4).close()"

CMD ["python", "-m", "uvicorn", "core.app:app", "--host", "0.0.0.0", "--port", "8765"]
