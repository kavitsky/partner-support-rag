# Image for the API. It holds the CODE and the Python packages only.
# NOT in the image (mounted by compose, see compose.yaml):
#   data/   the downloaded documentation text (not redistributed, not committed, so it cannot be baked into a public image)
#   .cache/ downloaded ONNX models and the tiktoken vocabulary (~400 MB)
FROM python:3.12-slim

# No .pyc files, unbuffered logs (so `docker logs` shows lines immediately).
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first: this layer is rebuilt only when requirements.txt changes, not on every code edit.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# Run as a normal user: a bug in the app must not mean root inside the container.
# /app/output is where traces and approved notes go (a named volume in compose).
RUN useradd --create-home --uid 10001 app && mkdir -p /app/output && chown -R app /app/output
USER app

EXPOSE 8000

# `docker compose ps` shows "healthy" only when the process answers. /healthz does not touch Redis or the model,
# so an outage there does not make the orchestrator restart a healthy app.
HEALTHCHECK --interval=15s --timeout=3s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status == 200 else 1)"

# --factory: the app is built when uvicorn starts, after the environment is in place.
CMD ["uvicorn", "api.main:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8000"]
