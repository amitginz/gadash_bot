FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --prefer-binary -r requirements.txt
COPY . .
# exec, so the stop signal reaches gunicorn and it can finish messages in progress.
CMD exec gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 2 --graceful-timeout 90
