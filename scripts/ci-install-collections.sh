#!/usr/bin/env bash
# Install the collections CI needs: from Ansible Galaxy, or, when that fails,
# the same versions from GitHub. Galaxy was down for hours on 2026-12-26, and
# every pull request was stuck on it.
#
#   scripts/ci-install-collections.sh [directory]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST="${1:-${HOME}/.ansible/collections}"

if ansible-galaxy collection install -r "${ROOT}/requirements-ci.yml" -p "$DEST"; then
    exit 0
fi
echo "::warning::Ansible Galaxy failed, installing the collections from GitHub"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# SECURITY: a tag can be moved, a commit cannot. Git checks that what it got
# belongs to the commit, so GitHub cannot serve anything else for it.
fetch() {
    local dir="${work}/$1" repo="$2" commit="$3"
    [[ "$commit" =~ ^[0-9a-f]{40}$ ]] || { echo "$1: not a full commit: ${commit}" >&2; return 1; }
    git init -q "$dir"
    git -C "$dir" fetch -q --depth 1 "https://github.com/${repo}.git" "$commit"
    git -C "$dir" checkout -q --detach "$commit"
}

names=()
pids=()
while read -r name _ repo commit; do
    [[ -z "$name" || "$name" == \#* ]] && continue
    fetch "$name" "$repo" "$commit" &
    names+=("$name")
    pids+=("$!")
done < "${ROOT}/requirements-ci-github.txt"
(( ${#names[@]} )) || { echo "requirements-ci-github.txt lists nothing" >&2; exit 1; }
for pid in "${pids[@]}"; do wait "$pid"; done

# --no-deps: looking up dependencies needs Galaxy. The list already has them.
ansible-galaxy collection install --no-deps --force -p "$DEST" "${names[@]/#/${work}/}"
