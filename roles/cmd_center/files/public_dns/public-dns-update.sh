#!/usr/bin/env bash
# Reads the DNS key from the shared secret cache and hands it over in the
# environment, never as an argument that `ps` would show.
set -euo pipefail

lib_dir="${PUBLIC_DNS_OP_LIB_DIR:?}"
# shellcheck source=/dev/null
source "$lib_dir/op-killswitch.sh"
# shellcheck source=/dev/null
source "$lib_dir/op-secret-cache.sh"

# Without a key the updater still runs, so the metrics say so.
CF_API_TOKEN="$(cached_op_read cloudflare_dns_token "${PUBLIC_DNS_TOKEN_REF:?}" || true)"
export CF_API_TOKEN
exec python3 "$(dirname "$(readlink -f "$0")")/public-dns-update.py" "$@"
