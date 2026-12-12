FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 FRONTDESK_DB=/data/frontdesk.db
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY frontdesk ./frontdesk
COPY verticals ./verticals
COPY tenants ./tenants
RUN mkdir -p /data
# Single worker on purpose: SQLite + in-memory de-dup/edit state live in one process.
CMD ["sh", "-c", "uvicorn frontdesk.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --proxy-headers"]
