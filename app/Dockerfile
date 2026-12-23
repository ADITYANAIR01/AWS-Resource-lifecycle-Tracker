FROM python:3.15-alpine

RUN adduser -D -s /bin/sh appuser && mkdir -p /data && chown appuser:appuser /data

WORKDIR /home/appuser/app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && pip install --no-cache-dir gunicorn==27.0.1

COPY . .

USER appuser

EXPOSE 5000

# Single worker: single-operator dashboard, and it makes the in-process
# remediation locks/rate-limits authoritative. Threads serve concurrency.
CMD ["gunicorn","--bind","0.0.0.0:5000","--workers","1","--threads","4","main:app"]
