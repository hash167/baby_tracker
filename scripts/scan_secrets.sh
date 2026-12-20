#!/bin/sh
# Secret scan of the working tree and of every commit in the clone.
# Usage: scripts/scan_secrets.sh [repo-dir]
# Findings are summarized with secret values redacted. This script does not
# print match text.
set -eu
here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "${here}/.." && pwd)"
if [ "${1:-}" != "" ]; then
  root="$(cd "$1" && pwd)"
fi
# Install the checksum-pinned binary and invoke that path. Do not trust a
# gitleaks that merely happens to be on PATH.
"${here}/install_gitleaks.sh" >/dev/null
gitleaks_bin="${GITLEAKS_INSTALL_DIR:-${HOME}/.local/bin}/gitleaks"
if [ ! -x "$gitleaks_bin" ]; then
  echo "pinned gitleaks was not installed at ${gitleaks_bin}" >&2
  exit 2
fi

hist="$(mktemp)"
tree="$(mktemp)"
scan_dir="$(mktemp -d)"
file_list="$(mktemp)"
trap 'rm -f "$hist" "$tree" "$file_list"; rm -rf "$scan_dir"' EXIT

# Working-tree scan covers tracked files and untracked files that are not
# gitignored. Copy them so gitleaks --no-git does not read .env, .venv,
# node_modules, or other ignored paths.
git -C "$root" ls-files -z --cached --others --exclude-standard > "$file_list"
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

set +e
# No --log-opts: gitleaks' default is `git log -p --full-history --all`,
# which walks every commit in the clone. A custom log opt replaces that.
"$gitleaks_bin" detect \
  --source "$root" \
  --redact \
  --report-format json \
  --report-path "$hist" \
  --exit-code 1 \
  >/dev/null 2>&1
hist_status=$?
"$gitleaks_bin" detect \
  --source "$scan_dir" \
  --no-git \
  --redact \
  --report-format json \
  --report-path "$tree" \
  --exit-code 1 \
  >/dev/null 2>&1
tree_status=$?
set -e

python3 "${here}/summarize_gitleaks.py" \
  --label history --status "$hist_status" --report "$hist"
python3 "${here}/summarize_gitleaks.py" \
  --label working-tree --status "$tree_status" --report "$tree"

if [ "$hist_status" -ne 0 ] || [ "$tree_status" -ne 0 ]; then
  exit 1
fi
