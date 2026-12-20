# Baby Tracker

Baby Tracker is a phone-friendly web app for shared baby care. Parents and a caregiver sign in to one household, log diaper changes and breastfeeding, and read the same daily timeline. An admin invites people, changes roles, and deactivates accounts. A parent can also stage a Nara Baby CSV export, preview it, and commit it without creating duplicate rows.

Pages are server-rendered HTML with HTMX and plain JavaScript. The timer on screen is computed from timestamps saved on the server, so a reload keeps the same feed.

## Accounts

There is no public signup. An admin opens **Admin**, creates a one-time invite link, and shares that link. The link expires and works once. The person sets a password and joins the household as an admin, a parent, or a caregiver.

Parents and admins can add and correct any diaper or feed. Caregivers can read the shared timeline, add entries, and edit or delete only their own. Every check is done on the server. Deactivating someone, changing their role, or choosing **Sign out everywhere** ends their existing sessions. A person can also sign out their other sessions from **Account**.

Repeated failed logins are throttled. Invitation links are the way accounts are created and the way an admin helps someone who is locked out: issue a new invite, or change the password with them present. No email provider is configured. See [docs/decisions/0001-invitation-delivery.md](docs/decisions/0001-invitation-delivery.md).

## Diapers and timeline

The timeline has large buttons for wet, dirty, both, and dry. Leave the time blank to record now, or pick a time to backdate. A double tap or a retry of the same submission stores one event. If the save does not reach the server, the page says **Not saved** and offers retry. It does not show an unsaved entry as recorded.

The day is grouped in the household's timezone. Totals skip soft-deleted rows. A parent or admin can edit, delete, and restore an entry. A stale edit shows the current values instead of overwriting them. **History** lists who changed the entry and when.

While the timeline tab is visible it polls for changes from other devices and refreshes when you come back to it. Hidden tabs do not poll.

## Breastfeeding

**Feed** starts a left or right timer, and can pause, switch side, or finish. Elapsed time is computed in the browser from the segment timestamps, corrected by the server clock. The server is contacted on those actions and on a slow refresh, not every second. Reloading the page, or opening the feed on another device, shows the same session. Only one unfinished feed can exist for a baby.

**Enter a finished feed** records minutes on each side. Use 0 for a side that was not used. A blank duration is not the same thing as zero. Feeds that pass local midnight count on the day they started. Today's card shows per-side totals, the last side, and how long it has been since the last feed started and ended.

## Nara Baby import

**Import** accepts a CSV shaped like a Nara Baby export. The original file is stored in PostgreSQL and removed after the retention period, so any app replica can download it. Staging does not change the timeline. The preview groups rows by type and lists warnings: timestamp mismatches, unknown values, missing units, and duplicate ids in the file. Caregiver names in the file can be mapped to someone who already has an account, or left as attribution text. The import does not create accounts.

Committing writes diapers and finished feeds, including per-side totals and the start and end side. It does not invent a left/right switch sequence. Sleep, growth, and medical rows are kept and listed under **Account → Archived import records**. A second import of the same file adds nothing. A changed row is applied only when you choose **Apply update**. **Roll back** removes that batch. If someone edited an imported row afterward, the rollback asks whether to keep or remove that edit. Other entries are left alone.

The column layout the parser expects is described in [docs/nara_csv_format.md](docs/nara_csv_format.md). Files in this repository are synthetic. A real family export stays off this repo, off issues, and off CI. Checking a real export is a private step described in [docs/runbooks/private-import.md](docs/runbooks/private-import.md).

## Data model

PostgreSQL. The tracker tables are listed below. Sign-in accounts are Django's `auth_user`. Browser sessions are `django_session`. `tracker_trackedsession` points at both so one session can be revoked.

Household, baby, membership, invitation, import batch, and event rows are versioned and soft-deleted (`deleted_at`). The default manager hides deleted rows. Each of those writes also inserts `tracker_auditentry`: content type, object id, actor, action, and a JSON `changes` object. That payload stays in the database.

