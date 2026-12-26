"""Dump, encrypt, and retain PostgreSQL backups. Exit 1 on failure."""

from __future__ import annotations

import os
import shutil
import subprocess  # nosec B404
import tempfile
import time
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from config.telemetry import record_functional_attributes
from tracker.backup import (
    client_can_dump_server,
    encrypt_stream,
    pg_dump_major,
    purge_old,
    purge_temp_files,
    read_stderr_snippet,
)


class Command(BaseCommand):
    help = 'Write an encrypted pg_dump into BACKUP_DIR.'

    def handle(self, *args, **options):
        started = time.monotonic()
        key = os.environ.get('BACKUP_ENCRYPTION_KEY', '')
        if not key:
            record_functional_attributes(event_type='backup', outcome='failure')
            raise CommandError('BACKUP_ENCRYPTION_KEY is not set')
        directory = Path(os.environ.get('BACKUP_DIR', settings.BACKUP_DIR))
        directory.mkdir(parents=True, exist_ok=True)
        purge_temp_files(directory)
        pg_password = os.environ.get('POSTGRES_PASSWORD', '')
        env = os.environ.copy()
        env.update(
            {
                'PGHOST': os.environ.get('POSTGRES_HOST', ''),
                'PGPORT': os.environ.get('POSTGRES_PORT', '5432'),
                'PGUSER': os.environ.get('POSTGRES_USER', ''),
                'PGPASSWORD': pg_password,
                'PGDATABASE': os.environ.get('POSTGRES_DB', ''),
            }
        )
        pg_dump = shutil.which('pg_dump')
        if pg_dump is None:
            record_functional_attributes(event_type='backup', outcome='failure')
            raise CommandError('pg_dump is not installed')
        version = subprocess.run(  # nosec B603
            [pg_dump, '--version'],
            capture_output=True,
            text=True,
            check=False,
        )
        if version.returncode != 0:
            record_functional_attributes(event_type='backup', outcome='failure')
            raise CommandError('pg_dump --version failed')
        with connection.cursor() as cursor:
            cursor.execute('SHOW server_version_num')
            server_major = int(cursor.fetchone()[0]) // 10000
        try:
            client_major = pg_dump_major(version.stdout)
        except ValueError as exc:
            record_functional_attributes(event_type='backup', outcome='failure')
            raise CommandError('pg_dump version is unrecognized') from exc
        if not client_can_dump_server(client_major, server_major):
            record_functional_attributes(event_type='backup', outcome='failure')
            raise CommandError(
                f'pg_dump {client_major} cannot dump PostgreSQL {server_major}'
            )
        stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
        target = directory / f'baby-tracker-{stamp}.sql.enc'
        tmp = directory / f'.{target.name}.{os.getpid()}.tmp'
        dump_proc = None
        secrets = (key, pg_password)
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with (
                os.fdopen(fd, 'wb') as handle,
                tempfile.TemporaryFile(mode='w+b') as dump_stderr,
            ):
                dump_proc = subprocess.Popen(  # nosec B603
                    [pg_dump, '--format=custom', '--no-owner'],
                    stdout=subprocess.PIPE,
                    stderr=dump_stderr,
                    env=env,
                )
                if dump_proc.stdout is None:
                    raise RuntimeError('pg_dump pipe failed')
                try:
                    encrypt_stream(dump_proc.stdout, handle, key)
                finally:
                    dump_proc.stdout.close()
                dump_rc = dump_proc.wait()
                dump_error = (
                    read_stderr_snippet(dump_stderr, secrets=secrets)
                    if dump_rc != 0
                    else ''
                )
            if dump_rc != 0:
                tmp.unlink(missing_ok=True)
                record_functional_attributes(event_type='backup', outcome='failure')
                if dump_error:
                    raise CommandError(f'pg_dump failed: {dump_error}')
                raise CommandError('pg_dump failed')
            os.replace(tmp, target)
        except CommandError:
            raise
        except Exception as exc:
            if dump_proc is not None and dump_proc.poll() is None:
                dump_proc.kill()
                dump_proc.wait()
            tmp.unlink(missing_ok=True)
            record_functional_attributes(event_type='backup', outcome='failure')
            detail = str(exc) if isinstance(exc, RuntimeError) else ''
            for secret in secrets:
                if secret:
                    detail = detail.replace(secret, '[REDACTED]')
            if detail:
                raise CommandError(f'backup failed: {detail}') from exc
            raise CommandError('backup failed') from exc
        retention = int(os.environ.get('BACKUP_RETENTION_DAYS', '14'))
        purge_old(directory, retention, now_ts=time.time())
        elapsed_ms = int((time.monotonic() - started) * 1000)
        record_functional_attributes(event_type='backup', outcome='success')
        self.stdout.write(f'backup outcome=success duration_ms={elapsed_ms}')
