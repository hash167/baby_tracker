"""Encrypt a PostgreSQL custom-format dump with Encrypt-then-MAC authentication.

The encryption key is read from the environment and is never printed.
Ciphertext is AES-256-CBC via openssl with PBKDF2, authenticated with an
HMAC-SHA256 trailer derived from the key. Tampered ciphertext fails before
decryption.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import shutil
import subprocess  # nosec B404
import tempfile
from pathlib import Path

_PG_DUMP_VERSION = re.compile(r'PostgreSQL\)\s+(\d+)')
_MAC_PREFIX = b'\nBT-HMAC-SHA256:'
_MAC_HEX_LEN = 64
_MAC_TRAILER_LEN = len(_MAC_PREFIX) + _MAC_HEX_LEN + 1
_STREAM_CHUNK = 65536
_STDERR_READ_LIMIT = 4096
_STDERR_SNIPPET_LIMIT = 240


def read_stderr_snippet(
    stderr_file,
    *,
    secrets: tuple[str, ...] = (),
    limit: int = _STDERR_SNIPPET_LIMIT,
) -> str:
    """Return a bounded, secret-redacted single-line summary from a stderr temp file."""
    stderr_file.seek(0)
    raw = stderr_file.read(_STDERR_READ_LIMIT)
    text = raw.decode('utf-8', errors='replace')
    for secret in secrets:
        if secret:
            text = text.replace(secret, '[REDACTED]')
    collapsed = ' '.join(text.split())
    if len(collapsed) > limit:
        return collapsed[:limit] + '...'
    return collapsed


def pg_dump_major(version_text: str) -> int:
    """Major version from `pg_dump --version` (for example `pg_dump (PostgreSQL) 16.1`)."""
    match = _PG_DUMP_VERSION.search(version_text)
    if match is None:
        raise ValueError('unrecognized pg_dump version')
    return int(match.group(1))


def client_can_dump_server(client_major: int, server_major: int) -> bool:
    """pg_dump refuses to dump a newer server major."""
    return client_major >= server_major


def _mac_key(key: str) -> bytes:
    return hashlib.sha256(b'baby-tracker-backup-mac:v1:' + key.encode('utf-8')).digest()


def _format_trailer(digest_hex: str) -> bytes:
    return _MAC_PREFIX + digest_hex.encode('ascii') + b'\n'


def _openssl(args: list[str], payload: bytes, key: str) -> bytes:
    openssl = shutil.which('openssl')
    if openssl is None:
        raise RuntimeError('openssl is not installed')
    completed = subprocess.run(  # nosec B603
        [openssl, *args, '-pass', 'env:BACKUP_ENCRYPTION_KEY'],
        input=payload,
        capture_output=True,
        check=False,
        env={**os.environ, 'BACKUP_ENCRYPTION_KEY': key},
    )
    if completed.returncode != 0:
        raise RuntimeError('openssl backup command failed')
    return completed.stdout


def encrypt(payload: bytes, key: str) -> bytes:
    if not key:
        raise RuntimeError('BACKUP_ENCRYPTION_KEY is empty')
    ciphertext = _openssl(
        ['enc', '-aes-256-cbc', '-pbkdf2', '-salt'],
        payload,
        key,
    )
    digest = hmac.new(_mac_key(key), ciphertext, hashlib.sha256).hexdigest()
    return ciphertext + _format_trailer(digest)


def encrypt_stream(source_stream, dest_stream, key: str) -> None:
    """Stream plaintext from source_stream through openssl into dest_stream with HMAC."""
    if not key:
        raise RuntimeError('BACKUP_ENCRYPTION_KEY is empty')
    openssl = shutil.which('openssl')
    if openssl is None:
        raise RuntimeError('openssl is not installed')
    mac = hmac.new(_mac_key(key), digestmod=hashlib.sha256)
    with tempfile.TemporaryFile(mode='w+b') as stderr_file:
        proc = subprocess.Popen(  # nosec B603
            [
                openssl,
                'enc',
                '-aes-256-cbc',
                '-pbkdf2',
                '-salt',
                '-pass',
                'env:BACKUP_ENCRYPTION_KEY',
            ],
            stdin=source_stream,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            env={**os.environ, 'BACKUP_ENCRYPTION_KEY': key},
        )
        if proc.stdout is None:
            proc.kill()
            proc.wait()
            raise RuntimeError('openssl pipe failed')
        try:
            while True:
                chunk = proc.stdout.read(_STREAM_CHUNK)
                if not chunk:
                    break
                mac.update(chunk)
                dest_stream.write(chunk)
            proc.stdout.close()
            returncode = proc.wait()
        except Exception:
            proc.kill()
            proc.wait()
            raise
        if returncode != 0:
            detail = read_stderr_snippet(stderr_file, secrets=(key,))
            if detail:
                raise RuntimeError(f'openssl backup command failed: {detail}')
            raise RuntimeError('openssl backup command failed')
    dest_stream.write(_format_trailer(mac.hexdigest()))


def decrypt(payload: bytes, key: str) -> bytes:
    if not key:
        raise RuntimeError('BACKUP_ENCRYPTION_KEY is empty')
    if len(payload) <= _MAC_TRAILER_LEN:
        raise RuntimeError('backup authentication failed')
    trailer = payload[-_MAC_TRAILER_LEN:]
    if not trailer.startswith(_MAC_PREFIX) or not trailer.endswith(b'\n'):
        raise RuntimeError('backup authentication failed')
    ciphertext = payload[:-_MAC_TRAILER_LEN]
    expected_hex = trailer[len(_MAC_PREFIX) : -1]
    actual_hex = (
        hmac.new(_mac_key(key), ciphertext, hashlib.sha256).hexdigest().encode('ascii')
    )
    if not hmac.compare_digest(expected_hex, actual_hex):
        raise RuntimeError('backup authentication failed')
    return _openssl(
        ['enc', '-d', '-aes-256-cbc', '-pbkdf2'],
        ciphertext,
        key,
    )


def purge_temp_files(directory: Path) -> int:
    """Delete leftover `.baby-tracker-*.sql.enc.*.tmp` files from killed backup runs."""
    if not directory.exists():
        return 0
    removed = 0
    for path in directory.glob('.baby-tracker-*.sql.enc.*.tmp'):
        path.unlink(missing_ok=True)
        removed += 1
    return removed


def purge_old(directory: Path, retention_days: int, *, now_ts: float) -> int:
    removed = 0
    cutoff = now_ts - retention_days * 86400
    temp_cutoff = now_ts - 3600
    if not directory.exists():
        return 0
    for path in directory.glob('*.sql.enc'):
        if path.stat().st_mtime < cutoff:
            path.unlink()
            removed += 1
    for path in directory.glob('.baby-tracker-*.sql.enc.*.tmp'):
        if path.stat().st_mtime < temp_cutoff:
            path.unlink(missing_ok=True)
            removed += 1
    return removed
