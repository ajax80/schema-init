#!/bin/sh
groups=
for group in video render input audio; do
    if grep -q "^$group:" "${SCHEMA_GROUP:-/etc/group}"; then
        groups="${groups:+$groups,}$group"
    fi
done
[ -n "$groups" ] || exit 0
while IFS=: read -r user password uid rest; do
    case $uid in ""|*[!0-9]*) continue;; esac
    if [ "$uid" -ge 1000 ] && [ "$uid" -lt 65000 ]; then
        usermod -aG "$groups" "$user"
        break
    fi
done < "${SCHEMA_PASSWD:-/etc/passwd}"
exit 0
