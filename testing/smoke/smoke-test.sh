#!/usr/bin/env bash
#
# End-to-end smoke test of the production Docker image.
#
# The vendor library (libwlmData.so) is not part of the repository, so a stub of it (wlmData_stub.c) is compiled and
# mounted into the container. The daemon is then queried like a client would do it via the published port.
#
# Usage: testing/smoke/smoke-test.sh [image]
#
# Run it from the repository root. Needs Docker, the image (default: wmcontrol:prod) and the base image of the
# Dockerfile, which is pulled to compile the stub for the C library of the image (musl). Set the environment variable
# STUB_LIBRARY to the path of a compiled stub to skip the compilation.
set -euo pipefail

IMAGE="${1:-wmcontrol:prod}"
CONTAINER="wmcontrol-smoke-test"
PRODUCT_ID=4711
CONTAINER_PORT=5555
# The longest a clean shutdown may take in seconds. Docker kills the container after 10 s.
MAX_STOP_DURATION=5

fail() {
    echo "::error::$*"
    exit 1
}

cleanup() {
    echo "::group::Container logs"
    docker logs "${CONTAINER}" 2>&1 || true
    echo "::endgroup::"
    docker rm -f "${CONTAINER}" > /dev/null 2>&1 || true
    rm -rf "${BUILD_DIR}" || true
}

# Wait until a command succeeds. Usage: wait_for <timeout in s> <description> <command> [arguments]
wait_for() {
    local timeout="$1" description="$2" deadline
    shift 2
    deadline=$((SECONDS + timeout))
    until "$@"; do
        if [ "${SECONDS}" -ge "${deadline}" ]; then
            fail "Timeout while waiting for ${description}"
        fi
        sleep 1
    done
}

log_contains() {
    docker logs "${CONTAINER}" 2>&1 | grep -qF -- "$1"
}

is_healthy() {
    [ "$(docker inspect -f '{{.State.Health.Status}}' "${CONTAINER}")" = "healthy" ]
}

# Send a request to the SCPI server and compare the reply. Usage: expect_reply <request> <expected reply>
expect_reply() {
    local request="$1" expected="$2" reply=""
    exec 3<> "/dev/tcp/127.0.0.1/${PORT}" || fail "Cannot connect to the SCPI server on port ${PORT}"
    printf '%s\n' "${request}" >&3
    IFS= read -r -t 10 reply <&3 || true
    exec 3<&- 3>&-
    reply="${reply%$'\r'}"
    if [ "${reply}" != "${expected}" ]; then
        fail "'${request}' returned '${reply}' instead of '${expected}'"
    fi
    echo "${request} -> ${reply}"
}

BUILD_DIR="$(mktemp -d)"
trap cleanup EXIT

VERSION="$(sed -nE 's/^__version__ = "(.+)"$/\1/p' _version.py)"
[ -n "${VERSION}" ] || fail "Could not read the version from _version.py"
# The stub must be linked against the C library of the image, so it is compiled using the (pinned) base image
BASE_IMAGE="$(sed -nE 's/^FROM ([^ ]+) AS base$/\1/p' Dockerfile)"
[ -n "${BASE_IMAGE}" ] || fail "Could not read the base image from the Dockerfile"
# wmControl/libwlmData.so is a symbolic link to the versioned library, which is not part of the repository and the
# image. Mount the stub at the target of the link.
LIBRARY="$(readlink wmControl/libwlmData.so)"
[ -n "${LIBRARY}" ] || fail "wmControl/libwlmData.so is not a symbolic link"

chmod 0755 "${BUILD_DIR}"
if [ -n "${STUB_LIBRARY:-}" ]; then
    echo "Using the precompiled stub ${STUB_LIBRARY}"
    install -m 0644 "${STUB_LIBRARY}" "${BUILD_DIR}/libwlmData.so"
else
    echo "::group::Compile the stub of the wavemeter library"
    docker run --rm \
        -v "${PWD}/testing/smoke/wlmData_stub.c:/src/wlmData_stub.c:ro" \
        -v "${BUILD_DIR}:/out" \
        "${BASE_IMAGE}" \
        sh -c 'apk add --no-cache gcc musl-dev && gcc -shared -fPIC -Wall -Werror -o /out/libwlmData.so /src/wlmData_stub.c && chmod 0644 /out/libwlmData.so'
    echo "::endgroup::"
fi

echo "Starting the container"
docker rm -f "${CONTAINER}" > /dev/null 2>&1 || true
# The root filesystem is read-only, because the daemon must not write to the image
docker run -d --name "${CONTAINER}" \
    --read-only \
    -e WAVEMETERS="[[${PRODUCT_ID}, null, ${CONTAINER_PORT}]]" \
    -p "127.0.0.1::${CONTAINER_PORT}" \
    -v "${BUILD_DIR}/libwlmData.so:/app/wmControl/${LIBRARY}:ro" \
    "${IMAGE}" > /dev/null

wait_for 30 "the start of the daemon" log_contains "Starting SCPI daemon v${VERSION}..."
wait_for 30 "the SCPI server" log_contains "Serving wavemeter ${PRODUCT_ID} on "
PORT="$(docker port "${CONTAINER}" "${CONTAINER_PORT}/tcp" | sed -nE '1s/^.*:([0-9]+)$/\1/p')"
[ -n "${PORT}" ] || fail "The port of the SCPI server is not published"

echo "Querying the SCPI server on port ${PORT}"
expect_reply '*IDN?' "HIGHFINESSE,WS8,${PRODUCT_ID},7.263"
# Channel 3 has no signal, which is reported as NaN
expect_reply 'MEAS:WAVE? (@1,2,3)' '6.325E-7,7.8025E-7,9.91E+37'
expect_reply 'MEAS:FREQ? (@1)' '4.735E+14'
expect_reply 'MEAS:TEMP?' '23.5'
# Invalid requests are answered with a SCPI error
expect_reply 'MEAS:WAVE? (@0)' '-222,DATA OUT OF RANGE'
expect_reply 'MEAS:WAVE? 1' '-110,COMMAND HEADER ERROR'

echo "Waiting for the health check"
wait_for 60 "the container to become healthy" is_healthy

echo "Checking the privileges of the daemon"
USER_ID="$(docker exec "${CONTAINER}" id -u)"
[ "${USER_ID}" != "0" ] || fail "The daemon runs as root"
if docker exec "${CONTAINER}" sh -c 'test -w /app || test -w /app/server.py || touch /app/smoke-test' 2> /dev/null; then
    fail "The application directory is writable by the daemon (uid ${USER_ID})"
fi
if log_contains "Error while serving client."; then
    fail "The daemon logged an error while serving the clients"
fi

echo "Stopping the container"
START="${SECONDS}"
docker stop "${CONTAINER}" > /dev/null
DURATION=$((SECONDS - START))
EXIT_CODE="$(docker inspect -f '{{.State.ExitCode}}' "${CONTAINER}")"
[ "${EXIT_CODE}" = "0" ] || fail "The daemon exited with code ${EXIT_CODE} (137: killed after the stop timeout)"
[ "${DURATION}" -le "${MAX_STOP_DURATION}" ] || fail "Stopping the daemon took ${DURATION} s"
log_contains "Stopping SCPI daemon..." || fail "The daemon did not shut down cleanly"

echo "The smoke test passed (uid ${USER_ID}, stopped in ${DURATION} s)"
