# Architecture

[`docs/spec.md`](spec.md) says what the service does; this page says where each piece lives.

## Layer map

Layers run bottom to top; a module imports only from layers below it. `make checks` enforces
this with import-linter (`[tool.importlinter]` in `pyproject.toml`).

| Layer | Module | Owns |
| --- | --- | --- |
| top | `octoreview.openapi` | `make openapi-check`: compares `docs/openapi.yaml`, `errors.md`, `events.md` and `sdk-surface.yaml` with the URLconf and the error and event registries. Also serves `/api/schema/` and the Redoc and Swagger UI pages (`views.py`, spec section 5.4) and their system checks (`octoreview.E001`, `W002`); the runtime modules never import `contract.py`, whose validator is a dev dependency |
| | `octoreview.api`, `octoreview.console` | Presentation, independent of each other. `api`: views, serializers and URL routes. `console`: the opt-in admin's registrations, moderation actions through the lifecycle services, the development controls' forms (writes through the domain services, never `obj.save()`), and its system checks |
| | `octoreview.lifecycle` | Transition tables, removal cascades, erasure (release line 1) |
| | `octoreview.media` | Media rows, upload intents, completion, signed tokens; `media.storage` holds the adapters (`local`, `s3`) and nothing else imports it; boto3 is imported only by `media.storage.s3` |
| | `octoreview.reviews` | Reviews and revisions (release line 1) |
| | `octoreview.entities` | Entities, application settings, rating aggregates (release line 1) |
| | `octoreview.service_auth` | Service clients, grants, key hashing, the DRF permission class, token commands |
| | `octoreview.audit`, `octoreview.events` | Audit log; transactional outbox, dispatcher and transports |
| bottom | `octoreview.core` | Request ids, HEAD body removal (`core/head.py`, written here), error envelope and code registry, pagination, namespace parsing, grant predicates, JSON logging, metrics |

`config/` holds settings (`settings.py`, `settings_pytest.py`), the root URLconf (which mounts
`/admin/` only when `OCTOREVIEW_ADMIN_ENABLED`, and the schema and docs routes only when
`OCTOREVIEW_API_DOCS_ENABLED`), and the admin site wiring (`admin.py`, `adminsite.py`,
`auth_admin.py`).

## Request path

```text
HeadBodyMiddleware         a HEAD response keeps its headers and loses its body (first in MIDDLEWARE)
        │
RequestContextMiddleware   request id (100-char rule), tenant header, route-template request log
        │
DRF view (octoreview.api)  @require_scopes declares the scope per method
        │
BearerTokenPermission      key → ServiceClient; X-Tenant-ID; namespace headers; canonical
(service_auth)             application_id; grant predicate (core.auth.grant_authorizes)
        │
domain services            secondary scopes via core.auth.require_permission
        │
audit row + outbox event   written in the same transaction as the change
        │
error envelope             core.errors.exception_handler for every failure, 500s included
```

## Copied from octonomy

These modules are copied from octonomy at commit `82bcd0da6e44c3bf10784028d5bea01c74a51ca0`
(2026-10-13) and adapted; octoreview never imports octonomy at runtime. When a security fix
lands in one of these modules, check the sibling service in the same PR (AGENTS.md).

