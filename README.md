# Baby Tracker

Baby Tracker is a mobile-friendly web app for shared baby care. Parents and caregivers will use one site to record diapers and breastfeeding and to read a shared timeline. Accounts are planned to be invite-only, with an admin who invites people, changes roles, and deactivates accounts.

The running code is the Django skeleton from [Django project skeleton, settings and container image](https://github.com/hash167/baby_tracker/issues/7), merged in [pull request #43](https://github.com/hash167/baby_tracker/pull/43), plus local PostgreSQL, pytest, GitHub Actions CI, and baseline OpenTelemetry tracing with sensitive-data filtering ([issue #12](https://github.com/hash167/baby_tracker/issues/12)). The app serves a home page, `/healthz`, and invite-only accounts. An admin invites people, changes roles, and deactivates accounts. Diaper logging, feeding timers, the shared timeline, CSV import, and deployment are still planned. They are specified in the epics below and are not part of the app you can run today.

## What the app will do

Accounts are implemented. The other behaviors below are the product and are not implemented yet.

- **Accounts.** Invite-only accounts for parents and caregivers. An admin manages invitations, roles, and deactivation. Authorization is checked on the server. The default policy is that parents manage every entry, and caregivers can view the shared history and add or edit their own entries.
- **Diapers.** Each diaper event has a type (wet, dirty, both, or dry) and a timestamp.
- **Breastfeeding.** A session records left and right sides. Start, pause, switch side, and finish are saved on the server. The on-screen timer is computed from those timestamps, so a phone lock or reload keeps the same session. A feed can also be entered by hand as time on each side.
- **Shared timeline.** The household sees one daily history of these events.
- **Nara Baby CSV import.** An export can be staged, validated, previewed, and committed, with duplicates skipped by source activity id. Files used in this repository will be synthetic. A real family export stays out of git, issues, and CI.

The first version does not include full offline writing. The interface is server-rendered HTML, HTMX, and plain JavaScript.

## Roadmap

Work is grouped into three stages. The stage names match the `release:` labels on the issues. Detail lives in the epics; this is only the map.

**Accounts and diapers.** Set up the project, then add invite-only accounts and diaper events on a shared timeline. This stage also starts deployment: build and deliver an image, run the app with a private PostgreSQL database on k3s, publish HTTPS through a Cloudflare Tunnel, and export redacted OpenTelemetry. The skeleton in this repository is the beginning of that stage. The other tickets are open.

**Feeding.** Add breastfeeding: server-persisted left and right timers, manual per-side entries, and feeding summaries on the timeline. A check on a real phone is planned once the timer and the public HTTPS route exist, together with an installable page.

**Import and launch.** Add the Nara Baby CSV import (preview, deduplication, and a batch rollback), then the launch work: Honeycomb dashboards and alarms, an external availability check, encrypted backups with a restore drill, and a release smoke-check list.

Deployment and telemetry start during accounts and diapers. They are not deferred until launch. The phone check sits with feeding. Dashboards, the external check, backups, and the launch list sit with import and launch. That split is described in the deployment epic.

## Epics

| Epic | Stage |
| --- | --- |
| [Epic: Project foundation & CI](https://github.com/hash167/baby_tracker/issues/1) | Accounts and diapers. Project skeleton, planned PostgreSQL for tests and deployment, core models, CI, security scanning, and baseline telemetry. |
| [Epic: Accounts & access](https://github.com/hash167/baby_tracker/issues/2) | Accounts and diapers. Invite-only login, admin / parent / caregiver roles, and session revocation. |
| [Epic: Diaper tracking & shared timeline](https://github.com/hash167/baby_tracker/issues/3) | Accounts and diapers. Diaper types and timestamps, corrections, and a shared daily timeline. |
| [Epic: Breastfeeding tracking](https://github.com/hash167/baby_tracker/issues/4) | Feeding. Left/right sessions stored on the server, a plain JavaScript timer, and manual entries. |
| [Epic: Nara Baby CSV import](https://github.com/hash167/baby_tracker/issues/5) | Import and launch. Previewable, deduplicated import. Fixtures in the repo stay synthetic. |
| [Epic: Deployment, observability & reliability](https://github.com/hash167/baby_tracker/issues/6) | Starts in accounts and diapers (k3s, tunnel, baseline telemetry). Phone validation is in feeding. Dashboards, alarms, backups, and launch checks are in import and launch. |

## Stack

The agreed stack is Python and Django. Pages are rendered on the server. The browser stack is HTMX and plain JavaScript. HTMX is the vendored file [`static/js/htmx.min.js`](static/js/htmx.min.js). [`templates/base.html`](templates/base.html) loads that file and [`static/js/app.js`](static/js/app.js), and sets `hx-boost="true"` on the page body. `app.js` is empty, and the diaper, feeding, and import screens are still to be built. The app has no Node.js build, no Next.js app, and no TypeScript. The Playwright harness in [`e2e/`](e2e/) is plain TypeScript and is only for browser tests.

PostgreSQL 16 is the database for local development, pytest, and production settings. SQLite is not supported; settings call `require_postgresql()` and raise if the engine is anything else. Local settings may use compose-compatible `POSTGRES_*` defaults. Production settings require `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, and `POSTGRES_HOST` — there are no silent production defaults. See [issue #8](https://github.com/hash167/baby_tracker/issues/8).

Versions locked in [`uv.lock`](uv.lock) today:

- Python 3.15 ([`.python-version`](.python-version); `requires-python` is `>=3.15` in [`pyproject.toml`](pyproject.toml))
- Django 6.1.4
- django-htmx 1.29.0
- gunicorn 26.2.0
- WhiteNoise 6.12.0
- psycopg 3.3.x
- OpenTelemetry API/SDK 1.45.2, OTLP/HTTP exporter 1.45.2, and instrumentation 0.66b2 for Django, psycopg, urllib, and urllib3
- django-debug-toolbar 8.0.0, pytest, pytest-django, factory-boy, and ruff in the `dev` group

## Run it locally

Install [uv](https://docs.astral.sh/uv/), Python 3.15, and Docker. From the repository root, start PostgreSQL 16, then the app:

```bash
docker compose up -d --wait db
uv sync
uv run python manage.py check
uv run python manage.py migrate
uv run python manage.py bootstrap_household
uv run python manage.py runserver
```

The first household admin is created by `bootstrap_household`. Set `BOOTSTRAP_ADMIN_USERNAME`, `BOOTSTRAP_ADMIN_PASSWORD`, `BOOTSTRAP_ADMIN_EMAIL`, `BOOTSTRAP_HOUSEHOLD_NAME`, `BOOTSTRAP_BABY_NAME`, and `BOOTSTRAP_TIMEZONE` before the first run. A later run leaves an existing household and password unchanged. Signup stays closed. Later accounts come from an admin invite. Sign in with the username shown after the invite is accepted, or with that account's email. Login throttling keys on the resolved account (`user:{pk}`) or, when no account matches, the unresolved identifier, plus the client IP. A separate IP bucket locks an address after 20 failed attempts in the same window, even when those attempts use different usernames. A successful login clears only the account bucket. When a reverse proxy is the address gunicorn sees, set `TRUSTED_PROXY_IPS` to that proxy's address so the throttle uses the real client from `X-Forwarded-For`. Leave it empty when clients connect directly.

`uv sync` installs the locked dependencies, including the `dev` group. Local settings import `debug_toolbar`, so leave that group installed. [`manage.py`](manage.py) sets `DJANGO_SETTINGS_MODULE` to `config.settings.local`. Local defaults match compose (`POSTGRES_HOST=127.0.0.1`, database/user/password `baby_tracker`). Copy [`.env.example`](.env.example) to `.env` only when you need overrides. When `DJANGO_SECRET_KEY` is unset, local settings use a development-only key. Allowed hosts are `localhost` and `127.0.0.1`. The local email backend writes to the console. Compose publishes Postgres on `127.0.0.1:5432` only (not on all interfaces).

`migrate` applies Django's built-in tables and the tracker tables for households, baby profiles, shared events, and audit history.

Audit rows cannot be updated or deleted. Direct `TRUNCATE tracker_auditentry` is always rejected. Django `flush` uses `SECURITY DEFINER` maintenance functions so the reset can clear audit history; those functions are not executable by `PUBLIC`. `UPDATE` / `DELETE` stay blocked. Deleting a user sets `created_by` and `updated_by` to null and leaves each audit row's original `actor_id` in place. `AuditEntry.actor` returns that user, or `None` if the user was deleted.

`psycopg` loads the system `libpq` shared library (there is no usable `psycopg-binary` wheel for Python 3.15 yet):

- **Debian/Ubuntu:** `sudo apt-get install -y libpq5`
- **macOS:** `brew install libpq`, then put the keg-only library on the linker fallback path before `uv run`:

```bash
export DYLD_FALLBACK_LIBRARY_PATH="$(brew --prefix libpq)/lib${DYLD_FALLBACK_LIBRARY_PATH:+:$DYLD_FALLBACK_LIBRARY_PATH}"
```

[`scripts/test.sh`](scripts/test.sh) sets that macOS path automatically when Homebrew `libpq` is installed.

`runserver` listens on `http://127.0.0.1:8000`.

- `/` renders the skeleton home page, [`templates/tracker/home.html`](templates/tracker/home.html). The heading is "Home" and the document title is "Home · Baby Tracker".
- `/healthz` returns plain text `ok` and does not query the database. Middleware answers this path before host and HTTPS checks.
- `/readyz` returns `ok` when PostgreSQL answers `SELECT 1`, and `unavailable` with HTTP 503 otherwise. Neither probe includes connection details.
- `/admin/` is Django's built-in admin. No baby-care models are registered. The planned admin screens for invitations, roles, and deactivation are separate work and are not built.

`uv run python manage.py check` is Django's system check. It does not test product behavior.

## Container image

The image uses production settings and requires a reachable PostgreSQL. It does not migrate on startup.

```bash
docker compose up -d --wait db
docker build -t baby-tracker .
docker run --rm --network host \
  -e DJANGO_SECRET_KEY=change-me \
  -e DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1 \
  -e POSTGRES_HOST=127.0.0.1 \
  -e POSTGRES_PORT=5432 \
  -e POSTGRES_DB=baby_tracker \
  -e POSTGRES_USER=baby_tracker \
  -e POSTGRES_PASSWORD=baby_tracker \
  --entrypoint python \
  baby-tracker /app/docker/migrate.py
docker run --rm -p 8000:8000 \
  --add-host=host.docker.internal:host-gateway \
  -e DJANGO_SECRET_KEY=change-me \
  -e DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1 \
  -e POSTGRES_HOST=host.docker.internal \
  -e POSTGRES_PORT=5432 \
  -e POSTGRES_DB=baby_tracker \
  -e POSTGRES_USER=baby_tracker \
  -e POSTGRES_PASSWORD=baby_tracker \
  baby-tracker
```

The [Dockerfile](Dockerfile) sets `DJANGO_SETTINGS_MODULE=config.settings.production` and installs `libpq5`, `postgresql-client-16`, and `openssl`. [`config/wsgi.py`](config/wsgi.py) and [`config/asgi.py`](config/asgi.py) default to that module as well. Production settings require `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS`, and explicit `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_HOST`. [`docker/entrypoint.sh`](docker/entrypoint.sh) prepares the backup directory when it starts as root, drops to the `app` user, and starts gunicorn (`config.wsgi:application`, port 8000, `--workers 2 --timeout 120`, config `python:config.gunicorn`). Schema changes stay in [`docker/migrate.py`](docker/migrate.py), which waits for Postgres, takes a PostgreSQL advisory lock, and runs migrations. The Kubernetes migrate Job is the process that calls that script.

`GET /healthz` on the published port returns `ok`. `GET /readyz` returns `ok` when the database answers.

Set `DJANGO_BEHIND_PROXY=true` only when a TLS-terminating proxy overwrites `X-Forwarded-Proto` and clients cannot reach gunicorn's port directly. The flag turns on the secure proxy header, the HTTPS redirect, secure cookies, and HSTS together. `/healthz` and `/readyz` are exempt from that redirect. Set `DJANGO_CSRF_TRUSTED_ORIGINS` to the public HTTPS origin. Production responses include a content security policy. HSTS defaults to `max-age=3600` without `includeSubDomains` or `preload`. Override `DJANGO_SECURE_HSTS_SECONDS`, `DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS`, and `DJANGO_SECURE_HSTS_PRELOAD` only after the public hostname is finalized. `check --deploy` silences `security.W005` and `security.W021` while those two flags stay off.

`./scripts/deploy_check.sh` runs `manage.py check --deploy --fail-level WARNING` with `DJANGO_SETTINGS_MODULE=config.settings.production` and `DJANGO_BEHIND_PROXY=true`. That command must pass. The plain-HTTP container command above does not set the proxy flag, and `./scripts/deploy_check.sh --without-proxy` is expected to fail those HTTPS checks.

Names and placeholders for these variables are in [`.env.example`](.env.example). Do not commit `.env`.

## Telemetry

Django requests, psycopg queries, and outbound HTTP made with `urllib` or `urllib3` produce OpenTelemetry spans. Nothing is exported until a collector address is set:

- `OTEL_EXPORTER_OTLP_ENDPOINT` (base URL; `/v1/traces` is appended)
- or `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` (full traces URL)

The app does not read `OTEL_EXPORTER_OTLP_HEADERS` and does not send a vendor API key. The cluster ConfigMap sets `OTEL_SERVICE_NAME=baby-tracker` and `OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318`. The collector and Secret `baby-tracker-otel` (`HONEYCOMB_API_KEY`) are described in [docs/runbooks/observability.md](docs/runbooks/observability.md).

Django span names are URLconf templates (`POST /events/{event_id}/`, `GET /healthz`). A request that does not match one of those patterns is named with the HTTP method only. Outbound HTTP has no route table in this app, so those spans are named with the method only and do not include the URL path. Database spans are named with the SQL operation (`SELECT`) and keep start and end timestamps. Query text and parameters are not exported.

Exported attributes are an allowlist: HTTP method, status, a URLconf route template, `db.system`, `db.operation`, `error.type`, and `app.event_type` / `app.outcome` / `app.role` when the value is on a fixed list (`anonymous`, `admin`, `parent`, `caregiver` for role). `error.type` is kept only when it is the `__name__` of an exception class in the standard library, Django, psycopg, or urllib. Request and response bodies, form fields, query strings, cookies, auth headers, names, emails, notes, import contents, and client URL paths are not exported. The same filter drops them from span events, exception messages and stack traces, span links, status descriptions, and resource attributes. If redaction fails, the span is dropped instead of exported raw. A missing or unreachable collector does not fail the request.

`record_functional_attributes` in `config.telemetry` is how later views can set event type, outcome, error class, and role. Values outside the allowlists are ignored. Accounts and the core models are separate work; this does not record a user id or a name.

## Hosting and operations

Kubernetes manifests are in [`deploy/k8s/`](deploy/k8s/). They create the `baby-tracker` namespace, a private PostgreSQL 16 StatefulSet, the app Deployment and NodePort Service, a migration Job, and a backup CronJob. The bootstrap Job is a separate one-off (`deploy/k8s/bootstrap-job.yaml`), not part of that kustomization. Node addresses are a separate overlay at [`deploy/overlays/nodeport/`](deploy/overlays/nodeport/). The collector is part of the base kustomization. Secrets are referenced by name (`baby-tracker-app`, `baby-tracker-db`, `baby-tracker-backup`, `baby-tracker-bootstrap` for the bootstrap password only, and `baby-tracker-otel` for `HONEYCOMB_API_KEY`). The manifests do not contain secret values. Probes use `/readyz` for readiness and `/healthz` for liveness.

Public HTTPS is planned through an existing Cloudflare Tunnel at `https://baby.thewalawalas.com`, pointing at `http://baby-tracker.baby-tracker.svc.cluster.local:8000`. See [docs/runbooks/deploy-k3s.md](docs/runbooks/deploy-k3s.md), [docs/runbooks/cloudflare-tunnel.md](docs/runbooks/cloudflare-tunnel.md), [docs/runbooks/restore.md](docs/runbooks/restore.md), and [docs/runbooks/rollback.md](docs/runbooks/rollback.md). GitHub Actions publishes `ghcr.io/hash167/baby_tracker:<commit sha>` on a push to `main` and does not receive a kubeconfig. See [docs/decisions/0002-image-delivery.md](docs/decisions/0002-image-delivery.md).

## Tests

pytest and pytest-django run against PostgreSQL only (test DB created and destroyed each run; do not pass `--reuse-db` unless you intend to keep it).

```bash
./scripts/test.sh
# or, with Postgres already up:
uv run pytest
```

[`tests/test_database_engine.py`](tests/test_database_engine.py) asserts the engine is PostgreSQL and that SQLite is rejected. [`tests/test_db_concurrency.py`](tests/test_db_concurrency.py) commits a synthetic user and reads it on a second DB connection (`transaction=True`). [`tests/factories.py`](tests/factories.py) builds caregivers, households, babies, and events with Faker names and `@example.com` emails. Household, baby, and event factories persist the tracker models. Caregivers are Django users. [`tests/test_telemetry.py`](tests/test_telemetry.py) reads in-memory exported spans from a synthetic request, a psycopg query, and an outbound HTTP call. Tests and factories use synthetic data only.

Playwright needs Node.js 22. It loads Django's admin login at `/admin/login/` and the product login at `/login/`. Start PostgreSQL, migrate, and `runserver`, then:

```bash
./scripts/e2e.sh
```

## Continuous integration

[`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs on every pull request and on pushes to `main`. A temporary PostgreSQL 16 service backs pytest, migration checks, and Playwright. No GitHub Actions secrets are used. The database user, name, and password are the same public local values as [`docker-compose.yml`](docker-compose.yml).

| Status check | Fails when |
| --- | --- |
| `CI / lint` | `ruff check` or `ruff format --check` fails |
| `CI / pytest` | pytest fails against that PostgreSQL service |
| `CI / migrations` | `makemigrations --check` finds a missing migration, or `migrate` from an empty database fails |
| `CI / playwright` | the Playwright login-page smoke test fails |
| `CI / dependency-audit` | `pip-audit` reports a known vulnerability in `uv.lock` (runtime and dev groups) |
| `CI / bandit` | Bandit reports an issue in first-party Python |
| `CI / deploy-check` | `manage.py check --deploy --fail-level WARNING` fails with production settings and `DJANGO_BEHIND_PROXY=true` |
| `CI / secrets` | gitleaks finds a secret in the working tree or any commit in the clone, a CSV export sits outside `tests/fixtures/`, a database dump is tracked, or the pre-commit hooks fail |
| `CI / manifests` | kubeconform rejects `deploy/k8s/` or the nodeport overlay |
| `CI / image` | `docker build` fails, `pg_dump` is older than 16, the entrypoint runs migrations, or the migrate Job command fails |
| `CI / ci-required` | any of the ten jobs above does not succeed |

A pull request with a failing unit test, a missing migration, a failing Playwright test, a vulnerable locked dependency, a Bandit finding, a failing deploy check, or a secret / export / dump finding fails CI. Playwright uploads `e2e/test-results/` (traces and failure screenshots) only after a browser failure. Those artifacts are the login page, not household data. The secrets job checks out full history (`fetch-depth: 0`). Gitleaks then uses its default `git log --full-history --all`, so a secret introduced in an earlier commit of the branch still fails the job after it is deleted from the tip. A separate `--no-git` pass scans only tracked files and untracked files that are not gitignored.

These names are the checks branch protection can require: `CI / lint`, `CI / pytest`, `CI / migrations`, `CI / playwright`, `CI / dependency-audit`, `CI / bandit`, `CI / deploy-check`, `CI / secrets`, `CI / manifests`, `CI / image`, and `CI / ci-required`. `CI / ci-required` succeeds only when the other ten jobs succeed, so requiring that one check covers the workflow. Enabling required checks is a repository setting and is not part of this change.

## Security scanning

[`.github/dependabot.yml`](.github/dependabot.yml) asks Dependabot to update the uv lockfile, the Dockerfile, `docker-compose.yml`, and GitHub Actions weekly. [`.pre-commit-config.yaml`](.pre-commit-config.yaml) runs the checksum-pinned gitleaks binary and blocks CSV exports outside `tests/fixtures/` plus database dumps (`.sql`, `.dump`, `.backup`, `.sqlite`, `.db`, SQLite `-journal`/`-wal`/`-shm` sidecars, and the compressed forms listed in [`scripts/forbid_data_files.py`](scripts/forbid_data_files.py)). The pre-commit hook does not need Go. A commit scans staged changes. `pre-commit run --all-files` scans tracked working-tree files. `scan_secrets.sh` is the full history and working-tree scan.

```bash
./scripts/audit_dependencies.sh
./scripts/bandit.sh
./scripts/deploy_check.sh
./scripts/scan_secrets.sh
python3 scripts/forbid_data_files.py --all
uvx pre-commit==4.7.0 install
uvx pre-commit==4.7.0 run --all-files
```

`scan_secrets.sh` installs gitleaks 8.30.1 into `${XDG_CACHE_HOME:-$HOME/.cache}/baby_tracker/gitleaks/8.30.1` after checking the published tarball checksum and the extracted binary checksum, then scans every commit in the clone and the tracked plus non-ignored working-tree files. A cached binary is reused only when its SHA-256 matches the pinned value. A gitleaks already on `PATH` is not trusted. Gitignored paths such as `.env`, `.venv`, and `e2e/node_modules` are not part of that working-tree scan. Its summary prints the rule, path, and commit. It does not print secret values. If gitleaks exits without a finding report, the redacted stderr is printed. Pinned versions: pip-audit 2.10.1, Bandit 1.9.4, gitleaks 8.30.1, pre-commit 4.7.0.
