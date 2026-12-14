# syntax=docker/dockerfile:1
FROM cgr.dev/chainguard/python:latest-dev@sha256:770967807b8a7425e6e5eddd9ba71209adb4daa43ce42cdc3da798c5fe38e220 AS builder
USER root
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir --target=/opt/python -r requirements.txt
COPY healthcare_ops_mcp ./healthcare_ops_mcp

FROM cgr.dev/chainguard/python:latest@sha256:e2b394f10b8db6a3c7952c75d9aea097e8137db4c3fe21441e5c51ac015db02c AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/opt/python PORT=8080
WORKDIR /app
COPY --from=builder --chown=65532:65532 /opt/python /opt/python
COPY --from=builder --chown=65532:65532 /app /app
USER 65532
EXPOSE 8080
CMD ["-m", "healthcare_ops_mcp.server"]

