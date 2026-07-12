FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY imap_service.py approval_service.py learning_scan.py ./
RUN useradd -r appuser && mkdir -p /logs && chown appuser /logs
USER appuser
