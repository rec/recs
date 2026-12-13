#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

# Exercise the release entry point without building, signing or publishing.
cd "$(dirname "${BASH_SOURCE[0]}")/.."
TMPDIR="$(mktemp -d)"
export TMPDIR

git() {
  case "$1" in
    status) ;;
    branch) echo main ;;
    rev-parse) return 1 ;;
    ls-remote)
      if [[ -n "${REMOTE_STATUS:-}" ]]; then
        echo "Remote tag lookup unavailable" >&2
        return "$REMOTE_STATUS"
      fi
      return 2
      ;;
    *) printf 'git %s output\n' "$1" ;;
  esac
}

uv() {
  if [[ "$1" == version ]]; then
    echo 0.0.1
  elif [[ "$2" == --with ]]; then
    echo "PyInstaller analysis"
    echo "PyInstaller diagnostic" >&2
    return "${BUILD_STATUS:-0}"
  else
    printf '%s output\n' "$2"
  fi
}

# Make the signing branch deterministic on every platform.
uname() { echo Darwin; }
codesign() { echo "codesign output" >&2; }
find() { echo "pyupgrade output"; }
export -f git uv uname codesign find

expected="Release preflight complete
Tests complete
Lint complete
Formatting check complete
Type check complete
Python upgrade check complete
Diff check complete
Working tree check complete"
success="$(bash scripts/release.sh 2>&1)"
[[ "$success" == "$expected
Recs build in $TMPDIR/recs-release-build/dist complete
Recs.app signing complete
Version bump to 0.0.1 complete
Release file staging complete
Release v0.0.1 commit complete
Release commit push complete
Tag v0.0.1 creation complete
Tag v0.0.1 push complete" ]]

status=0
failure="$(BUILD_STATUS=17 bash scripts/release.sh 2>&1)" || status=$?
[[ "$status" == 17 ]]
[[ "$failure" == "$expected
Recs build in $TMPDIR/recs-release-build/dist failed (exit 17)
PyInstaller analysis
PyInstaller diagnostic" ]]

status=0
failure="$(REMOTE_STATUS=128 bash scripts/release.sh 2>&1)" || status=$?
[[ "$status" == 128 ]]
[[ "$failure" == "Release preflight failed (exit 128)
Remote tag lookup unavailable" ]]

echo "Release output checks passed"
