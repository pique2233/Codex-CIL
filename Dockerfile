FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml README.md /app/
COPY src /app/src

RUN pip install --no-cache-dir .

VOLUME ["/data"]

EXPOSE 8099 1455

CMD ["codextui", "--mode", "daemon", "--data-dir", "/data", "--daemon-host", "0.0.0.0", "--daemon-port", "8099"]
