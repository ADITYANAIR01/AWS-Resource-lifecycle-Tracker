FROM python:3.15-alpine

RUN adduser -D -s /bin/sh appuser && mkdir -p /data && chown appuser:appuser /data

WORKDIR /home/appuser/poller

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

USER appuser

CMD ["python", "main.py"]
