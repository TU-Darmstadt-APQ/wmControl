# syntax=docker/dockerfile:1
# The tag is pinned by digest, so a build always starts from the reviewed base image. Dependabot (docker ecosystem)
# opens a pull request for a new Alpine release or a rebuilt image.
FROM alpine:3.24.4@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf AS base
# The UID and GID of the unprivileged user can be changed at build time
ARG WORKER_USER_ID=5555
ENV APP_USER=worker \
    APP_USER_ID=${WORKER_USER_ID} \
    WORK_DIR=/app \
    VIRTUAL_ENV=/opt/venv \
    PYTHON_VERSION=3.14.10 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
ENV PATH="$VIRTUAL_ENV/bin:$PATH"

# Minimal Python from Alpine's repos (shared by all stages), pinned via apk's
# fuzzy match ("~="): 3.14 -> any 3.14.x, 3.14.2 -> 3.14.2-rN only.
# PYTHON_VERSION is bumped to the latest patch by the "Update Python version" workflow.
# The venv symlinks to /usr/bin/python3, so every stage needs this same package.
RUN apk --no-cache upgrade \
    && apk --no-cache add "python3~=${PYTHON_VERSION}"

# ============================================
# Stage 1: Build stage
# ============================================
FROM base AS builder

# Install build dependencies
RUN apk add --no-cache py3-pip

# Create virtual environment WITHOUT pip/setuptools. Packages are installed from
# the builder's system pip via `pip --python`, so the venv never contains pip.
RUN python3 -m venv --without-pip $VIRTUAL_ENV

# Install the runtime dependencies first, so this layer stays cached as long as requirements.txt does not change.
# They come from the hash-pinned requirements.txt, so a build installs exactly the reviewed files.
COPY requirements.txt ${WORK_DIR}/
WORKDIR ${WORK_DIR}
RUN --mount=type=cache,target=/root/.cache/pip,sharing=locked \
    pip --python $VIRTUAL_ENV/bin/python install --require-hashes -r requirements.txt

# Application code. It is taken from the build context (see .dockerignore for the files, that are left out), so the
# image always contains exactly the revision that is being built.
COPY . ${WORK_DIR}

# ============================================
# Stage 2: Test stage
# ============================================
FROM builder AS test

# Test the code against the venv in a copy, so pytest never lands in the
# production image. Runs once per target platform.
# The test files are passed explicitly, because not all of them are called test_*.py.
RUN --mount=type=cache,target=/root/.cache/pip,sharing=locked \
    cp -a $VIRTUAL_ENV /tmp/venv-test \
    && pip --python /tmp/venv-test/bin/python install --group test \
    && /tmp/venv-test/bin/python -m pytest --exitfirst testing/*.py \
    && touch /tmp/tests-passed

# ============================================
# Stage 3: Production stage
# ============================================
FROM base AS prod
LABEL maintainer="Patrick Baus <patrick.baus@physik.tu-darmstadt.de>" \
      description="HighFinesse Wavemeter SCPI daemon."

# Add an unprivileged user with a fixed UID/GID (useful for mounted secrets)
RUN addgroup -g ${APP_USER_ID} ${APP_USER} \
    && adduser -D -u ${APP_USER_ID} -G ${APP_USER} ${APP_USER}

# Only build the production image if the tests passed
COPY --from=test /tmp/tests-passed /tmp/tests-passed
# Copy virtual environment from builder
COPY --from=builder $VIRTUAL_ENV $VIRTUAL_ENV
# Copy application code (without tests and repository metadata). It stays owned by root, so the unprivileged runtime
# user can read but not modify it. The daemon does not write to the image, so the container can be run with a read-only
# root filesystem (docker run --read-only).
COPY --from=builder \
     --exclude=testing --exclude=.git --exclude=.github \
     ${WORK_DIR} ${WORK_DIR}
WORKDIR ${WORK_DIR}

# Switch to non-root user
USER ${APP_USER}

# Sends an identification query to the SCPI server of every wavemeter configured via WAVEMETERS
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --start-interval=2s --retries=3 \
    CMD ["python3", "-OO", "healthcheck.py"]

# Python is started directly (exec form) and therefore runs as PID 1. It has no handler for SIGTERM, which the kernel
# then ignores for PID 1, but it turns SIGINT into a KeyboardInterrupt, which shuts down the daemon. Make `docker stop`
# send SIGINT, so the container does not have to be killed after the stop timeout.
STOPSIGNAL SIGINT

CMD ["python3", "-OO", "server.py"]

# ============================================
# Stage 4: Development builder stage
# ============================================
FROM builder AS builder_dev

RUN --mount=type=cache,target=/root/.cache/pip,sharing=locked \
    apk add --no-cache git \
    && pip --python $VIRTUAL_ENV/bin/python install --group dev

# ============================================
# Stage 5: Development stage
# ============================================
FROM base AS dev

RUN apk add --no-cache git \
    && addgroup -g ${APP_USER_ID} ${APP_USER} \
    && adduser -D -u ${APP_USER_ID} -G ${APP_USER} ${APP_USER}

# Copy virtual environment from builder
COPY --from=builder_dev $VIRTUAL_ENV $VIRTUAL_ENV
# Copy application code
COPY --chown=${APP_USER}:${APP_USER} --from=builder_dev ${WORK_DIR} ${WORK_DIR}
WORKDIR ${WORK_DIR}

# Switch to non-root user
USER ${APP_USER}

STOPSIGNAL SIGINT

CMD ["python3", "server.py"]

# ============================================
# Default target: production
# ============================================
FROM prod