| Table | Purpose |
| --- | --- |
| `tracker_household` | One family. `timezone` is the IANA zone used to group a local day. Instants are stored in UTC. |
| `tracker_babyprofile` | A baby in that household. A household can have more than one. |
| `tracker_membership` | A user's role in one household: admin, parent, or caregiver. One row per household and user. `is_active` is false when the membership is turned off. |
| `tracker_invitation` | A single-use invite for a household role. The signed token is not stored. `accepted_at` is set when it is used. |
| `tracker_accountcontrol` | One row per user. Raising `generation` invalidates that user's existing sessions. |
| `tracker_trackedsession` | Maps a Django session key to a user so that session can be deleted. |
| `tracker_loginthrottle` | Failed-login window. `subject_hash` is not the username. |
| `tracker_event` | One timeline row for a baby: diaper, feed, bottle, pump, sleep, solids, baby first, growth, medical, or unknown. `occurred_at` is the care time. `recorded_at` is set by the server. Diaper type, feed state and sides, and whether a sleep is open are columns on this row. `archive` holds sheet and import details such as pump amounts, diaper texture, and a Baby First milestone. At most one open feed and one open sleep per baby. |
| `tracker_feedingsegment` | One side of a timer feed, with a start and an optional end. Manual and imported feeds have none. At most one open segment per feed. |
| `tracker_requestkey` | Idempotency key for one actor, scope, and key. A retry returns the same event and does not apply the action again. |
| `tracker_auditentry` | Who changed an audited row, when, and which fields moved. |
| `tracker_importbatch` | A staged Nara CSV for one baby. Status is staged, committed, rolled back, or abandoned. Live events are written only on commit. |
| `tracker_importfile` | The original CSV bytes for that batch. This table is not audited. |
| `tracker_importrow` | One parsed CSV row: classification, disposition, the keep or apply decision, and the mapped fields. After commit it points at the event. |
| `tracker_importlink` | What the commit did to one event (created, updated, or restored), the previous field values, and the version rollback compares. |

## Run it locally

