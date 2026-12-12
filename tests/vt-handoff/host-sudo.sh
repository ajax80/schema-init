# shellcheck shell=bash
# Host-side sudo over ssh for the rig scripts; source after defining g().
# The password travels only on ssh's stdin: never in an argv on the host or
# the guest, never spliced into command text. Each argument is single-quoted
# for the remote shell, so boundaries, empty strings and metacharacters survive.
sq() { local a s=; for a in "$@"; do s+=" '${a//\'/\'\\\'\'}'"; done; printf '%s' "${s# }"; }
# -k makes sudo read the line even with a cached timestamp; under NOPASSWD it
# may still leave it unread, so the command gets </dev/null and never sees it.
sg() { printf '%s\n' "$PASS" | g "sudo -k -S -p '' sh -c 'exec \"\$@\" </dev/null' sh $(sq "$@")"; }
# ssh-copy-id via sshpass -e: the password leaves argv for the environment of
# sshpass and whatever it starts (env is inherited, so not a secret store).
copy_id() { SSHPASS=$PASS sshpass -e ssh-copy-id "$@"; }
