# Deployment

How to run the octoreview server image. [`spec.md`](spec.md) is the authority on behavior;
[`.env.example`](../.env.example) lists every setting; [`storage.md`](storage.md) covers the
bucket or media directory.

## The image

The publish workflow pushes the image to `ghcr.io/octoverse-id/octoreview`; pin an `X.Y.Z` tag
in production ([`versioning.md`](versioning.md) lists every tag and when it moves). Build it
locally with `make docker-build` (tag `octoreview:local`). For development, `compose.yaml` runs
the image with PostgreSQL (README "Quickstart"); it turns DEBUG on and is not a deployment
template.

- Python 3.15 slim, pinned by digest; the locked runtime dependencies plus every storage extra;
  no dev tools.
- Runs as the unprivileged user `app` (uid and gid 1001). The source under `/app` is read-only to
  it; `/var/lib/octoreview/media` is the only path it writes.
- `DJANGO_DEBUG=false` by default, so development secret fallbacks never apply.
- The entrypoint runs `manage.py check` and exits on a configuration error instead of serving.
  Every boot error names the variable and the fix.
- `make docker-smoke` (the CI `docker` job) checks all of the above, starts the container, and
  asserts that both health endpoints answer, the schema and docs pages serve self-hosted assets
  under their CSP with Try it out off (`docs`), a HEAD response carries no body and the schema's
  `Content-Length` (`head`), and every log line is JSON. With the admin on and the docs off, it
  checks the console's login page and stylesheet and the docs routes' JSON 404 (`docs_off`).

## Running it

The minimum set, beyond your storage settings (`.env.example` explains each):

```sh
docker run -d --name octoreview -p 8000:8000 \
  -e DJANGO_SECRET_KEY=... \
  -e OCTOREVIEW_SERVICE_TOKEN_PEPPER=... \
  -e OCTOREVIEW_ERASURE_HMAC_KEY=... \
  -e DATABASE_URL=postgres://octoreview:...@db:5432/octoreview \
  -e DJANGO_ALLOWED_HOSTS=reviews.example.com \
  -e OCTOREVIEW_STORAGE_LOCATION_ID=aws-ap-southeast-3-reviews \
  -e OCTOREVIEW_STORAGE_BACKEND=s3 \
  -e OCTOREVIEW_STORAGE_S3_BUCKET=reviews \
  -e OCTOREVIEW_STORAGE_S3_REGION=ap-southeast-3 \
  octoreview:local
```

Generate each secret with
`python3 -c "import secrets; print(secrets.token_urlsafe(48))"`. `OCTOREVIEW_ERASURE_HMAC_KEY`
never rotates (erasure markers depend on it).

**Migrations are a deploy step.** The container does not migrate on start. Run them once per
release, before the new pods take traffic (a Kubernetes Job or init container):

```sh
docker run --rm <same environment> octoreview:local python manage.py migrate --noinput
```

**The admin console.** Off by default; `OCTOREVIEW_ADMIN_ENABLED=true` mounts it at `/admin/`
for superusers ([`operations.md`](operations.md) "Admin console"). Its static files are collected
at build time and served by the app (WhiteNoise), so nothing else needs to serve `/api/static/`.
Its development controls (adding and editing data) need DEBUG and stay off in production: leave
`OCTOREVIEW_ADMIN_DEV_CRUD` unset, as `deploy/.env.production.example` and the manifests do
(`check --deploy` warns `octoreview.W003` when it is set with DEBUG off).

**The API reference.** On by default, because the contract is public
([`spec.md`](spec.md) section 5.4). `/api/docs/redoc/` (Redoc) is for reading and searching the
reference; `/api/docs/swagger/` (Swagger UI) is for exploring and calling endpoints; `/api/docs/`
leads to Redoc, and `/api/schema/` serves `docs/openapi.yaml` itself. None needs a key.
- The pages load their assets from `/api/static/` on the same host and carry a CSP that blocks
  every third-party host, so any proxy or ingress that routes `/api/` serves them.
- Swagger's "Try it out" is off unless `OCTOREVIEW_API_DOCS_TRY_IT_OUT=true`; while it is off,
  the page is a read-only reference with no Authorize button. Keep it off in production: service
  keys stay on your backend. `manage.py check --deploy` warns (`octoreview.W002`) when it is on
  with DEBUG off.