Install [uv](https://docs.astral.sh/uv/), Python 3.15, and Docker. From the repository root:

```bash
docker compose up --build
```

That starts PostgreSQL 16, runs migrations as their own step, then serves the app at `http://127.0.0.1:8000`. The compose database name, user, and password are the local development values `baby_tracker`. They are not production credentials.

Create the first household when you are ready. The first run exits if any value is missing. A later run exits 0 when a household or that admin already exists and does not change the existing password:

```bash
export BOOTSTRAP_ADMIN_USERNAME=...
export BOOTSTRAP_ADMIN_PASSWORD=...
export BOOTSTRAP_ADMIN_EMAIL=...
export BOOTSTRAP_HOUSEHOLD_NAME=...
export BOOTSTRAP_BABY_NAME=...
export BOOTSTRAP_TIMEZONE=America/Los_Angeles
docker compose exec app python manage.py bootstrap_household
```

For tests and day-to-day development without rebuilding the image:

```bash
docker compose up -d --wait db
uv sync
uv run python manage.py migrate
uv run python manage.py runserver
```

`psycopg` loads the system `libpq` library (there is no usable `psycopg-binary` wheel for Python 3.15 yet):

- **Debian/Ubuntu:** `sudo apt-get install -y libpq5`
- **macOS:** `brew install libpq`, then:

```bash
export DYLD_FALLBACK_LIBRARY_PATH="$(brew --prefix libpq)/lib${DYLD_FALLBACK_LIBRARY_PATH:+:$DYLD_FALLBACK_LIBRARY_PATH}"
```

[`scripts/test.sh`](scripts/test.sh) sets that macOS path when Homebrew `libpq` is installed.

`GET /healthz` returns `ok` and does not touch the database. `GET /readyz` returns `ok` when PostgreSQL answers `SELECT 1`, and `unavailable` with HTTP 503 otherwise. Neither response includes connection details.

## Configuration

Settings come from the environment. Names are listed in [`.env.example`](.env.example). Do not commit a `.env` file.

Production requires `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, and `POSTGRES_HOST`. Behind the Cloudflare Tunnel, also set `DJANGO_BEHIND_PROXY=true` and `DJANGO_CSRF_TRUSTED_ORIGINS=https://baby.thewalawalas.com`. That turns on the HTTPS redirect, secure cookies, HSTS, and the proxy header together. `/healthz` and `/readyz` stay exempt from the redirect so probes can use HTTP inside the cluster.

OpenTelemetry traces are exported only when `OTEL_EXPORTER_OTLP_ENDPOINT` or `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` is set. The app does not read a vendor API key. Span names use route templates. The export filter keeps method, status, route, database operation, error class, and the low-cardinality fields `app.event_type`, `app.outcome`, and `app.role`. An unreachable collector does not fail the request. The in-cluster collector and the Honeycomb key are described in [docs/runbooks/observability.md](docs/runbooks/observability.md). HSTS defaults to `max-age=3600` without `includeSubDomains` or `preload`. Override `DJANGO_SECURE_HSTS_SECONDS`, `DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS`, and `DJANGO_SECURE_HSTS_PRELOAD` only after the public hostname is finalized. `check --deploy` silences `security.W005` and `security.W021` while those two flags stay off.

## Tests

pytest and pytest-django run against PostgreSQL only. The test database is created and destroyed each run.

```bash
./scripts/test.sh
```

Playwright is plain JavaScript and needs Node.js 22. Seed the synthetic household, start the app, then run the browser tests:

```bash
uv run python manage.py seed_e2e
TIMELINE_POLL_MS=1000 uv run python manage.py runserver 127.0.0.1:8000
./scripts/e2e.sh
```

The seeded usernames are `synth_admin`, `synth_parent`, and `synth_caregiver`. The shared test password is the one in [`tests/factories.py`](tests/factories.py). These accounts exist only for tests.

## Container image and deployment

Build the image:

```bash
docker build -t baby-tracker .
```

The image runs gunicorn (two workers, 120 second timeout) and WhiteNoise. It does not migrate on startup and it does not contain a secret. Apply migrations with:

```bash
python /app/docker/migrate.py
```

Kubernetes manifests are in [`deploy/k8s/`](deploy/k8s/). They create the `baby-tracker` namespace, a private PostgreSQL 16 StatefulSet, the app Deployment and NodePort Service, a migration Job, and a backup CronJob. The bootstrap Job is a separate one-off (`deploy/k8s/bootstrap-job.yaml`), not part of that kustomization. Node addresses are a separate overlay at [`deploy/overlays/nodeport/`](deploy/overlays/nodeport/). The collector manifest is optional. Secrets are referenced by name (`baby-tracker-app`, `baby-tracker-db`, `baby-tracker-backup`, `baby-tracker-bootstrap` for the bootstrap password only, and `baby-tracker-otel` only if you run the collector). The manifests do not contain secret values. Probes use `/readyz` for readiness and `/healthz` for liveness and do not set a Host header. A database outage removes the pod from the Service without a restart loop. Building the image and importing it into k3s with no registry is described in [docs/runbooks/deploy-k3s.md](docs/runbooks/deploy-k3s.md).

GitHub Actions builds the image on every pull request. A push to `main` publishes `ghcr.io/hash167/baby_tracker:<commit sha>`. The cluster pulls that image. GitHub does not receive a kubeconfig. See [docs/decisions/0002-image-delivery.md](docs/decisions/0002-image-delivery.md) and [docs/runbooks/rollback.md](docs/runbooks/rollback.md).

The intended public address is `https://baby.thewalawalas.com`, through the existing Cloudflare Tunnel, pointing at `http://baby-tracker.baby-tracker.svc.cluster.local:8000`. The tunnel change itself is made in the tunnel's own configuration, not in this repo. See [docs/runbooks/cloudflare-tunnel.md](docs/runbooks/cloudflare-tunnel.md).

Encrypted backups, the restore drill, and the launch checklist are in [docs/runbooks/restore.md](docs/runbooks/restore.md) and [docs/runbooks/release-checklist.md](docs/runbooks/release-checklist.md).

## Continuous integration

[`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs on pull requests and on pushes to `main`. A temporary PostgreSQL 16 service backs pytest, migration checks, and Playwright. The database user, name, and password are the same public local values as compose.

| Status check | Fails when |
| --- | --- |
| `CI / lint` | `ruff check` or `ruff format --check` fails |
| `CI / pytest` | pytest fails against PostgreSQL |
| `CI / migrations` | a migration is missing, or `migrate` from an empty database fails |
| `CI / playwright` | a browser test fails |
| `CI / dependency-audit` | `pip-audit` reports a known vulnerability in `uv.lock` |
| `CI / bandit` | Bandit reports an issue in first-party Python |
| `CI / deploy-check` | `manage.py check --deploy --fail-level WARNING` fails with production settings and `DJANGO_BEHIND_PROXY=true` |
| `CI / secrets` | gitleaks finds a secret in the working tree or any commit in the clone, a CSV export sits outside `tests/fixtures/`, a database dump is tracked, or the pre-commit hooks fail |
| `CI / manifests` | kubeconform rejects `deploy/k8s/` |
| `CI / image` | `docker build` fails |
| `CI / ci-required` | any of the jobs above does not succeed |

A pull request with a failing unit test, a missing migration, a failing Playwright test, a vulnerable locked dependency, a Bandit finding, a failing deploy check, or a secret / export / dump finding fails CI. Playwright uploads `e2e/test-results/` (traces and failure screenshots) only after a browser failure. Those artifacts are the login page, not household data. The secrets job checks out full history (`fetch-depth: 0`). Gitleaks then uses its default `git log --full-history --all`, so a secret introduced in an earlier commit of the branch still fails the job after it is deleted from the tip. A separate `--no-git` pass scans only tracked files and untracked files that are not gitignored.

These names are the checks branch protection can require: `CI / lint`, `CI / pytest`, `CI / migrations`, `CI / playwright`, `CI / dependency-audit`, `CI / bandit`, `CI / deploy-check`, `CI / secrets`, `CI / manifests`, `CI / image`, and `CI / ci-required`. `CI / ci-required` succeeds only when the other jobs succeed, so requiring that one check covers the workflow. Enabling required checks is a repository setting and is not part of this change.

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

## Stack

Python 3.15, Django 6.1, PostgreSQL 16, HTMX 2 (vendored at [`static/js/htmx.min.js`](static/js/htmx.min.js)), WhiteNoise, and gunicorn. Tests use pytest, pytest-django, and Playwright. There is no Node.js application build and no TypeScript.
