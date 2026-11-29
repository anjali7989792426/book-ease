FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
COPY static ./static
# Mount a persistent volume at /data so the SQLite file survives restarts/redeploys.
ENV DB_PATH=/data/booking.db PORT=8000
RUN mkdir -p /data
EXPOSE 8000
CMD ["sh", "-c", "gunicorn app:app --workers 2 --threads 8 --bind 0.0.0.0:${PORT} --timeout 60"]
