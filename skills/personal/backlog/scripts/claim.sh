#!/bin/sh
# claim.sh <ticket id> [<old head>]
# Creates the branch agent/<ticket id> on origin, or moves it on from <old head>.
# Git accepts only one of several simultaneous attempts, so exit 0 means the ticket is yours.
set -eu
case "${1:-}" in '' | *[!A-Za-z0-9_-]*) echo "usage: claim.sh <ticket id> [<old head>]" >&2; exit 64 ;; esac
branch=refs/heads/agent/$1
git fetch --quiet origin
base=${2:-$(git ls-remote origin HEAD | cut -f1)}
# Without random text, two claims made in the same second could be the same commit, and both succeed.
token=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
[ ${#token} -eq 32 ]
commit=$(git commit-tree "$base^{tree}" -p "$base" -m "Claim $1" -m "$token")
git push --porcelain --force-with-lease="$branch:${2:-}" origin "$commit:$branch"
echo "claimed $1 at $commit"
