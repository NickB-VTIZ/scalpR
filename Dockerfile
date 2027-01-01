FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data TZ=Europe/Brussels
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && mkdir -p /data
COPY app/ .
COPY package.json .
EXPOSE 8088
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8088/')"
# 1 worker is verplicht: meerdere workers = meerdere engines = dubbele orders
CMD ["gunicorn", "-w", "1", "--threads", "8", "-b", "0.0.0.0:8088", "--access-logfile", "-", "server:app"]
