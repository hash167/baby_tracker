# Observability

Tracing export is off unless `OTEL_EXPORTER_OTLP_ENDPOINT` or `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` is set. An unset endpoint does not crash the process. Local and test runs leave it unset. The app does not read a Honeycomb API key.

The base kustomization includes `deploy/k8s/otel-collector.yaml` and sets `OTEL_SERVICE_NAME=baby-tracker` and `OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318`. Create Secret `baby-tracker-otel` with key `HONEYCOMB_API_KEY` before `kubectl apply -k deploy/k8s`. The collector sends traces to `https://api.honeycomb.io`. It keeps the attribute allowlist in `deploy/otel/collector.yaml`, batches spans, and retries exports. If the collector is down, the app's exporter drops the span and the HTTP request still completes.

Gunicorn runs two sync workers. Each worker installs tracing after fork. `config.gunicorn` rebinds the OTLP exporter in `post_fork` so a preloaded master does not share its HTTP session with the workers.

`deploy/observability/alerts.yaml` lists the sustained triggers: 5xx ratio, database errors, save failures, import failures, and a missing backup. A single sample over the line does not fire. Alert text should stay limited to route templates, error classes, and counts.

`python manage.py emit_heartbeat` records a heartbeat span. Schedule it inside the cluster. An external check should request `https://baby.thewalawalas.com/healthz` and `https://baby.thewalawalas.com/login/` from outside the cluster. Scaling the deployment to zero, or stopping the collector, is the drill for those two alerts. That drill has to be run on the live cluster.

`scripts/smoke.py` checks `/healthz` and `/login/`. With `SMOKE_USERNAME` and `SMOKE_PASSWORD` it also creates and deletes one diaper. Put those in a Secret and use an account that belongs to a household that is not the family's real data.