| octoreview module | octonomy source | Changes |
| --- | --- | --- |
| `core/models.py` | `core/models.py` | adds `SCOPE_ID_PATTERN` (ids start with an alphanumeric) |
| `core/errors.py` | `core/errors.py` | registry of every code; `doc_url` and `retryable`; 401 split; 500 envelope |
| `core/pagination.py` | `core/pagination.py` | default 20, max 100, offset cap 10000, no next/previous links |
| `core/middleware.py` | `core/middleware.py` | inbound request ids validated to 100 characters; route template instead of path |
| `core/logging.py` | `core/logging.py` | scrubs token paths, signed query parameters, bearer and service keys, and a token-shaped `kid.payload.signature` string anywhere (the route 404 echoes the path) |
| `core/metrics.py` | `core/metrics.py` | metric names for octoreview |
| `core/auth.py`, `core/namespaces.py` | `core/auth.py`, `core/versioning.py` | no v2 surface or rollout switches; `application_mismatch` and application-wide grants per spec section 2 |
| `service_auth/models.py` | `service_auth/models.py` | unchanged |
| `service_auth/services.py` | `service_auth/services.py` | `ocr` key prefix; unknown scopes refused |
| `service_auth/permissions.py` | `core/auth.py` (`BearerTokenPermission`) | moved above `core`; 403 details `reason`, `required_scope`, `grant_scope` |
| `service_auth/management/commands/*` | same | `--json`; unknown scope exits 2 listing valid scopes |
| `audit/models.py`, `audit/services.py` | same | `aggregate_type`/`aggregate_id`; no tag columns; a missing audit context is a bug, not a skipped row |
| `events/models.py`, `events/services.py` | same | `resource_type`/`resource_id`; no actor column; payloads refuse personal fields |
| `events/dispatch.py` | `events/dispatch.py` | envelope-only logging; timestamped webhook signature; scheduled runs retry failed events after their backoff, and `--retry-failed` is an operator replay that also takes dead letters; delivered `author.erased` deleted; no namespace kill-switch |
| `Dockerfile` | `Dockerfile` | Python 3.15 (octonomy: 3.14); `uv sync --extra s3`; a writable `/var/lib/octoreview/media` for uid 1001; `collectstatic` for the admin console's and the API docs' static files, without the sidecar's `oauth2-redirect.*`; a `.dockerignore` |
| `docker-entrypoint.sh` | `docker-entrypoint.sh` | comments only |
| `gunicorn.conf.py` | `gunicorn.conf.py` | `gthread` with 8 threads by default (octonomy: `sync`, 1; spec section 7.4); formatter from `octoreview.core.logging` |
| `.github/workflows/publish-image.yml`, `.github/actions/build-publish/action.yml` | same | `vX.Y.Z-rc.N` tags publish (only their own tag); the version is read from PEP 440; `docker-smoke` on amd64 and octoreview's settings on arm64; `:edge` also gets `:sha-<commit>`; version stamps and the release-merge check skip dry runs; a dry run tolerates no release tags yet |
| `scripts/check-release-merge.sh`, `scripts/check-tag-unpublished.sh`, `scripts/resolve-latest-tag.sh` and `tests/tooling/` | same | candidates accepted; PEP 440 `rcN` read as semver `-rc.N`; a candidate resolves to its own tag only; rc tests replace octonomy's "no prerelease rules" test |
| `config/admin.py`, `config/adminsite.py`, `config/auth_admin.py` | same | renamed; no site dropdown (octonomy links Swagger there): the console home links both docs pages while their routes exist (`console/index.html`), because the dropdown cannot be opened from the keyboard and unlinks the brand from the home page |
| `config/settings.py` `UNFOLD["SIDEBAR"]` and `tests/console/test_navigation.py` | `config/settings.py` `UNFOLD["SIDEBAR"]` and `tests/admin/test_sidebar_navigation.py` (the sidebar landed in octonomy #85, `cc1cec3`) | octoreview's groups (Moderation, Entities, Diagnostics, Access); no collapsible group, because Unfold 0.102's group toggle cannot be reached from the keyboard; the console home page mirrors the sidebar (`console/index.html`); "Awaiting moderation" tabs on Reviews and Review media (`UNFOLD["TABS"]`); octonomy's `SITE_DROPDOWN` test (`9c85f3e`) not ported, since there is no dropdown |
| `console/base.py` | `core/admin_base.py` | `ReadOnlyModelAdmin` and `pretty_json` kept; `run_each` runs one lifecycle service per row for the moderation and bulk actions |
| `console/base.py` `ServiceAdminMixin` | `core/admin_base.py` `ServiceAdminMixin` at `2c742c0` (octonomy #85) | `save_model` calls `service_create` / `service_update` and copies the saved row back with `sync_persisted_instance`, as there; no `format_service_error`: the save trap shows "Nothing was saved: <message> (<code>; request <id>)" with a `DomainError` code linked to `docs/errors.md` (`trap_message`); a `ConsoleRefusal` carries refusals only the console makes; the trap catches only `DomainError` and `ConsoleRefusal`, and its reload keeps the query string, so a related-object popup stays a popup. `DevCrudMixin` on top is octoreview's own (the `dev_crud_enabled()` gate) |
| `console/admin.py` (service clients, grants, audit, outbox) | `service_auth/admin.py`, `audit/admin.py`, `events/admin.py` | octoreview's audit and outbox columns; the same safe-field allowlist for service clients |
| `console/checks.py` (`octoreview.W001`) | `core/checks.py` (`octonomy.W001`) | wording; `octoreview.W003` is octoreview's own |
| `tests/console/conftest.py` | `tests/admin/conftest.py` | `console` and `root_client` fixtures |
| `ci.yml` job `docker` | `ci.yml` job `docker` | the smoke steps live in `scripts/docker-smoke.sh` (`make docker-smoke`) and add non-root, no-dev-tools, s3-extra, fail-closed, ready-after-migrate, docs (self-hosted references, the CSP compared as a set, no `Access-Control-Allow-Origin`, after octonomy's `assert-static-served.sh`), HEAD-without-body, gthread, all-JSON-log and docs-off checks |
| `openapi/views.py` | `openapi/views.py` | `SelfContainedDocsMixin` and `SelfHostedRedocView` kept; `_static_origin` and the origin branch of `_docs_csp` dropped (`STATIC_URL` is fixed and same-origin), so the policy is the `DOCS_CSP` constant; adds the schema, index and slashless-redirect views, the JSON 405 and 406, COOP `same-origin`, and a Swagger view with the Try it out switch instead of octonomy's versioned one |
| `openapi/templates/openapi/redoc.html` | `openapi/templates/openapi/redoc.html` | adds the sidecar favicon and the docs fallback |
| `config/settings.py` `WHITENOISE_ALLOW_ALL_ORIGINS = False` | `config/settings.py` | unchanged; static files send no `Access-Control-Allow-Origin` |
