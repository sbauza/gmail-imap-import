FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates tzdata \
 && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
    google-api-python-client \
    google-auth \
    google-auth-oauthlib

WORKDIR /app
COPY worker.py /app/worker.py
COPY auth_console.py /app/auth_console.py

ENV PYTHONUNBUFFERED=1
CMD ["python", "/app/worker.py"]

