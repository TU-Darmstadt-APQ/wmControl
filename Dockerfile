FROM alpine:3.24.4 AS builder

# Install the build dependencies
RUN COLOUR='\e[1;93m' && \
  echo -e "${COLOUR}Installing build dependencies...\e[0m" && \
  apk --no-cache add --virtual=build-dependencies \
    py3-pip && \
  echo -e "${COLOUR}Done.\e[0m"

# Define the python virtual environment. This will be copied to the worker later
ENV VIRTUAL_ENV=/opt/venv
RUN python3 -m venv $VIRTUAL_ENV
ENV PATH="$VIRTUAL_ENV/bin:$PATH"

# Only copy the requirements here, so that the (slow) dependency layer is reused from the build cache as long as the
# requirements do not change.
COPY requirements.txt /tmp/requirements.txt
RUN COLOUR='\e[1;93m' && \
  echo -e "${COLOUR}Installing HighFinesse SCPI server dependencies...\e[0m" && \
  pip install -r /tmp/requirements.txt && \
  echo -e "${COLOUR}Done.\e[0m"

FROM alpine:3.24.4
LABEL maintainer="Patrick Baus <patrick.baus@physik.tu-darmstadt.de>"
LABEL description="HighFinesse Wavemeter SCPI deamon."

ARG WORKER_USER_ID=5555

# Upgrade installed packages,
# add a user called `worker`
# Then install Python dependency
RUN apk --no-cache upgrade && \
    addgroup -g ${WORKER_USER_ID} worker && \
    adduser -D -u ${WORKER_USER_ID} -G worker worker && \
    apk --no-cache add python3

COPY --from=builder /opt/venv /opt/venv

# Enable venv
ENV PATH="/opt/venv/bin:$PATH"

# The application is taken from the build context (see .dockerignore for the files, that are left out) instead of
# cloning the repository. This way the image always contains exactly the revision that is being built.
COPY --chown=worker:worker . /app

USER worker

# Python is started directly (exec form) and therefore runs as PID 1. It has no handler for SIGTERM, which the kernel
# then ignores for PID 1, but it turns SIGINT into a KeyboardInterrupt, which shuts down the daemon. Make `docker stop`
# send SIGINT, so the container does not have to be killed after the stop timeout.
STOPSIGNAL SIGINT

CMD ["python3", "-OO", "-u", "/app/server.py"]
