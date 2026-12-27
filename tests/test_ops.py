"""Probes, alert windows, backup encryption, and manifest hygiene."""

from __future__ import annotations

import os
import time
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext

from config.middleware import ContentSecurityPolicyMiddleware
from tracker.alerts import sustained
from tracker.backup import decrypt, encrypt, purge_old
from tracker.collector_policy import (
    SAFE_KEYS,
    allowlist_from_config,
    config_text,
    redact,
)
from tracker.health import database_ready

pytestmark = pytest.mark.django_db
ROOT = Path(__file__).resolve().parents[1]


def test_healthz_does_not_query_and_readyz_hides_failures(client, monkeypatch):
    with CaptureQueriesContext(connection) as captured:
        health = client.get('/healthz')
    assert health.status_code == 200
    assert health.content == b'ok'
    assert captured.captured_queries == []

    ready = client.get('/readyz', HTTP_HOST='127.0.0.1')
    assert ready.status_code == 200
    assert ready.content == b'ok'

    monkeypatch.setattr(
        'tracker.health.database_ready', lambda timeout, ping=None: False
    )
    down = client.get('/readyz')
    assert down.status_code == 503
    assert down.content == b'unavailable'
    assert b'password' not in down.content
    assert b'postgres' not in down.content.lower()

    def slow():
        time.sleep(1)
        return True

    assert database_ready(0.05, ping=slow) is False


def test_readyz_probe_does_not_mutate_default_db_options():
    before = dict(connection.settings_dict.get('OPTIONS') or {})
    assert database_ready(1.0) is True
    after = dict(connection.settings_dict.get('OPTIONS') or {})
    assert after == before


def test_read_stderr_snippet_redacts_secrets_and_bounds_length():
    import tempfile

    from tracker.backup import read_stderr_snippet

    with tempfile.TemporaryFile(mode='w+b') as fh:
        fh.write(b'pg_dump: auth failed for secret-pw-123\n' + b'x' * 500)
        snippet = read_stderr_snippet(fh, secrets=('secret-pw-123',), limit=80)
    assert 'secret-pw-123' not in snippet
    assert '[REDACTED]' in snippet
    assert len(snippet) <= 83


def test_foreign_host_is_rejected(client):
    response = client.get('/login/', HTTP_HOST='evil.example')
    assert response.status_code == 400


def test_probes_answer_for_a_pod_ip_host(client):
    """Kubelet sends the pod IP as Host. OpenTelemetry must not reject that first."""
    from django.conf import settings

    assert settings.MIDDLEWARE[0] == 'config.middleware.HealthzMiddleware'
    health = client.get('/healthz', HTTP_HOST='10.1.2.3')
    assert health.status_code == 200
    assert health.content == b'ok'
    ready = client.get('/readyz', HTTP_HOST='10.1.2.3')
    assert ready.status_code == 200
    assert ready.content == b'ok'


def test_content_security_policy_header():
    def app(_request):
        from django.http import HttpResponse

        return HttpResponse('ok')

    response = ContentSecurityPolicyMiddleware(app)(RequestFactory().get('/'))
    policy = response['Content-Security-Policy']
    assert "default-src 'self'" in policy
    assert "frame-ancestors 'none'" in policy
    assert response['Referrer-Policy'] == 'same-origin'
    admin_response = ContentSecurityPolicyMiddleware(app)(
        RequestFactory().get('/admin/')
    )
    assert 'Content-Security-Policy' not in admin_response
    assert admin_response['Referrer-Policy'] == 'same-origin'
    base_html = (ROOT / 'templates' / 'base.html').read_text()
    assert 'name="htmx-config"' in base_html
    assert '"includeIndicatorStyles": false' in base_html
    assert '"allowEval": false' in base_html


def test_alert_window_ignores_a_single_blip():
    assert (
        sustained(
            [(0, 9), (30, 0), (60, 0)],
            window_seconds=300,
            threshold=5,
            minimum=3,
        )
        is False
    )
    assert (
        sustained(
            [(0, 9), (30, 8), (60, 7)],
            window_seconds=300,
            threshold=5,
            minimum=3,
        )
        is True
    )


