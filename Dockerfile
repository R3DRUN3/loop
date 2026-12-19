FROM python:3.13-slim
WORKDIR /srv
COPY app/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/loopkit ./loopkit
ENV PYTHONUNBUFFERED=1
USER 10001:10001
CMD ["python", "-m", "loopkit.graphd"]
