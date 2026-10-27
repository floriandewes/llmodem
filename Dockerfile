# syntax=docker/dockerfile:1

# Build wheels in a throwaway stage so the runtime image has no compilers or
# build tooling. The daemon only needs aiohttp/httpx; Textual is optional.
FROM python:3.12-slim-bookworm AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

WORKDIR /src
COPY pyproject.toml README.md ./
COPY llmodem ./llmodem
RUN pip install --upgrade pip \
    && pip wheel --no-cache-dir --wheel-dir /wheels .


FROM python:3.12-slim-bookworm AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    LLMODEM_DIR=/data \
    LLMODEM_PROXY_HOST=0.0.0.0 \
    LLMODEM_PROXY_PORT=8000 \
    LLMODEM_MANAGEMENT_HOST=0.0.0.0 \
    LLMODEM_MANAGEMENT_PORT=8765 \
    LLMODEM_WEB_HOST=0.0.0.0 \
    LLMODEM_WEB_PORT=8080

# Run as an unprivileged user; /data is the only writable location (config,
# pid/liveness file, daemon log). Named volumes inherit this ownership.
RUN groupadd --system --gid 10001 llmodem \
    && useradd --system --uid 10001 --gid llmodem \
       --home-dir /data --shell /usr/sbin/nologin llmodem \
    && mkdir -p /data \
    && chown -R llmodem:llmodem /data

COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /wheels /wheels
RUN /opt/venv/bin/pip install --no-cache-dir --no-index \
        --find-links=/wheels llmodem \
    && rm -rf /wheels

ENV PATH="/opt/venv/bin:${PATH}"

WORKDIR /data
USER 10001:10001
VOLUME ["/data"]
EXPOSE 8000 8765 8080
STOPSIGNAL SIGTERM

# The daemon health endpoint is ungated; `llmodem status` uses the same
# LLMODEM_DIR/management settings as the container process.
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD llmodem status >/dev/null || exit 1

ENTRYPOINT ["llmodem", "daemon"]
