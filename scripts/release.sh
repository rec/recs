#!/usr/bin/env bash
set -euo pipefail

part="${1:-patch}"

if [[ "$part" != "patch" && "$part" != "minor" && "$part" != "major" ]]; then
  echo "usage: scripts/release.sh [patch|minor|major]" >&2
  exit 2
fi

build_root="${TMPDIR:-${TEMP:-${TMP:-/tmp}}}/recs-release-build"
mkdir -p "$build_root"
log="$build_root/step.log"

run_release_step() {
  local description="$1"
  local status
  shift
  if "$@" >"$log" 2>&1; then
    printf '%s complete\n' "$description"
  else
    status=$?
    printf '%s failed (exit %s)\n' "$description" "$status" >&2
    cat "$log" >&2
    exit "$status"
  fi
}

check_clean_tree() {
  local changes
  changes="$(git status --porcelain)" || return
  if [[ -n "$changes" ]]; then
    printf '%s\n%s\n' "$1" "$changes" >&2
    return 1
  fi
}

check_release() {
  local branch status
  check_clean_tree "release requires a clean working tree" || return
  branch="$(git branch --show-current)" || return
  if [[ "$branch" != "main" ]]; then
    echo "release must run from main, not ${branch:-detached HEAD}" >&2
    return 1
  fi
  target_version="$(uv version --bump "$part" --dry-run --short)" || return
  tag="v$target_version"
  if git rev-parse --verify --quiet "$tag" >/dev/null; then
    echo "tag already exists: $tag" >&2
    return 1
  fi
  if git ls-remote --exit-code --tags origin "refs/tags/$tag"; then
    echo "remote tag already exists: $tag" >&2
    return 1
  else
    status=$?
    # git ls-remote --exit-code returns 2 when no refs match.
    if [[ "$status" != "2" ]]; then
      return "$status"
    fi
  fi
}

check_python_syntax() {
  local version
  version="$(cat .python-version)" || return
  find install test recs -name '*.py' -exec uv run pyupgrade --py"${version//./}"-plus {} +
}

bump_release_version() {
  local version
  uv version --bump "$part" --no-sync || return
  version="$(uv version --short)" || return
  if [[ "$version" != "$target_version" ]]; then
    echo "version changed after dry run: expected $target_version, got $version" >&2
    return 1
  fi
}

run_release_step "Release preflight" check_release
run_release_step "Tests" uv run pytest
run_release_step "Lint" uv run ruff check --fix --select B,E,F,I recs install test*
run_release_step "Formatting check" uv run ruff format --check recs install test*
run_release_step "Type check" uv run ty check recs
run_release_step "Python upgrade check" check_python_syntax
run_release_step "Diff check" git diff --check
run_release_step "Working tree check" check_clean_tree "release verification changed the working tree"

repo_root="$PWD"
run_release_step "Recs build in $build_root/dist" uv run --with pyinstaller --with pillow pyinstaller \
  --noconfirm \
  --distpath "$build_root/dist" \
  --workpath "$build_root/build" \
  --specpath "$build_root" \
  --windowed \
  --disable-windowed-traceback \
  --name Recs \
  --hidden-import recs.ui.gui_child \
  --hidden-import _sounddevice \
  --hidden-import _soundfile \
  --collect-binaries _sounddevice_data \
  --collect-binaries _soundfile_data \
  --add-data "$repo_root/recs:recs" \
  --add-data "$repo_root/README.md:README.md" \
  --add-data "$repo_root/packaging/README-WINDOWS.txt:README-WINDOWS.txt" \
  --add-data "$repo_root/packaging/README-MACOS.txt:README-MACOS.txt" \
  --add-data "$repo_root/packaging/README-LINUX.txt:README-LINUX.txt" \
  install/pyinstaller_entrypoint.py

if [[ "$(uname)" == "Darwin" ]]; then
  run_release_step "Recs.app signing" codesign --force --deep --sign - "$build_root/dist/Recs.app"
fi

run_release_step "Version bump to $target_version" bump_release_version
run_release_step "Release file staging" git add pyproject.toml uv.lock
run_release_step "Release $tag commit" git commit -m "Release $tag"
run_release_step "Release commit push" git push
run_release_step "Tag $tag creation" git tag "$tag"
run_release_step "Tag $tag push" git push origin "$tag"
