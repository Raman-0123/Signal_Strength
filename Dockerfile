FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    SPEEDY_HEADLESS=1
WORKDIR /app

# Install the browser using the exact Playwright version resolved by pip.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 tini \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
RUN python -m pip install -r requirements.txt \
    && python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*
COPY . .
RUN python scripts/check_browser.py
EXPOSE 8501
ENTRYPOINT ["/usr/bin/tini", "--", "sh", "scripts/start_cloud.sh"]
