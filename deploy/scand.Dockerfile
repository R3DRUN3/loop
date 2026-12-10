# scand = the loopkit MCP code + the nmap binary. Separate from loopkit:dev so graphd/engine
# stay lean. Runs as root (nmap SYN/UDP need raw sockets; the pod also adds NET_RAW/NET_ADMIN).
FROM python:3.13-slim
WORKDIR /srv
RUN apt-get update && apt-get install -y --no-install-recommends nmap \
 && rm -rf /var/lib/apt/lists/*
COPY app/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/loopkit ./loopkit
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "loopkit.scand"]
