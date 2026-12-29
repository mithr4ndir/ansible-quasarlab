#!/usr/bin/env bash
# Put the GitHub token in the shared secret cache, where the service reads it.
# Runs before each service start. A fresh cache costs no 1Password read, and a
# failure only means that results are not shown on GitHub.
#
# Usage: fetch-token.sh LIB_DIR SLUG OP_REFERENCE
set -uo pipefail

lib_dir="$1" slug="$2" reference="$3"
# shellcheck source=/dev/null
source "${lib_dir}/op-killswitch.sh" && source "${lib_dir}/op-secret-cache.sh" || exit 1
OP_SERVICE_ACCOUNT_TOKEN="$(cat ~/.config/op/service-account-token 2>/dev/null || true)"
export OP_SERVICE_ACCOUNT_TOKEN
cached_op_read "$slug" "$reference" > /dev/null
