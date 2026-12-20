#!/bin/sh
# Staged secret scan using the checksum-pinned gitleaks binary.
# Does not require a Go toolchain. Full history is scanned by scan_secrets.sh.
set -eu
here="$(cd "$(dirname "$0")" && pwd)"
"${here}/install_gitleaks.sh" >/dev/null
gitleaks_bin="${GITLEAKS_INSTALL_DIR:-${HOME}/.local/bin}/gitleaks"
if [ ! -x "$gitleaks_bin" ]; then
  echo "pinned gitleaks was not installed at ${gitleaks_bin}" >&2
  exit 2
fi
exec "$gitleaks_bin" git --pre-commit --redact --staged
