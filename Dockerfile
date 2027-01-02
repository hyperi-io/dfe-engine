# Project:   dfe-engine
# File:      Dockerfile
# Purpose:   production container image
#
# License:   BUSL-1.1
# Copyright: (c) 2026 HYPERI PTY LIMITED
#
# The runtime stage follows the scalo-py deployment contract, and
# tests/unit/test_deployment/test_contract.py guards it.

# --- Builder stage ---
# One base for both stages, so the runtime glibc is the builder's. The contract's base_image names it too.
ARG BASE_IMAGE=ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd
FROM ${BASE_IMAGE} AS builder

# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# This pin also picks the Python patch release and its OpenSSL.
COPY --from=ghcr.io/astral-sh/uv:0.13.17@sha256:8378047194bd6f361220fb1a9af9cebb3f348ae967f2c7d5997d47fc3dd64fe9 /uv /usr/local/bin/

WORKDIR /app

# uv's default Python directory is under root's home, which the runtime user can't read.
# Bytecode is compiled once here rather than on every cold start.
ENV UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_PYTHON_PREFERENCE=only-managed \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

# Dependencies first, so a source edit does not reinstall them. UV_NO_BUILD=1 fails a
# dependency with no wheel, and only here: uv builds the project itself.
COPY .python-version pyproject.toml uv.lock README.md ./
RUN uv python install --no-bin \
    && UV_NO_BUILD=1 uv sync --frozen --no-dev --no-install-project

COPY src/ src/
# The dfe command builds its tree from it
COPY openapi/openapi.json openapi/
RUN uv sync --frozen --no-dev

# The schema seed bootstrap.py copies on first run (README.md, Configuration), and
# the writable dirs the runtime UID owns. /app/app-config takes the app configs a
# deployment with no chart has the engine render.
RUN /app/.venv/bin/python -c \
    "import dfe_schemas, shutil; shutil.copytree(dfe_schemas.schemas_root(), '/app/schemas-seed')" \
    && mkdir -p /app/schemas /app/config /app/secrets /app/app-config \
    && chown -R 1000:1000 /app/schemas /app/config /app/secrets /app/app-config

# --- Runtime stage ---
FROM ${BASE_IMAGE} AS runtime

LABEL org.opencontainers.image.title="dfe-engine"
LABEL org.opencontainers.image.description="The DFE control plane: an API and CLI that turn operator changes into git commits a deployment runs from."
LABEL org.opencontainers.image.vendor="HYPERI PTY LIMITED"
LABEL org.opencontainers.image.licenses="BUSL-1.1"
LABEL io.hyperi.profile="production"

# Unpinned on purpose: point releases drop superseded versions, so a pin breaks the next rebuild.
# The base has a user called ubuntu at UID 1000, which appuser takes.
# uv's Python looks for /etc/ssl/cert.pem, which callers of ssl.get_default_verify_paths() read.
# The deployment's bootstrap, upgrade and diagnostics scripts run curl inside the container.
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl netbase tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && ln -s certs/ca-certificates.crt /etc/ssl/cert.pem \
    && userdel --remove ubuntu \
    && useradd --create-home --uid 1000 appuser
ARG OCI_SOURCE=""
ARG OCI_REVISION=""
ARG OCI_VERSION=""
ARG OCI_CREATED=""
LABEL org.opencontainers.image.source="${OCI_SOURCE}"
LABEL org.opencontainers.image.revision="${OCI_REVISION}"
LABEL org.opencontainers.image.version="${OCI_VERSION}"
LABEL org.opencontainers.image.created="${OCI_CREATED}"

# The virtualenv's python is a link into /opt/python, so both stages hold it at one path.
COPY --from=builder /opt/python /opt/python
COPY --from=builder /app /app
# The hyperi-ci container build adds /licenses/LICENSE and the Build's dist/THIRD-PARTY-NOTICES to this final stage.
COPY LICENSE COMMERCIAL.md AI-TRAINING-POLICY.md NOTICE /app/
ENV PATH="/app/.venv/bin:$PATH"

# The relative secrets default resolves here, not under an unwritable /.
WORKDIR /app

# DFE_ENGINE_SECRETS_PATH holds a directory path, not a secret value, and the engine and chart read it by name.
# hadolint ignore=DL3064
ENV LANG=C.UTF-8 \
    DFE_CONFIG_DIR=/app/config \
    DFE_ENGINE_SCHEMAS_DIR=/app/schemas \
    DFE_ENGINE_SECRETS_PATH=/app/secrets

USER 1000
# Fails the build, not the container, when the virtualenv links to a Python this image lacks.
RUN python --version

EXPOSE 9090 8000

# 9090 serves health and /metrics, 8000 the API.
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD ["bash", "-c", "exec 3<>/dev/tcp/localhost/9090 && printf 'GET %s HTTP/1.1\\r\\nHost: localhost:9090\\r\\nConnection: close\\r\\n\\r\\n' \"$1\" >&3 && read -r _ code _ <&3 && [[ $code = [23]?? ]]", "health", "/livez"]

ENTRYPOINT ["dfe-engine"]
CMD ["run"]
