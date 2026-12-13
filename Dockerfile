FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app DEEPEVAL_TELEMETRY_OPT_OUT=YES
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
CMD ["sh", "-c", "uvicorn vigil.api:app --host 0.0.0.0 --port ${PORT:-8000}"]
