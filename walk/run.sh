#!/bin/bash
# Walk the Studio GUI: start a published image with a seeded home, drive it
# with Playwright, stop it.
#
#   IMAGE          image to walk (default: ghcr.io/pegasus-isi/studio-webapp:develop)
#   PORT           host port (default: 8898, away from a dev instance on 8888)
#   KEEP=1         leave the container and its home up afterwards, to look around
#   PULL=0         do not pull first (default pulls, so the walk sees what a
#                  user spawning today would get)
#   WALK_ARGS      extra arguments for `playwright test`
#
# Exit status is Playwright's. report/results.json and report/html hold the
# findings; report/container.log is the container's own log for the same run,
# which is where a 500 seen in the browser is explained.
set -uo pipefail
cd "$(dirname "$0")"

IMAGE="${IMAGE:-ghcr.io/pegasus-isi/studio-webapp:develop}"
PORT="${PORT:-8898}"
NAME="studio-walk-$$"
USER="${USER:-$(id -un)}"
HOME_DIR="$PWD/.home"

[ "${PULL:-1}" = "1" ] && docker pull -q --platform linux/amd64 "$IMAGE"

rm -rf "$HOME_DIR" report
mkdir -p "$HOME_DIR" report
python3 seed_home.py "$HOME_DIR" --container-home "/home/$USER" > report/seeded.json

cleanup() {
    docker logs "$NAME" > report/container.log 2>&1 || true
    if [ "${KEEP:-0}" = "1" ]; then
        echo "Left running: http://127.0.0.1:$PORT  (docker rm -f $NAME to stop)"
    else
        docker rm -f "$NAME" > /dev/null 2>&1 || true
    fi
}
trap cleanup EXIT

# No core files. Under amd64 emulation (an Apple Silicon laptop) opencode dies
# in QEMU and leaves a 10 GB core in the mounted home each time supervisord
# restarts it, which filled the disk on the first walk. Harmless on amd64.
IMAGE="$IMAGE" PORT="$PORT" NAME="$NAME" DETACH=1 STUDIO_HOME="$HOME_DIR" \
    EXTRA_DOCKER_ARGS="--ulimit core=0 ${EXTRA_DOCKER_ARGS:-}" \
    ../local-test-instance.sh > report/start.log 2>&1 || { cat report/start.log; exit 2; }

# Up means the API answers through nginx, not that the port is open: nginx
# listens long before uvicorn and Next.js do, and answers 502 until then.
echo "Waiting for $IMAGE on :$PORT"
for i in $(seq 1 120); do
    if curl -fsS -o /dev/null "http://127.0.0.1:$PORT/api/health" \
        && curl -fsS -o /dev/null "http://127.0.0.1:$PORT/home"; then
        up=1; break
    fi
    sleep 3
done
if [ "${up:-0}" != "1" ]; then
    echo "Studio did not come up within 6 minutes" >&2
    exit 2
fi

docker inspect --format '{{.Image}}' "$NAME" > report/image-digest.txt

# Playwright from its own image when the host has no Node (a submit host, a
# CI runner without setup-node): same browser build everywhere, nothing to
# install. The tag must match @playwright/test in package.json. Host network,
# so localhost is the Studio just started.
if [ "${PLAYWRIGHT_DOCKER:-auto}" = "1" ] || { [ "${PLAYWRIGHT_DOCKER:-auto}" = "auto" ] && ! command -v npx > /dev/null; }; then
    PW_VERSION=$(sed -n 's/.*"@playwright\/test": *"\([0-9.]*\)".*/\1/p' package.json)
    # shellcheck disable=SC2086
    docker run --rm --network host --ipc host -u "$(id -u):$(id -g)" \
        -e HOME=/tmp -e CI=1 -e WALK_BASE_URL="http://127.0.0.1:$PORT" \
        -e WALK_TIMEOUT_MS -e WALK_EXPECT_MS \
        -v "$PWD:/walk" -w /walk "mcr.microsoft.com/playwright:v${PW_VERSION}-noble" \
        sh -c "npm ci --no-audit --no-fund > /dev/null && npx playwright test ${WALK_ARGS:-}"
else
    [ -d node_modules ] || npm ci --no-audit --no-fund
    # shellcheck disable=SC2086
    WALK_BASE_URL="http://127.0.0.1:$PORT" npx playwright test ${WALK_ARGS:-}
fi
