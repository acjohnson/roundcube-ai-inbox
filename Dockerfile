FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
# tzdata (in requirements.txt) provides the IANA database that
# python:3.12-slim lacks, so zoneinfo / TIMEZONE works in this image.
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Run as non-root
RUN useradd -r -s /usr/sbin/nologin worker
USER worker

CMD ["python", "worker.py"]
