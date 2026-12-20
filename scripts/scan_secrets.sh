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
gitleaks_bin="$("${here}/install_gitleaks.sh")"
if [ ! -x "$gitleaks_bin" ]; then
  echo "pinned gitleaks was not installed" >&2
  exit 2
fi

hist="$(mktemp)"
tree="$(mktemp)"
hist_err="$(mktemp)"
tree_err="$(mktemp)"
scan_dir="$(mktemp -d)"
file_list="$(mktemp)"
trap 'rm -f "$hist" "$tree" "$hist_err" "$tree_err" "$file_list"; rm -rf "$scan_dir"' EXIT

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
  >/dev/null 2>"$hist_err"
hist_status=$?
"$gitleaks_bin" detect \
  --source "$scan_dir" \
  --no-git \
  --redact \
  --report-format json \
  --report-path "$tree" \
  --exit-code 1 \
  >/dev/null 2>"$tree_err"
tree_status=$?
set -e

report_has_findings() {
  python3 - "$1" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
if not path.is_file() or path.stat().st_size == 0:
    raise SystemExit(1)
data = json.loads(path.read_text(encoding='utf-8'))
raise SystemExit(0 if isinstance(data, list) and data else 1)
PY
}

# A crash, bad flag, or git error leaves no finding report. Show that stderr.
# --redact keeps secret values out of it. Finding reports stay summarized.
if [ "$hist_status" -ne 0 ] && ! report_has_findings "$hist"; then
  cat "$hist_err" >&2
fi
if [ "$tree_status" -ne 0 ] && ! report_has_findings "$tree"; then
  cat "$tree_err" >&2
fi

python3 "${here}/summarize_gitleaks.py" \
  --label history --status "$hist_status" --report "$hist"
python3 "${here}/summarize_gitleaks.py" \
  --label working-tree --status "$tree_status" --report "$tree"

if [ "$hist_status" -ne 0 ] || [ "$tree_status" -ne 0 ]; then
  exit 1
fi
