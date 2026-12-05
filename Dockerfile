FROM ghcr.io/astral-sh/uv:0.13.8 AS uv

FROM python:3.12-slim-bookworm AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/iou \
    IOU_LEDGER_DATA_DIR=/data \
    IOU_LEDGER_EXPORT_DIR=/data/exports \
    PATH=/app/.venv/bin:$PATH
RUN useradd --uid 1000 --create-home iou \
    && mkdir -p /data/exports /data/attachments \
    && chown -R 1000:1000 /data
WORKDIR /app

FROM base AS dependencies
ARG VCS_REF=""
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md LICENSE NOTICE ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN if [ -n "$VCS_REF" ]; then \
      python -c 'import json, re, sys; rev = sys.argv[1].strip().lower(); assert re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", rev), f"invalid VCS_REF: {rev!r}"; open("src/iou_ledger/build_identity.json", "w", encoding="utf-8").write(json.dumps({"source_revision": rev}) + "\n")' "$VCS_REF"; \
    fi \
    && uv sync --locked --no-dev --no-editable

FROM base AS runtime
ARG VCS_REF=""
ARG VERSION=""
ARG BUILD_DATE=""
ARG SOURCE_URL="https://github.com/benjamin-di/iou-ledger-server"
LABEL org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.source="${SOURCE_URL}"
COPY --from=dependencies /app/.venv /app/.venv
USER 1000:1000
VOLUME /data
EXPOSE 8000 8080
HEALTHCHECK --interval=60s --timeout=10s --start-period=10s \
    CMD ["iou-ledger", "health"]
ENTRYPOINT ["iou-ledger"]
CMD ["serve"]
