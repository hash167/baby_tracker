"""Gunicorn hooks. Workers rebuild OTLP export after fork."""


def post_fork(server, worker):
    # Without --preload, Django is not loaded yet and TrackerConfig.ready
    # installs tracing in this worker. After --preload, rebind the exporter
    # so this process does not reuse the master's HTTP session.
    from config.telemetry import rebind_export_after_fork

    rebind_export_after_fork()
