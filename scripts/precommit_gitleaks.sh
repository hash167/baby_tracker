#!/bin/sh
# Secret scan for pre-commit, using the checksum-pinned gitleaks binary.
# A normal commit scans staged changes. A clean tree, including
# `pre-commit run --all-files`, scans tracked working-tree files.
# Does not require a Go toolchain. Full history is scanned by scan_secrets.sh.
set -eu
here="$(cd "$(dirname "$0")" && pwd)"
root="$(git rev-parse --show-toplevel)"
gitleaks_bin="$("${here}/install_gitleaks.sh")"
if [ ! -x "$gitleaks_bin" ]; then
  echo "pinned gitleaks was not installed" >&2
  exit 2
fi

scan_tracked_tree() {
  scan_dir="$(mktemp -d)"
  file_list="$(mktemp)"
  trap 'rm -f "$file_list"; rm -rf "$scan_dir"' EXIT
  git -C "$root" ls-files -z --cached > "$file_list"
  python3 - "$root" "$scan_dir" "$file_list" <<'PY'
import shutil
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
scan_dir = Path(sys.argv[2])
raw = Path(sys.argv[3]).read_bytes()
for item in raw.split(b'\0'):
    if not item:
        continue
    relative = item.decode()
    source = root / relative
    if source.is_symlink() or not source.is_file():
        continue
    destination = scan_dir / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination, follow_symlinks=False)
PY
  "$gitleaks_bin" detect \
    --source "$scan_dir" \
    --no-git \
    --redact \
    --exit-code 1
}

staged=0
if ! git diff --cached --quiet; then
  staged=1
fi

# Filenames are passed for `pre-commit run --all-files` when pass_filenames is on.
if [ "$staged" -eq 1 ]; then
  "$gitleaks_bin" git --pre-commit --redact --staged
fi
if [ "$staged" -eq 0 ] || [ "$#" -gt 0 ]; then
  scan_tracked_tree
fi
