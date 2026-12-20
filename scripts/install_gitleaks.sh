#!/bin/sh
# Install pinned gitleaks into a project cache. Verifies the release tarball
# and the extracted binary. Reuses a cached binary only when its SHA-256 matches
# the pinned value. Does not trust a gitleaks found on PATH. Prints the binary
# path on stdout.
set -eu

VERSION=8.30.1

os="$(uname -s)"
arch="$(uname -m)"
case "${os}-${arch}" in
  Linux-x86_64)
    asset="gitleaks_${VERSION}_linux_x64.tar.gz"
    sha256="551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"
    binary_sha256="88f91962aa2f93ac6ab281d553b9e125f5197bbbce38f9f2437f7299c32e5509"
    ;;
  Linux-aarch64 | Linux-arm64)
    asset="gitleaks_${VERSION}_linux_arm64.tar.gz"
    sha256="e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080"
    binary_sha256="00e91bbe655bd7c47753e8cfe61cb76ea1a5d7e7702fe161ee40102b46b3823b"
    ;;
  Darwin-arm64)
    asset="gitleaks_${VERSION}_darwin_arm64.tar.gz"
    sha256="b40ab0ae55c505963e365f271a8d3846efbc170aa17f2607f13df610a9aeb6a5"
    binary_sha256="ba52fb1bfabbcde42f032afad3d6e0b19dff8ed105229a16e7caa338bbc0e84f"
    ;;
  Darwin-x86_64)
    asset="gitleaks_${VERSION}_darwin_x64.tar.gz"
    sha256="dfe101a4db2255fc85120ac7f3d25e4342c3c20cf749f2c20a18081af1952709"
    binary_sha256="cee01fea7173f1b779dff188e1c26ecbcb4027d394acc573b23aaf0be260e291"
    ;;
  *)
    echo "unsupported platform: ${os}-${arch}" >&2
    exit 2
    ;;
esac

sha256_file() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  else
    echo "sha256sum or shasum is required to verify gitleaks" >&2
    exit 2
  fi
}

verify_checksum() {
  expected="$1"
  path="$2"
  actual="$(sha256_file "$path")"
  if [ "$actual" != "$expected" ]; then
    echo "checksum mismatch for ${path}" >&2
    exit 1
  fi
}

cache_root="${GITLEAKS_INSTALL_DIR:-${XDG_CACHE_HOME:-${HOME}/.cache}/baby_tracker/gitleaks/${VERSION}}"
binary="${cache_root}/gitleaks"

if [ -x "$binary" ] && [ "$(sha256_file "$binary")" = "$binary_sha256" ]; then
  echo "$binary"
  exit 0
fi

mkdir -p "$cache_root"
tmp="$(mktemp -d "${cache_root}/tmp.XXXXXX")"
trap 'rm -rf "$tmp"' EXIT
url="https://github.com/gitleaks/gitleaks/releases/download/v${VERSION}/${asset}"
curl -fsSL -o "${tmp}/gitleaks.tar.gz" "$url"
verify_checksum "$sha256" "${tmp}/gitleaks.tar.gz"
tar -xzf "${tmp}/gitleaks.tar.gz" -C "$tmp" gitleaks
verify_checksum "$binary_sha256" "${tmp}/gitleaks"
chmod 0755 "${tmp}/gitleaks"
# Same-directory rename so a concurrent install cannot observe a partial binary.
mv -f "${tmp}/gitleaks" "$binary"
echo "installed gitleaks ${VERSION} to ${binary}" >&2
echo "$binary"