- `OCTOREVIEW_API_DOCS_ENABLED=false` turns the pages and the schema route off (the JSON 404).
- Page weight: a Swagger view fetches about 2.0 MB of JavaScript and CSS (0.54 MB gzipped), a
  Redoc view about 1.1 MB (0.33 MB); WhiteNoise serves precompressed files with a 60-second
  `max-age`. On a public host, cache `/api/static/` at the edge or in the proxy: otherwise every
  page view pulls those bytes from the app's gthread workers, and a compose deployment without a
  proxy buffers no slow client.

> **Upgrading to a release with the docs pages.** Static files move from `/static/` to
> `/api/static/`, so a proxy that routes `/api/` serves the pages and the console's assets with no
> change, and a proxy rule written for `/static/` can go. `OCTOREVIEW_API_DOCS_ENABLED=false`
> turns the pages off.

**Health.** `GET /api/v1/health/live` answers while the process serves.
`GET /api/v1/health/ready` also checks the database; it never calls storage, so a storage blip
does not take every pod out of rotation.

**The local backend in a container.** Mount a volume at `/var/lib/octoreview/media`, owned by uid
1001, and set `OCTOREVIEW_MEDIA_ROOT` to it. Only one replica can serve those files; use the `s3`
backend for anything larger (Kubernetes requires a cloud backend).

## Gunicorn

`gunicorn.conf.py` reads these variables:

| Variable | Default | Notes |
| --- | --- | --- |
| `WEB_CONCURRENCY` | 2 | worker processes; about 2 x cores + 1 |
| `GUNICORN_WORKER_CLASS` | `gthread` | keeps the worker heartbeat alive while a thread waits on storage |
| `GUNICORN_THREADS` | 8 | per worker; keep it above `OCTOREVIEW_MAX_CONCURRENT_COMPLETIONS` (4), since each completion holds a thread for its copy |
| `GUNICORN_TIMEOUT` | 30 | worker heartbeat timeout, not a request limit under `gthread` |
| `GUNICORN_GRACEFUL_TIMEOUT` | 25 | keep it under the pod's `terminationGracePeriodSeconds` (30) |
| `GUNICORN_KEEPALIVE` | 5 | seconds |
| `GUNICORN_MAX_REQUESTS`, `GUNICORN_MAX_REQUESTS_JITTER` | 1000, 100 | recycles workers to bound memory |
| `GUNICORN_LOG_LEVEL` | `info` | |
| `GUNICORN_ACCESS_LOG` | off | the app already logs each request with its route template; when on, the access log is scrubbed JSON too |
| `GUNICORN_BIND` | `0.0.0.0:8000` | |

Logs go to stderr as JSON. Media token paths and signed query parameters (`X-Amz-*` and the
like) are scrubbed from every message.

## Reverse proxy and load balancer

- **Idle timeouts and `complete`.** `POST /api/v1/reviews/{id}/media/{media_id}/complete` copies
  the upload inside the request, for up to `OCTOREVIEW_COMPLETE_LEASE_SECONDS` (900). Ingress and
  load-balancer idle timeouts are often 60 seconds. A proxy 504 does not stop the copy: a retry
  answers 409 `complete_in_progress` with `Retry-After` until the first attempt finishes, and the
  SDKs handle that. Raise the idle timeout on that path if your largest videos take longer than
  the default to copy.
- **Upload bodies on the local backend.** Uploads stream through the server on
  `PUT /api/v1/media-uploads/{token}`. Allow bodies up to your largest `max_video_bytes` there
  (500 MiB at most), and stream them instead of buffering. For nginx:

  ```nginx
  location /api/v1/media-uploads/ {
      client_max_body_size 500m;
      proxy_request_buffering off;
      proxy_pass http://octoreview;
  }
  ```

  On `s3`, bytes go straight to the bucket and never reach the proxy.
- **A separate media host for the local backend.** Serve `/api/v1/media-files/` from its own
  hostname (for example `media.reviews.example.com`), so user-uploaded bytes never share an origin
  with anything that holds cookies. The responses already send `nosniff`, a sandbox CSP and
  `Cross-Origin-Resource-Policy`.
- **Logs.** The two token paths carry bearer tokens in the URL. Redact
  `/api/v1/media-uploads/<token>` and `/api/v1/media-files/<token>` in proxy and CDN logs, as the
  server does in its own.

## Kubernetes

