#!/bin/bash
# Live snapshots and frozen submissions go to stdout. Standalone Harbor tasks
# collect the same patch into the verifier's artifact directory.
set -eu
limit=$1

capture_patch() {
    local base=$1
    # Use a private index and Git directory. Keep the image's exclusions, but
    # ignore configuration in the working tree and the user's home directory.
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    mkdir -p "$tmp/git/refs" "$tmp/git/objects"
    printf 'ref: refs/heads/main\n' > "$tmp/git/HEAD"
    if [ -f .git/info/exclude ]; then
        mkdir "$tmp/git/info"
        ln -s "$PWD/.git/info/exclude" "$tmp/git/info/exclude"
    fi
    export HOME="$tmp" XDG_CONFIG_HOME="$tmp" GIT_DIR="$tmp/git" GIT_WORK_TREE="$PWD"
    export GIT_ALTERNATE_OBJECT_DIRECTORIES="$PWD/.git/objects"
    export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
    git read-tree "$base"
    git add -A
    git diff --cached --binary --no-renames --no-ext-diff --no-textconv "$base" -- | head -c "$limit"
    rc=${PIPESTATUS[0]}
    # head closes the pipe on an oversized patch. The verifier rejects that extra byte.
    [[ $rc == 0 || $rc == 141 ]]
}

if [[ $2 == --collect ]]; then
    cd /work/repo
    patch=/logs/artifacts/submission.patch
    temp=/logs/artifacts/.submission.patch.tmp
    rm -f "$patch" "$temp"
    umask 022
    base=$(cat /etc/timesense-base)
    capture_patch "$base" > "$temp"
    mv "$temp" "$patch"
else
    capture_patch "$2"
fi