def test_pg_dump_must_be_at_least_the_server_major():
    from tracker.backup import client_can_dump_server, pg_dump_major

    assert pg_dump_major('pg_dump (PostgreSQL) 16.11') == 16
    assert pg_dump_major('pg_dump (PostgreSQL) 15.19') == 15
    assert client_can_dump_server(16, 16) is True
    assert client_can_dump_server(16, 15) is True
    assert client_can_dump_server(15, 16) is False


def test_migrate_script_finds_config_when_run_by_path(tmp_path):
    """The Job runs `python /app/docker/migrate.py`, not `python -m`."""
    import subprocess  # nosec B404
    import sys

    env = os.environ.copy()
    env.pop('PYTHONPATH', None)
    env['DJANGO_SETTINGS_MODULE'] = 'config.settings.production'
    env['DJANGO_SECRET_KEY'] = 'deploy-check-placeholder-not-a-secret'  # nosec B105
    env['DJANGO_ALLOWED_HOSTS'] = 'localhost'
    env.setdefault('POSTGRES_HOST', '127.0.0.1')
    env.setdefault('POSTGRES_PORT', '5432')
    env.setdefault('POSTGRES_DB', 'baby_tracker')
    env.setdefault('POSTGRES_USER', 'baby_tracker')
    env.setdefault('POSTGRES_PASSWORD', 'baby_tracker')
    script = ROOT / 'docker' / 'migrate.py'
    result = subprocess.run(  # nosec B603
        [sys.executable, str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert 'No module named' not in result.stderr + result.stdout


def test_entrypoint_does_not_run_migrations():
    text = (ROOT / 'docker' / 'entrypoint.sh').read_text()
    assert 'manage.py migrate' not in text
    assert 'python /app/docker/migrate.py' not in text
    assert 'call_command' not in text
    dockerfile = (ROOT / 'Dockerfile').read_text()
    assert 'migrate.py' in dockerfile
    migrate_job = (ROOT / 'deploy' / 'k8s' / 'migrate-job.yaml').read_text()
    assert 'python' in migrate_job
    assert '/app/docker/migrate.py' in migrate_job


def test_backup_ciphertext_needs_the_key():
    secret = b'synthetic-dump-bytes'
    key = 'synthetic-backup-key'
    blob = encrypt(secret, key)
    assert secret not in blob
    assert decrypt(blob, key) == secret
    with pytest.raises(RuntimeError):
        decrypt(blob, 'other-synthetic-key')
    tampered = bytearray(blob)
    tampered[0] ^= 0xFF
    with pytest.raises(RuntimeError):
        decrypt(bytes(tampered), key)


def test_purge_old_removes_expired_backups(tmp_path):
    from tracker.backup import purge_temp_files

    stale = tmp_path / 'baby-tracker-old.sql.enc'
    fresh = tmp_path / 'baby-tracker-new.sql.enc'
    stale_tmp = tmp_path / '.baby-tracker-20260101T000000Z.sql.enc.42.tmp'
    fresh_tmp = tmp_path / '.baby-tracker-20260102T000000Z.sql.enc.43.tmp'
    stale.write_bytes(b'old')
    fresh.write_bytes(b'new')
    stale_tmp.write_bytes(b'partial')
    fresh_tmp.write_bytes(b'partial')
    now = time.time()
    os.utime(stale, (now - 20 * 86400, now - 20 * 86400))
    os.utime(fresh, (now, now))
    os.utime(stale_tmp, (now - 7200, now - 7200))
    os.utime(fresh_tmp, (now, now))
    removed = purge_old(tmp_path, 14, now_ts=now)
    assert removed == 2
    assert not stale.exists()
    assert not stale_tmp.exists()
    assert fresh.exists()
    assert fresh_tmp.exists()
    assert purge_temp_files(tmp_path) == 1
    assert not fresh_tmp.exists()


def test_readyz_recovers_after_repeated_timed_out_probes():
    import threading

    release = threading.Event()

    def hung():
        release.wait(timeout=2)
        return False

    try:
        assert database_ready(0.01, ping=hung) is False
        assert database_ready(0.01, ping=hung) is False
        assert database_ready(0.01, ping=lambda: True) is True
    finally:
        release.set()


def test_backup_command_requires_a_key(monkeypatch):
    monkeypatch.delenv('BACKUP_ENCRYPTION_KEY', raising=False)
    with pytest.raises(CommandError, match='BACKUP_ENCRYPTION_KEY'):
        call_command('backup_database')


def test_backup_command_writes_an_encrypted_dump(tmp_path, monkeypatch):
    db = connection.settings_dict
    monkeypatch.setenv('BACKUP_ENCRYPTION_KEY', 'synthetic-backup-key')
    monkeypatch.setenv('BACKUP_DIR', str(tmp_path))
    monkeypatch.setenv('BACKUP_RETENTION_DAYS', '14')
    monkeypatch.setenv('POSTGRES_HOST', str(db.get('HOST') or '127.0.0.1'))
    monkeypatch.setenv('POSTGRES_PORT', str(db.get('PORT') or '5432'))
    monkeypatch.setenv('POSTGRES_USER', db['USER'])
    monkeypatch.setenv('POSTGRES_PASSWORD', db['PASSWORD'])
    monkeypatch.setenv('POSTGRES_DB', db['NAME'])
    out = StringIO()
    call_command('backup_database', stdout=out)
    written = list(tmp_path.glob('baby-tracker-*.sql.enc'))
    assert len(written) == 1
    blob = written[0].read_bytes()
    plain = decrypt(blob, 'synthetic-backup-key')
    assert plain.startswith(b'PGDMP')
    assert b'backup outcome=success' in out.getvalue().encode()
    assert b'synthetic-backup-key' not in out.getvalue().encode()


def test_heartbeat_command_writes_no_personal_data():
    out = StringIO()
    call_command('emit_heartbeat', stdout=out)
    assert out.getvalue().strip() == 'heartbeat'


def test_collector_allowlist_drops_sensitive_attributes():
    allowed = allowlist_from_config(config_text())
    assert tuple(allowed) == SAFE_KEYS
    cleaned = redact(
        {
            'http.request.method': 'POST',
            'http.route': '/events/{event_id}/',
            'app.event_type': 'diaper',
            'note': 'SyntheticNoteAlpha9f3c',
            'user.email': 'parent.synthetic@example.com',
            'db.statement': 'select SyntheticBabyNameQq7',
            'url.full': 'https://example.test/feed?side=left',
        },
        allowed,
    )
    blob = str(cleaned)
    assert 'SyntheticNoteAlpha9f3c' not in blob
    assert 'parent.synthetic@example.com' not in blob
    assert 'SyntheticBabyNameQq7' not in blob
    assert cleaned['http.route'] == '/events/{event_id}/'


def test_manifests_have_no_secret_values():
    text = '\n'.join(path.read_text() for path in (ROOT / 'deploy').rglob('*.yaml'))
    lowered = text.lower()
    assert 'akid' not in lowered
    assert 'begin private key' not in lowered
    assert 'honeycomb_api_key:' not in lowered
    for path in (ROOT / 'deploy' / 'k8s').glob('*.yaml'):
        for line in path.read_text().splitlines():
            stripped = line.strip()
            if stripped.startswith('password:'):
                raise AssertionError(path.name)
            if 'POSTGRES_PASSWORD:' in line and 'key:' not in line:
                raise AssertionError(path.name)
    app = (ROOT / 'deploy' / 'k8s' / 'app.yaml').read_text()
    assert 'path: /readyz' in app
    assert 'path: /healthz' in app
    assert 'type: ClusterIP' in app
    assert 'nodePort' not in app
    assert 'nodeSelector' not in app
    assert 'baby-tracker-imports' not in app
    assert 'emptyDir' not in app
    assert 'maxSkew: 1' in app
    assert 'ScheduleAnyway' in app
    assert 'weight: 100' in app
    assert 'REPLACE_SHA' in app
    assert 'baby-tracker-db' in app
    postgres = (ROOT / 'deploy' / 'k8s' / 'postgres.yaml').read_text()
    assert 'postgres:16' in postgres
    assert 'postgres:15' not in postgres
    config = (ROOT / 'deploy' / 'k8s' / 'configmap.yaml').read_text()
    assert 'baby-tracker.baby-tracker.svc.cluster.local' in config
    assert '100.67.' not in config
    assert 'OTEL_SERVICE_NAME: baby-tracker' in config
    assert 'OTEL_EXPORTER_OTLP_ENDPOINT: http://otel-collector:4318' in config
    assert 'POSTGRES_DB:' not in config
    assert 'TRUSTED_PROXY_IPS:' in config
    kustomization = (ROOT / 'deploy' / 'k8s' / 'kustomization.yaml').read_text()
    assert '- bootstrap-job.yaml' not in kustomization
    assert '- migrate-job.yaml' not in kustomization
    assert '- otel-collector.yaml' in kustomization
    collector = (ROOT / 'deploy' / 'k8s' / 'otel-collector.yaml').read_text()
    assert 'otlphttp/honeycomb' in collector
    assert 'https://api.honeycomb.io' in collector
    assert 'name: baby-tracker-otel' in collector
    assert 'key: HONEYCOMB_API_KEY' in collector
    policy = (ROOT / 'deploy' / 'k8s' / 'networkpolicy.yaml').read_text()
    assert 'name: app-egress' in policy
    assert 'name: collector-egress' in policy
    assert 'port: 4318' in policy
    assert 'port: 443' in policy
    assert 'port: 53' in policy
    allowed = allowlist_from_config(collector)
    assert tuple(allowed) == SAFE_KEYS
    overlay_dir = ROOT / 'deploy' / 'overlays' / 'nodeport'
    overlay = (overlay_dir / 'kustomization.yaml').read_text()
    assert '../../k8s' in overlay
    assert 'service-nodeport.yaml' in overlay
    assert not (ROOT / 'deploy' / 'k8s' / 'overlays').exists()
    overlay_cm = (overlay_dir / 'configmap-hosts.yaml').read_text()
    assert 'DJANGO_BEHIND_PROXY: "false"' in overlay_cm
    overlay_svc = (overlay_dir / 'service-nodeport.yaml').read_text()
    assert 'type: NodePort' in overlay_svc
    assert 'nodePort: 30820' in overlay_svc
    image_wf = (ROOT / '.github' / 'workflows' / 'image.yml').read_text()
    assert "workflow_run.event == 'push'" in image_wf
    assert "head_branch == 'main'" in image_wf
    assert 'head_repository.full_name == github.repository' in image_wf
    backup_job = (ROOT / 'deploy' / 'k8s' / 'backup-cronjob.yaml').read_text()
    assert 'chown-backups' in backup_job
    for name in (
        'app.yaml',
        'migrate-job.yaml',
        'bootstrap-job.yaml',
        'backup-cronjob.yaml',
    ):
        assert 'key: POSTGRES_DB' in (ROOT / 'deploy' / 'k8s' / name).read_text()
    bootstrap = (ROOT / 'deploy' / 'k8s' / 'bootstrap-job.yaml').read_text()
    assert 'kind: ConfigMap' in bootstrap
    assert 'configMapKeyRef' in bootstrap
    for key in (
        'BOOTSTRAP_ADMIN_USERNAME',
        'BOOTSTRAP_ADMIN_EMAIL',
        'BOOTSTRAP_HOUSEHOLD_NAME',
        'BOOTSTRAP_BABY_NAME',
        'BOOTSTRAP_TIMEZONE',
    ):
        assert f'key: {key}' in bootstrap
    lines = bootstrap.splitlines()
    secret_windows = [
        '\n'.join(lines[index : index + 4])
        for index, line in enumerate(lines)
        if line.strip() == 'secretKeyRef:'
    ]
    bootstrap_secrets = [
        window for window in secret_windows if 'name: baby-tracker-bootstrap' in window
    ]
    assert bootstrap_secrets == [
        next(
            window for window in secret_windows if 'BOOTSTRAP_ADMIN_PASSWORD' in window
        )
    ]
