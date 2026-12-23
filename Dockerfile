FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PI_DATA_DIR=/data
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN python -m pip install --no-cache-dir '.[fast]' \
    && useradd --create-home --uid 10001 pi \
    && mkdir /data \
    && chown pi:pi /data
USER pi
VOLUME ["/data"]
EXPOSE 8000
ENTRYPOINT ["python", "-m", "pi_calc.service"]
