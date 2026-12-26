from django.http import HttpResponse


def _record_probe_span(request, route: str, status: int) -> None:
    """Name the probe span after HealthzMiddleware answers.

    Probe middleware returns before DjangoInstrumentor, so the instrumentor
    never sees `/healthz` or `/readyz`. This records the same fixed route
    without reading the session or the database beyond the probe itself.
    """
    try:
        from opentelemetry import trace

        tracer = trace.get_tracer('baby-tracker')
        method = (request.method or 'GET').upper()
        with tracer.start_as_current_span(
            f'{method} {route}',
            kind=trace.SpanKind.SERVER,
        ) as span:
            if not span.is_recording():
                return
            span.set_attribute('http.request.method', method)
            span.set_attribute('http.response.status_code', status)
            span.set_attribute('http.route', route)
            span.set_attribute(
                'app.outcome',
                'success' if 100 <= status <= 399 else 'server_error',
            )
    except Exception:
        return


class HealthzMiddleware:
    """Serve probes before host and SSL checks.

    Orchestrator probes often send the pod IP (or another Host not in
    ALLOWED_HOSTS). Answering here avoids CommonMiddleware's 400.
    `/healthz` does not touch the database. `/readyz` does.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path.rstrip('/') or '/'
        if path == '/healthz':
            _record_probe_span(request, '/healthz', 200)
            return HttpResponse('ok', content_type='text/plain')
        if path == '/readyz':
            from tracker.health import readyz

            response = readyz(request)
            _record_probe_span(request, '/readyz', response.status_code)
            return response
        return self.get_response(request)


class ContentSecurityPolicyMiddleware:
    """Basic CSP for the deployed app. Pages do not need inline scripts."""

    POLICY = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "img-src 'self'; "
        "connect-src 'self'; "
        "manifest-src 'self'; "
        "worker-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if not request.path.startswith('/admin/'):
            response.setdefault('Content-Security-Policy', self.POLICY)
        response.setdefault('Referrer-Policy', 'same-origin')
        return response
