# Wafer mid-test multi-order inspection web app — stdlib-only Python.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOST=0.0.0.0 \
    PORT=8000 \
    DATA_DIR=/data

WORKDIR /app

# Application code only (no third-party packages needed).
COPY app /app/app

# Persistent volume for WAL + snapshot.
RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=4s --start-period=3s --retries=12 \
    CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status==200 else 1)"

# Run as a script so `import store` resolves from /app/app.
CMD ["python3", "-u", "/app/app/server.py"]
