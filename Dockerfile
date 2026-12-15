# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

ARG PYTHON_IMAGE=python:3.12-slim-bookworm

FROM ${PYTHON_IMAGE} AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build
RUN python -m venv /opt/venv

COPY . .

RUN /opt/venv/bin/python -m pip install .


FROM ${PYTHON_IMAGE} AS runtime

LABEL org.opencontainers.image.title="CodeCoverageAgent" \
      org.opencontainers.image.description="Static API coverage of C and C++ projects: which public APIs the tests reach, from a CodeGraph call graph. Web application with an AI Intake Agent." \
      org.opencontainers.image.source="https://github.com/qualcomm/code-coverage-agent" \
      org.opencontainers.image.licenses="BSD-3-Clause-Clear"

ENV DEBIAN_FRONTEND=noninteractive \
    PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/data/home \
    COVERAGE_AGENT_DATA_DIR=/data \
    COVERAGE_AGENT_CODEGRAPH_EXECUTABLE=/opt/codegraph/codegraph \
    COVERAGE_AGENT_HOST=0.0.0.0 \
    COVERAGE_AGENT_PORT=8080

RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /data/home /workspace /opt/codegraph \
    && chown -R app:app /data /workspace

COPY --from=builder /opt/venv /opt/venv

WORKDIR /workspace
USER app

EXPOSE 8080

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=4 \
    CMD ["python", "-c", "import os, urllib.request; port = os.environ.get('COVERAGE_AGENT_PORT', '8080'); urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health', timeout=3).read()"]

ENTRYPOINT ["codecoverage-agent"]
CMD ["serve"]
