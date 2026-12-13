#!/usr/bin/env bash
#
# Create a wrapper's run log so that only its owner and the adm group can read it.
#
# The log holds full `ansible-playbook --diff` output. A task that forgets
# no_log prints its secret there, and until 2026-12-12 any local user could read
# it (#262). no_log on the task is the fix; this limits the next mistake.
#
# The group is adm because Vector tails this directory and is a member.

# prepare_run_log DIR FILE
prepare_run_log() {
    local dir="$1" file="$2"

    mkdir -p "$dir" || return 1
    # Not fatal: a missing group costs log shipping, and the modes below still
    # keep the log private. Before the chmod, so Vector never loses access.
    chgrp adm "$dir" 2>/dev/null \
        || echo "WARNING: could not set group adm on ${dir}; Vector cannot ship these logs" >&2
    # setgid, so each log inherits adm instead of the caller's own group.
    chmod 2750 "$dir" || return 1
    # Restrict before the first write. The umask stays inside the subshell:
    # ansible-playbook inherits the wrapper's, and command-center1 is also a
    # managed host, where it would change the mode of files tasks create.
    (umask 0027 && : >> "$file") || return 1
    chmod 0640 "$file"
}
