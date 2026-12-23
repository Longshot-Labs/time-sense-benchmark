#!/bin/sh
# The host accepts only the original, clean, offline checkout.
set -eu

test "$(id -u)" = 1000
test -w .
test ! -e /tests
test ! -e /solution
test ! -e /var/run/docker.sock
routes=$(tail -n +2 /proc/net/route)
test -z "$routes"
test "$(git rev-list --count HEAD)" = 1
base=$(git rev-parse HEAD)
test "$base" = "$(cat /etc/timesense-base)"
test -r /etc/timesense-env.sh
remotes=$(git remote)
status=$(git status --porcelain)
test -z "$remotes"
test -z "$status"
test -z "$(env | cut -d= -f1 | grep -iE 'TOKEN|CREDENTIAL|SECRET|API_KEY')"
printf '%s\n' "$base"
