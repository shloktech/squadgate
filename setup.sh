#!/usr/bin/env bash
# Brings squadgate up on this computer. It needs Docker and the internet, nothing else: no Python, no packages.
#
#   bash setup.sh        (Windows: in Git Bash)
#
# It builds the image, creates a place for the data, starts the application and waits until it answers.
# Run it again at any time, for example after a change to the code. The data stays.
set -euo pipefail
cd "$(dirname "$0")"

URL=http://127.0.0.1:8090   # deploy/compose.yaml sets the port
COMPOSE="docker compose --file deploy/compose.yaml"

step() { printf '\n=== %s\n' "$1"; }
fail() { printf '\nFAIL  %s\n' "$1" >&2; exit 1; }
answers() { docker version --format '{{.Server.Version}}' >/dev/null 2>&1; }

pip_settings() {   # where Python packages come from, if this computer does not use the public PyPI. Only the build sees it
    echo "[global]"
    if [ -n "${PIP_INDEX_URL:-}" ]; then
        echo "index-url = $PIP_INDEX_URL"
        [ -z "${PIP_TRUSTED_HOST:-}" ] || echo "trusted-host = $PIP_TRUSTED_HOST"
        return
    fi
    for file in "${PIP_CONFIG_FILE:-}" "${APPDATA:-}/pip/pip.ini" "$HOME/pip/pip.ini" "${PROGRAMDATA:-}/pip/pip.ini" \
                "$HOME/.config/pip/pip.conf" "$HOME/.pip/pip.conf" "$HOME/Library/Application Support/pip/pip.conf" /etc/pip.conf; do
        if [ -f "$file" ] && grep -qE '^ *index-url *=' "$file"; then
            tr -d '\r' < "$file" | grep -E '^ *(index-url|extra-index-url|trusted-host) *=' | sed 's/^ *//'
            return
        fi
    done
}

step "Check Docker"
[ -f deploy/Dockerfile ] || fail "deploy/Dockerfile is not here. Keep setup.sh in the squadgate folder and run it there"
command -v docker >/dev/null || fail "Docker is not installed. Get it at https://docs.docker.com/get-docker/ and run this script again"
if ! answers && docker desktop version >/dev/null 2>&1; then
    echo "Docker Desktop is not running. Starting it, this can take a minute or two ..."
    docker desktop start || true
    for _ in $(seq 60); do if answers; then break; fi; sleep 2; done
fi
if ! answers; then
    docker version 2>&1 >/dev/null | tail -n 1 >&2 || true
    fail "Docker does not answer. Start it (Docker Desktop, or on Linux: sudo systemctl start docker) and run this script again"
fi
[ "$(docker version --format '{{.Server.Os}}')" = linux ] || fail "Docker is set to Windows containers. Choose \"Switch to Linux containers\" in the menu of Docker Desktop"
docker compose version >/dev/null 2>&1 || fail "Docker Compose is missing: https://docs.docker.com/compose/install/"
docker buildx version >/dev/null 2>&1 || fail "Docker Buildx is missing: https://docs.docker.com/build/install-buildx/"
echo "Docker $(docker version --format '{{.Server.Version}}') is ready"

step "Build the image (a few minutes the first time)"
before=$(docker image ls --quiet squadgate:latest)
PIP_SETTINGS=$(pip_settings) docker build --file deploy/Dockerfile --target app --tag squadgate:latest \
    --build-arg "VERSION=$(date +%Y%m%d-%H%M%S)" --secret id=pip,env=PIP_SETTINGS . ||
    fail "the image cannot be built. Is there an internet connection? In a company network that blocks PyPI, set PIP_INDEX_URL to the address of the company's registry"

step "Start the application"
mkdir -p var/inbox                                    # the one folder of this computer that the application sees
docker volume create squadgate-data >/dev/null        # keeps what is there already
if ! $COMPOSE up --detach --remove-orphans --wait --wait-timeout 120; then
    $COMPOSE logs --no-log-prefix --tail 20 || true
    fail "the application does not start. If it says that the port is in use, stop the other program on port 8090"
fi
# the image that the new one has replaced, unless it has another name as well
if [ -n "$before" ] && [ "$(docker image inspect --format '{{len .RepoTags}}' "$before" 2>/dev/null)" = 0 ]; then
    docker image rm "$before" >/dev/null 2>&1 || true
fi

cat <<END

PASS  squadgate is running at $URL

Open it, choose "Guided demo" and press the first button: it creates the practice data.

  stop it          $COMPOSE stop
  start it again   $COMPOSE start
  remove it        $COMPOSE down          (the data stays in the Docker volume squadgate-data)
END

if [ -t 1 ]; then   # somebody is looking: open the page for them
    case "$(uname -s)" in
        Darwin) open "$URL" ;;
        MINGW* | MSYS* | CYGWIN*) start "" "$URL" ;;
        *) if command -v xdg-open >/dev/null; then xdg-open "$URL" ; fi ;;
    esac >/dev/null 2>&1 || true
fi
