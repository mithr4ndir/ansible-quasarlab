#!/usr/bin/env bash
# Run ansible-lint or a syntax check of every playbook, without the lab.
#
#   scripts/ci-static-checks.sh syntax
#   scripts/ci-static-checks.sh lint
#
# Both run in a throwaway copy of the tracked files in which each ansible-vault
# file is replaced by an empty mapping. That needs no vault password, and it
# lets the playbooks that load vaulted vars be checked instead of skipped.
# Neither check evaluates variables, so the missing values do not matter.
#
# Nothing here can reach 1Password or Proxmox: the inventory is a static ini
# fixture, the ini plugin is the only one enabled, scripts/vault-pass.sh is
# replaced by a dummy, and the repo's callbacks (the quota gate) are not loaded.
set -euo pipefail

mode="${1:-}"
case "$mode" in
  lint | syntax) ;;
  *)
    echo "usage: $0 lint|syntax" >&2
    exit 2
    ;;
esac

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
tree="$work/tree"
mkdir -p "$tree" "$work/no-callbacks"

# .ansible/ is a vendored copy of collections newer than the control node's.
# Leaving it out keeps the checks on the versions in requirements-ci.yml.
git -C "$repo" ls-files -z -- . ':!.ansible' |
  tar -C "$repo" --null --files-from=- -cf - | tar -C "$tree" -xf -

vaulted=0
while IFS= read -r -d '' file; do
  # Only a file that starts with the header is a vault file. Tests and inline
  # !vault values contain the same text further down and stay as they are.
  # shellcheck disable=SC2016  # a literal header, not a variable
  if [[ "$(head -c 14 "$file" | tr -d '\0')" == '$ANSIBLE_VAULT' ]]; then
    printf -- '---\n{}\n' >"$file"
    vaulted=$((vaulted + 1))
  fi
done < <(find "$tree/group_vars" "$tree/host_vars" "$tree/roles" "$tree/playbooks" -type f -print0)
echo "replaced $vaulted vault file(s) with an empty mapping"

printf '#!/bin/sh\necho not-a-real-password\n' >"$work/vault-pass.sh"
chmod 700 "$work/vault-pass.sh"

export ANSIBLE_INVENTORY="$tree/tests/fixtures/ci-inventory.ini"
export ANSIBLE_INVENTORY_ENABLED=ini
export ANSIBLE_CALLBACK_PLUGINS="$work/no-callbacks"
export ANSIBLE_CALLBACKS_ENABLED=
export ANSIBLE_VAULT_PASSWORD_FILE="$work/vault-pass.sh"
export ANSIBLE_COLLECTIONS_PATH="${ANSIBLE_COLLECTIONS_PATH:-$HOME/.ansible/collections}"

cd "$tree"

if [[ "$mode" == lint ]]; then
  # --offline: use the installed collections, never fetch newer ones.
  ansible-lint --offline --parseable
  exit
fi

checked=0
failed=()
shopt -s nullglob
for playbook in site.yml site.yaml playbooks/*.yml playbooks/*.yaml; do
  [[ -f "$playbook" ]] || continue
  checked=$((checked + 1))
  if output="$(ansible-playbook --syntax-check "$playbook" 2>&1)"; then
    echo "ok      $playbook"
  else
    echo "FAILED  $playbook"
    printf '%s\n' "$output"
    failed+=("$playbook")
  fi
done

echo "$checked playbook(s) checked, ${#failed[@]} failed"
# A glob that matches nothing must not pass.
((checked > 0)) && ((${#failed[@]} == 0))
