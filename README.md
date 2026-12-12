# eBag Catalog Service

A small product-catalog service: CRUD for **categories** (a tree) and **products**, plus a
**product search** endpoint.

Stack: FastAPI · SQLAlchemy 2 · PostgreSQL · Alembic · Pydantic v2 · pytest.

## Running

```bash
docker compose up --build          # API on http://localhost:8000, docs at /docs
                                   # metrics on http://localhost:9100/metrics
```

This starts PostgreSQL, Keycloak (http://localhost:8080, admin/admin) with a development realm,
runs `alembic upgrade head` once, then starts the API. Set `API_PORT` / `KEYCLOAK_PORT` if those
ports are taken. Keycloak follows whatever host you browse to, so it also works from another
machine (e.g. `http://my-vm:8080` when the stack runs in a VM). Reads are public; writes need an access token from Keycloak:

```bash
TOKEN=$(curl -s -d grant_type=client_credentials -d client_id=ebag-importer \
          -d client_secret=local-dev-importer-secret \
          http://localhost:8080/realms/ebag/protocol/openid-connect/token \
        | python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')
curl -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d '{"name": "Clothing"}' http://localhost:8000/api/v1/categories
```

The realm (`deploy/keycloak/ebag-realm.json`, local use only) has two clients: `ebag-importer`
holds the `catalog-writer` role; `ebag-reader` does not, and gets 403 on writes. Its tokens
always carry the issuer `http://keycloak:8080/realms/ebag` (the realm's fixed `frontendUrl`),
whichever host they were requested through, so they validate in the API. Browser login pages
of the `ebag` realm would also redirect to that address, so give the realm a reachable
`frontendUrl` if you add interactive login.

Locally, without Docker for the API:

```bash
python -m venv .venv
.venv/bin/pip install -r requirements-dev.txt && .venv/bin/pip install --no-deps -e .
export DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/ebag
export DOCS_ENABLED=true OIDC_ISSUER=http://keycloak:8080/realms/ebag OIDC_AUDIENCE=ebag-catalog
# "keycloak" only resolves inside the compose network; fetch keys via the published port.
export OIDC_JWKS_URL=http://localhost:8080/realms/ebag/protocol/openid-connect/certs
export LOG_FORMAT=text              # readable logs instead of JSON lines
.venv/bin/alembic upgrade head
.venv/bin/uvicorn app.main:app --reload
```

## Tests

```bash
.venv/bin/pytest                                   # in-memory SQLite, ~1s
TEST_DATABASE_URL=postgresql+psycopg://... .venv/bin/pytest   # same suite on PostgreSQL (wipes that DB)
```

`tests/test_product_search.py` covers the search: text/SKU matching, LIKE-wildcard escaping,
price bounds, category subtrees, combined filters, sorting, pagination stability and
parameter validation. `tests/test_security.py` covers authentication, configuration, input
bounds, image URL rules and the concurrent category-move race (PostgreSQL only).

## Dependencies

`pyproject.toml` declares version ranges; `requirements.txt` (runtime, used by the image) and
`requirements-dev.txt` (runtime + test) pin exact versions, so CI tests what ships. After
changing dependencies, regenerate both with pip-tools:

```bash
pip-compile --strip-extras --allow-unsafe -o requirements.txt pyproject.toml
pip-compile --strip-extras --allow-unsafe --extra dev -c requirements.txt -o requirements-dev.txt pyproject.toml
```

Dependabot opens weekly PRs for Python packages, GitHub Actions and the base image.

## CI/CD

`.github/workflows/ci.yml` runs on pull requests, pushes to `main` and `v*` tags:

1. **Tests**: the test suite on SQLite and on PostgreSQL 18.
2. **Migrations**: `alembic upgrade head`, `alembic check` (models and migrations match), then
   downgrade and upgrade again.
3. **Container image**: builds the image, runs migrations and the API from it against
   PostgreSQL and Keycloak, and checks `/livez` and `/readyz`, a public read, and that writes give 401
   without a token, 403 without the role and 201 with it. It also checks the `X-Request-ID`
   header, the metrics endpoint and the JSON access log. On anything except a PR, the image
   is pushed to `ghcr.io/<owner>/<repo>` with an SBOM and provenance attestation.
4. **Alert rules, dashboards and demo traffic**: `promtool check rules` and
   `promtool test rules` on `deploy/prometheus/alerts.yml`, a build of the Grafana dashboards,
   and `k6 inspect` on the demo traffic script.

Image tags: `sha-<full commit sha>` always; branch name (`main`) and `latest` from `main`;
`1.2.3` and `1.2` from a `v1.2.3` tag. Deploy by the `sha-` tag or a version tag, not `latest`.

### Deploying the image

Run migrations once per release, before starting the new version (for example a Kubernetes
Job or init step); don't run them from every API replica:

```bash
docker run --rm -e DATABASE_URL=... ghcr.io/<owner>/<repo>:<tag> alembic upgrade head
docker run -d -p 8000:8000 -p 9100:9100 -e DATABASE_URL=... ghcr.io/<owner>/<repo>:<tag>
```

The container runs as a non-root user and listens on 8000 (API) and 9100 (metrics). It runs
one uvicorn worker: scale with replicas, not `WEB_CONCURRENCY` (see
[Observability](#observability)). It has two probe endpoints:

- `/livez`: the process is up. It never touches the database, so a database outage doesn't
  get every replica restarted at once. Use it for liveness probes; the Docker `HEALTHCHECK`
  uses it too.
- `/readyz`: the database is reachable (503 if not, within about 2s). Use it for readiness
  probes and load balancer health checks. It has its own one-connection pool, so it doesn't
  wait behind request traffic for a connection or take one from it.

The migration needs permission to `CREATE EXTENSION pg_trgm`, or the extension must already
be installed.

### Configuration

Environment variables only; there is no `.env` file and no default database.

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | **required** | e.g. `postgresql+psycopg://user:pass@host/db?sslmode=verify-full` |
| `OIDC_ISSUER` | unset (writes return 503) | issuer URL, exactly as in the tokens' `iss` |
| `OIDC_AUDIENCE` | required with issuer | `aud` value tokens must carry for this API |
| `OIDC_JWKS_URL` | discovered from issuer | set when the IdP is reached at an internal address |
| `OIDC_ROLES_CLAIM` | `roles` | dotted path to the roles (list or space-separated string) |
| `OIDC_WRITE_ROLE` | `catalog-writer` | role required for writes |
| `OIDC_ALGORITHMS` | `["RS256"]` | allowed signing algorithms (asymmetric only) |
| `OIDC_CLOCK_LEEWAY_SECONDS` | `30` | tolerated clock skew for `exp`/`iat` |
| `LOG_LEVEL` | `INFO` | level for application and audit logs |
| `LOG_FORMAT` | `json` | `json` (one object per line) or `text` (for local use) |
| `METRICS_PORT` | `9100` | port for Prometheus `/metrics`; `0` turns metrics off |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset (no tracing) | OTLP/HTTP collector, e.g. `http://otel-collector:4318`; turns tracing on |
| `OTEL_*` | | the other standard OpenTelemetry variables (`OTEL_SERVICE_NAME`, `OTEL_TRACES_SAMPLER`, ...) |
| `DOCS_ENABLED` | `false` | serve `/docs`, `/redoc`, `/openapi.json` |
| `IMAGE_ALLOWED_HOSTS` | `[]` (any public host) | JSON list; image URLs must be on these hosts or subdomains |
| `DB_STATEMENT_TIMEOUT_MS` | `5000` | per-statement limit in PostgreSQL; `0` disables |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` | `5`, `10` | connection pool per worker |
| `WEB_CONCURRENCY` | `1` | uvicorn worker processes; keep at 1 while metrics are on |

### Authentication

`GET` endpoints are public. `POST`, `PATCH` and `DELETE` need an OAuth2 access token from an
OpenID Connect provider (`Authorization: Bearer <token>`):

| Response | When |
|---|---|
| 401 | no token, or a token that is malformed, forged, expired, or for another issuer/audience |
| 403 | valid token without `OIDC_WRITE_ROLE` |
| 503 | `OIDC_ISSUER` unset, or the IdP unreachable and no signing keys cached yet |

The service checks the signature against the IdP's published keys (JWKS), which it caches,
re-fetches hourly, and on an unknown key id (at most once a minute, so key rotation works and
forged tokens cannot flood the IdP). If the IdP is down, cached keys keep working. Every write
attempt is logged to the `app.audit` logger with the caller's subject, client and username.

Nothing is provider-specific. To use another IdP, register this API (its audience) and the
calling clients there, then set `OIDC_ISSUER`, `OIDC_AUDIENCE` and where roles appear:

| Provider | `OIDC_ROLES_CLAIM` | Notes |
|---|---|---|
| Keycloak | `roles` or `realm_access.roles` | `roles` needs the realm-role mapper as in the dev realm; add an audience mapper |
| Microsoft Entra ID | `roles` | app roles; issuer `https://login.microsoftonline.com/<tenant>/v2.0` |
| Okta / Auth0 | `scp` / `scope` or a custom claim | e.g. `OIDC_WRITE_ROLE=catalog:write` |

Machine clients use the client-credentials grant; people log in through your admin UI and it
calls the API with their access token, so their own roles apply.

## Observability

**Request ID.** Each request has one ID: its W3C trace ID (32 hex digits). It is returned in
`X-Request-ID`, is the `trace_id` on every log line written while handling the request, and
identifies the request's trace. A gateway that sends `traceparent` gets its own trace ID
carried through. Without `traceparent` the service generates an ID, whether tracing is on or
not. A client-supplied `X-Request-ID` is ignored.

**Logs** go to stderr, one JSON object per line: `timestamp` (UTC), `level`, `logger`,
`message`, `trace_id`, `span_id` (when tracing), `exception` (traceback), plus fields of the
record. The service writes its own access log (`app.access`: `method`, `path`, `route`,
`status`, `duration_ms`, `client_ip`; probes only at `DEBUG`), so uvicorn's access log is
off. Unhandled errors are logged once, with the traceback, and answered with a JSON 500 that
still carries `X-Request-ID`.

**Audit trail.** Writes, and writes refused for a missing role, are logged by `app.audit` with
`event` (`write_authorized` / `write_denied`), `method`, `path`, `subject`, `client_id` and
`username`. They exist only in the log stream: route `logger="app.audit"` to storage kept as
long as audits require, separately from the shorter retention of ordinary logs.

**Metrics** (Prometheus, port `METRICS_PORT`, path `/metrics`; keep the port off the
gateway):

| Metric | Labels | |
|---|---|---|
| `http_server_request_duration_seconds` (histogram) | `method`, `route`, `status_code` | rate, errors and latency; `route` is the path template or `unmatched` |
| `http_server_active_requests` | | requests in flight |
| `db_pool_connections` | `state` = `in_use` / `idle` | connections of the request pool |
| `db_pool_max_connections` | | `DB_POOL_SIZE` + `DB_MAX_OVERFLOW` |
| `process_*`, `python_*` | | CPU, memory, file descriptors, GC |

Metrics are kept per process and only one process can listen on the port, so run one worker
per container; a second worker fails at startup with a message saying so.

**Tracing** (OpenTelemetry) is off until `OTEL_EXPORTER_OTLP_ENDPOINT` (or
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`) is set; spans are exported over OTLP/HTTP. It covers
every request except the probes (via FastAPI's built-in support, with spans for dependencies,
the endpoint and serialization) and every SQL statement (without parameter values). The
service name defaults to `ebag-catalog`. Sampling follows `OTEL_TRACES_SAMPLER`; the default
(`parentbased_always_on`) keeps every trace, so set e.g.
`OTEL_TRACES_SAMPLER=parentbased_traceidratio OTEL_TRACES_SAMPLER_ARG=0.1` under heavy load.

**Alerts.** `deploy/prometheus/alerts.yml` holds recording and alerting rules for these
objectives over 30 days: 99.9% of API requests succeed (not 5xx), and API reads have
p95 < 300ms. Availability alerts use multi-window burn rates (page at 14.4x and 6x, ticket at
3x and 1x). Other alerts cover read latency over target for 10 minutes, no replica scrapeable,
and the connection pool over 90% in use. The rules expect the scrape job to be named
`ebag-catalog`; `deploy/prometheus/alerts.test.yml` has promtool unit tests for them.

**Prometheus.** Scrape each replica's metrics port as job `ebag-catalog`. Enable
`--enable-feature=exemplar-storage` (latency samples carry the trace ID of a recorded
request) and `created-timestamp-zero-ingestion` (so a route's first requests count in `rate()`
even when its series is new; the service also exports each route's 500 count at 0 from
startup for the same reason).

**Slow queries.** Enable `pg_stat_statements` in production PostgreSQL (add it to
`shared_preload_libraries`, e.g. through the managed service's parameter group, then
`CREATE EXTENSION pg_stat_statements`). The compose database already has it: query
`pg_stat_statements` ordered by `total_exec_time`. The extension is created when the database
volume is first initialised, so on an existing volume run `CREATE EXTENSION` once yourself.

### Local observability stack

```bash
COMPOSE_PROFILES=monitor docker compose up --build
```

Adds to the compose stack, for local use only:

| | URL | |
|---|---|---|
| Grafana | http://localhost:3000 | opens on the **eBag Catalog** dashboard; no login (anonymous admin) |
| Prometheus | http://localhost:9090 | scrapes the API every 5s and evaluates `deploy/prometheus/alerts.yml` (see *Alerts*) |
| Tempo | (through Grafana) | receives the API's traces |
| Loki + Alloy | (through Grafana) | Alloy reads this project's container logs from the Docker socket and ships them to Loki |
| Traffic | | k6 sending steady demo traffic (below) |

Set `GRAFANA_PORT` / `PROMETHEUS_PORT` if those ports are taken. Start it with
`COMPOSE_PROFILES`, not `--profile`: the API sends traces to Tempo only when `COMPOSE_PROFILES`
is set.

Grafana links the signals: an exemplar dot on the latency panel opens that request's trace,
a span opens the log lines with its `trace_id`, and a log line's `trace_id` opens the trace.
To look up a request by its `X-Request-ID`, paste the ID into Explore → Tempo.

The dashboard is written in Jsonnet with grafonnet (`deploy/observability/dashboards/`, Grafana
version pinned in `jsonnetfile.lock.json`). The `dashboards` service builds it before Grafana
starts. After editing, rebuild with `docker compose run --rm dashboards`; Grafana picks up the
change within 10 seconds. The dashboard is provisioned read-only, so make changes in the
Jsonnet, not in the Grafana UI. For editor completion, run `jb install` in that directory
(creates the git-ignored `vendor/`).

**Demo traffic.** The `traffic` service (k6, `deploy/observability/traffic/demo.js`) first
creates a small demo catalog: 5 categories and 31 products with `DEMO-` SKUs (requests for
ones that already exist get 409 and are skipped). It then sends about 10 requests per second
(`TRAFFIC_RATE`) for 24 hours:

- **Reads:** searches by text, price range, category and sort order; product and category reads; product pages.
- **Expected client errors:** 404s for unknown products, 422s for invalid price ranges, writes
  without a token (401) and with the reader client's token (403).
- **Writes:** every 5 seconds the writer client creates, updates and deletes a product of its own,
  so the catalog stays the same size. Each write shows up in the audit trail.
- **A failing request:** every 5 minutes (`TRAFFIC_FAULT_INTERVAL`) the writer creates a product
  with a `DEMO-FAIL-` SKU. The one-shot `demo-faults` service installs a trigger
  (`deploy/observability/traffic/faults.sql`) that makes PostgreSQL reject those inserts, so the
  request fails with a 500. It appears in the failed-requests panels and the error logs, and its
  trace shows the failing `INSERT`. That's about 0.03% of requests, below the lowest
  error-budget alert threshold (0.1%). The trigger stays in the database volume, but it only
  affects `DEMO-FAIL-` SKUs.

Stop it with `docker compose stop traffic` and resume with `docker compose start traffic`.
Apart from the `DEMO-FAIL-` inserts, nothing in this mix is slow or fails on the server.
The slow-request panel stays empty until something goes wrong.

To try the failure panels and alerts, stop the database for a few seconds while sending
requests (`docker compose stop db`, then `start db`). The 500s show up in the error panels,
the failed-requests table and the error logs, and the burn-rate alerts fire.

## API (`/api/v1`)

| Method | Path | Notes |
|---|---|---|
| `POST` | `/categories` | `{name, parent_id?}` |
| `GET` | `/categories` | `?limit=&offset=` |
| `GET` / `PATCH` / `DELETE` | `/categories/{id}` | |
| `POST` | `/products` | `{sku, title, description?, image_url?, price, category_id}` |
| `GET` | `/products` | newest first, `?limit=&offset=` |
| `GET` | `/products/search` | see below |
| `GET` / `PATCH` / `DELETE` | `/products/{id}` | |
| `GET` | `/livez` | liveness: the process is up (no database check) |
| `GET` | `/readyz` | readiness: 200, or 503 when the database is unreachable |

### Search

`GET /api/v1/products/search` with optional filters; all are combined with **AND**:

| Param | Meaning |
|---|---|
| `q` | case-insensitive substring of title **or** SKU (`%`/`_` are literal) |
| `sku` | exact SKU (case-insensitive) |
| `min_price`, `max_price` | inclusive bounds; `min_price > max_price` → 422 |
| `category_id` | repeatable (up to 50); products in any of these categories |
| `include_subcategories` | default `true`: also match descendant categories |
| `sort` | `relevance` (default), `price`, `-price`, `title`, `-title`, `created_at`, `-created_at` |
| `limit`, `offset` | page size 1–100 (default 20); offset up to 10,000 |

```
GET /api/v1/products/search?q=shirt&category_id=3&min_price=10&max_price=50&sort=-price
→ {"items": [...], "total": 42, "limit": 20, "offset": 0}
```

`relevance` with `q` ranks: exact SKU, SKU prefix, title prefix, other matches; without `q`
it is newest first. Every sort ends with `id`, so pages are stable. Unknown query parameters
are rejected (422) so a mistyped filter is never silently ignored.

## Design decisions

- **Money**: `NUMERIC(12,2)`, `Decimal` in code, serialised as a JSON string (`"19.99"`) to
  avoid float rounding. Single currency.
- **SKU**: trimmed and upper-cased on input, `[A-Z0-9][A-Z0-9._-]*`, unique. It is
  **immutable** after creation because orders/inventory reference it; `PATCH` rejects it.
- **Image**: stored as an https URL. Uploading/storing files (object storage, resizing) is a
  separate concern left out of this service.
- **Category tree**: sibling names are unique case-insensitively (also among root
  categories). Moves that would create a cycle are rejected. Deleting a category that still
  has subcategories or products returns 409 instead of cascading; foreign keys are
  `RESTRICT` as a second line of defence.
- **Errors**: 404 unknown resource, 409 uniqueness/ref conflicts, 422 invalid input or
  reference to a non-existent category. Business checks give clear messages; database
  constraints catch races and map to 409.
- **PATCH** semantics: omitted fields are untouched; `null` is accepted only for nullable
  fields (`image_url`, `parent_id`).
- **Input hardening**: ids are capped at the `INTEGER` range, `offset` at 10,000 and
  `category_id` filters at 50, so bad input is a 422 instead of a database error or an
  expensive query. Text fields reject control characters (PostgreSQL rejects NUL). Image URLs
  must be `https` on a named public host (no IP addresses, `localhost` or embedded
  credentials), since browsers, CDNs or thumbnailers will fetch them.
- **Category moves** take a PostgreSQL advisory lock, so two concurrent moves cannot together
  create a cycle.
- **Search performance**: `pg_trgm` GIN indexes on `title` and `sku` serve the
  `ILIKE '%q%'` match; btree indexes on `price` and `category_id`. Subcategory expansion is a
  recursive CTE in the same query.

## Not in scope (next steps for production)

Must be provided outside this service: TLS termination, rate limiting and a request body size
limit (at the gateway or load balancer), and a database role for the API that can only read
and write the two tables (separate from the migration role).

Also left out: finer-grained permissions than one write role, a stored audit history (writes
are only logged), keyset pagination beyond offset 10,000, full-text search with stemming/typo tolerance,
multi-currency. Product text is stored as given, so clients must
escape it when rendering HTML.