`deploy/kubernetes/` holds plain manifests for the `octoreview` namespace. Kubernetes runs
several replicas, so it needs the `s3` backend ([`storage.md`](storage.md)).

1. Edit `configmap.yaml` (hosts, bucket, region, CORS origins, webhook URL) and create the
   Secret from `secret.example.yaml`'s keys, through your secret manager or
   `kubectl -n octoreview create secret generic octoreview-secrets --from-env-file=secrets.env`.
2. On EKS, point `serviceaccount.yaml`'s `eks.amazonaws.com/role-arn` at a role with the IAM
   policy in [`storage.md`](storage.md) (IRSA). Elsewhere, use your platform's workload identity,
   or put `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` in the Secret.
3. Apply in order:

   ```sh
   kubectl apply -f namespace.yaml -f serviceaccount.yaml -f configmap.yaml
   kubectl -n octoreview apply -f migrate-job.yaml
   kubectl -n octoreview wait --for=condition=complete job/octoreview-migrate --timeout=300s
   kubectl -n octoreview apply -f deployment.yaml -f service.yaml -f ingress.yaml
   kubectl -n octoreview apply -f dispatcher-cronjob.yaml -f cleanup-media-cronjob.yaml \
     -f prune-outbox-cronjob.yaml -f recompute-check-cronjob.yaml
   ```

Every pod runs as uid 1001 with a read-only root filesystem, no Kubernetes API token and the
image's fail-closed entrypoint. The probes call `/api/v1/health/*` with `Host: 127.0.0.1`, which
the ConfigMap's `DJANGO_ALLOWED_HOSTS` keeps. The Ingress (ingress-nginx annotations) allows
900-second reads for `complete`.

**Upgrading.** Every manifest names the same image tag (`make version-check` enforces it at
release). Delete and re-apply the migrate Job with the new tag and wait for it, then apply the
edited ConfigMap, the Deployment and the CronJobs. Pods read the environment at start, so after a
ConfigMap-only change run `kubectl -n octoreview rollout restart deployment/octoreview`. The
docs pages need no Ingress change (they sit under `/api/`); to confirm, fetch one asset through
the public host, for example
`curl -sI https://reviews.example.com/api/static/drf_spectacular_sidecar/swagger-ui-dist/swagger-ui.css`.

## Single host with Docker

`deploy/docker/compose.yaml` runs the published image on one host. It runs PostgreSQL, a one-shot
`migrate`, the API on `127.0.0.1:8000` behind your TLS proxy, the outbox dispatcher (every
minute) and `cleanup_media` (every 15 minutes). Copy `deploy/.env.production.example` to
`deploy/docker/.env`, fill it in, and start it from that directory with `docker compose up -d
--wait`; the file's header lists the steps, and the README's "Installation (production)" walks
through each value. The local backend works here (single host), on the `media` volume.

On a first install, set `COMPOSE_PROJECT_NAME=octoreview-prod` in `deploy/docker/.env`. Unset,
the project takes the directory name `docker`, as does any other project started from a `docker`
directory, and compose then replaces that project's containers with the same service names. The
development stack is the project `octoreview`. An existing install keeps its project name
(volume `docker_pgdata`): a new name starts an empty database.
Stop the development stack before this one on the same host, because both publish
`127.0.0.1:8000`.

After either deployment, run the smoke test ([`operations.md`](operations.md) "Smoke test").

## Troubleshooting

- **404 on `/api/docs/`.** The docs are off (`OCTOREVIEW_API_DOCS_ENABLED=false`), or the image
  predates them (`1.0.0`). With DEBUG off, the JSON 404's message names the path.
- **A blank docs page.** The static files were not collected (an `/api/static/` file answers 404,
  with a message saying so), or a bundle fails to start (the browser console says which). The
  page itself says so after 10 seconds and links `/api/schema/`.
- **`octoreview.E001`: docs/openapi.yaml not found.** The docs routes serve that file, so the
  check fails while the docs are on and it is missing. The entrypoint runs the check before every
  command, so the migrate Job and the CronJobs stop with it. Ship `docs/` in the image (the
  published image does), or set `OCTOREVIEW_API_DOCS_ENABLED=false`.
- **`octoreview.W002`: Try it out is on with DEBUG off.** It shows under
  `manage.py check --deploy`. Set `OCTOREVIEW_API_DOCS_TRY_IT_OUT=false` in production; on a
  staging server that wants Try it out, the warning is expected.
