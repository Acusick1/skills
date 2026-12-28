#!/bin/sh
# Claim an issue's branch: Git lets one push win, so exit 0 means the issue is yours.
# Prints the claim commit: you hold the issue while it is the branch's newest claim.
#   claim.sh claim    <branch> <start>   create the branch from commit <start>
#   claim.sh resume   <branch> <tip>     continue a branch last seen at commit <tip>
#   claim.sh takeover <branch> <tip>     the same, counted towards the takeover limit
set -eu
kind=$1 branch=$2 parent=$(git rev-parse --verify "$3^{commit}")
case $kind in
  claim) expected= ;;
  resume | takeover) expected=$parent ;;
  *) echo "unknown kind: $kind" >&2; exit 2 ;;
esac
token=$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')  # two claims must never be the same commit
commit=$(git commit-tree "$parent^{tree}" -p "$parent" -m "chore: $kind $branch" -m "Claim $token")
git push --quiet --no-verify --force-with-lease="refs/heads/$branch:$expected" origin "$commit:refs/heads/$branch"
echo "$commit"
