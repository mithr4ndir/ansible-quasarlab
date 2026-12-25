#!/usr/bin/env bash
# Start the OpenVAS containers for a scan, or stop them after it. Runs as root
# around openvas-scan, so the scan itself needs no access to Docker, which
# would be the same as root.
set -euo pipefail

COMPOSE="${OPENVAS_COMPOSE_FILE:-/opt/openvas/compose.yaml}"
SWAP="${OPENVAS_SWAP_FILE:-/var/lib/openvas.swap}"
PASSWORD_FILE="${PASSWORD_FILE:?}"
SCANNER_USER="${SCANNER_USER:?}"

compose() { docker compose --progress quiet -f "$COMPOSE" "$@"; }

case "${1:-}" in
    start)
        # Last week's tests are better than no scan. The scan refuses tests
        # that are too old, so a feed that stays broken does get noticed.
        compose pull --quiet vulnerability-tests notus-data data-objects report-formats \
            || echo "could not update the tests, using the ones that are here" >&2
        # Room for the web pages Redis keeps. Still on if the last stop was cut short.
        swapon --show=NAME --noheadings | grep -qxF "$SWAP" || swapon "$SWAP"
        compose up --detach

        # A new password for every run. gvmd starts out with admin/admin.
        password="$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')"
        for _ in $(seq 60); do
            if compose exec -T -u gvmd gvmd gvmd --user=admin --new-password="$password" >/dev/null 2>&1; then
                install -m 0600 -o "$SCANNER_USER" -g "$SCANNER_USER" /dev/null "$PASSWORD_FILE"
                printf '%s\n' "$password" > "$PASSWORD_FILE"
                exit 0
            fi
            sleep 5
        done
        echo "gvmd did not accept a new password within 5 minutes" >&2
        exit 1
        ;;
    stop)
        compose stop --timeout 15
        rm -f "$PASSWORD_FILE"
        if swapon --show=NAME --noheadings | grep -qxF "$SWAP"; then swapoff "$SWAP"; fi
        # Every feed update leaves the previous image behind, over 2 GB a week.
        docker image prune --force >/dev/null
        ;;
    *)
        echo "usage: openvas-stack start|stop" >&2
        exit 2
        ;;
esac
