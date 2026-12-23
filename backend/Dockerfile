FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# tesseract-ocr: the system OCR engine `pytesseract` (in requirements.txt)
# shells out to - CPU-only, no GPU, no large ML runtime. graphviz: the `dot`
# layout engine `app/render/graphviz_layout.py` shells out to for DAG-shaped
# diagram positioning (flow_chart tree style and onward); its absence is
# handled gracefully (falls back to the hand-rolled layout), but installing
# it here is what makes the proven engine the one actually used in
# production rather than local dev only. Both installed before the pip step
# since neither changes with application dependencies.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr graphviz \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
# --default-timeout/--retries: pip's default 15s read timeout is too short
# for a slow/throttled connection to files.pythonhosted.org and was causing
# `ReadTimeoutError` build failures; this makes the install resilient to a
# slow network without changing any pinned dependency.
RUN pip install --no-cache-dir --default-timeout=120 --retries 5 -r /app/requirements.txt

# Chromium + the system libraries it needs for PDF rendering. Installed through
# Playwright itself so the browser build always matches the installed client.
RUN python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

COPY pytest.ini /app/pytest.ini
COPY alembic.ini /app/alembic.ini
COPY alembic /app/alembic
COPY app /app/app
COPY tests /app/tests

RUN mkdir -p /app/data/courses

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://localhost:8000/health').read()"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
