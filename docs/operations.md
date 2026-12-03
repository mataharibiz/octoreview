# Operations

Running octoreview day to day: what it reports, what to alert on, the scheduled jobs, and what
to do when something fails. [`spec.md`](spec.md) section 16 is the authority;
[`deployment.md`](deployment.md) covers the image and [`storage.md`](storage.md) the bucket.

## Logs and metrics

Every log line is one JSON object on stderr. There is no metrics endpoint: a metric is a log line
with a `metric` field, and your log pipeline counts and aggregates it. For example:

```json
{"level": "INFO", "logger": "octoreview.metrics", "message": "storage.call", "metric": "storage.call", "backend": "s3", "operation": "finalize", "latency_ms": 41.3, "outcome": "ok"}
```

Metric fields carry scope ids, kinds, reasons and counts, never personal data (no author ids,
titles or bodies). Request logs record the route template and the request id, never the raw path.

| Metric | Fields | Emitted |
| --- | --- | --- |
| `review.created` | `tenant_id`, `application_id` | a review was created (after commit) |
| `review.published` | same | a review became public, at creation or by moderation |
| `review.rejected` | same | a moderator rejected a review |
| `media.intent` | scope, `kind`, `backend`, `size_bytes` | an upload intent created a row (not on a replay) |
| `media.ready` | same | `complete` published a media item |
| `media.rejected` | scope, `kind`, `backend`, `reason` | `complete` rejected the bytes: `size_mismatch`, `type_mismatch`, `type_not_allowed`, `too_large`, `over_limit` or `over_quota` |
| `quota.rejected` | scope, `kind`, `backend`, `stage` | the storage quota refused an upload, at `intent` (409) or `complete` (422) |
| `storage.call` | `backend`, `operation`, `latency_ms`, `outcome` | every storage protocol call: `sign_upload`, `stat`, `read_head`, `finalize`, `delete`, `sweep_staging`, `lifecycle`. Read-URL signing is not counted (a list signs one URL per media item). |
| `cleanup_media.deleted` | `count`, `swept`, `backend` | each `cleanup_media` run |
| `cleanup_media.failed` | `count`, `backend` | each `cleanup_media` run |
| `erase.completed` | scope, `reviews_redacted`, `pending_media_deletes` | an author erasure finished its last batch |
| `outbox.lag_seconds` | `seconds`, `backlog` | each dispatcher run: the age of the oldest deliverable event |
| `outbox.dead_letter_count` | `count` | each dispatcher run |
| `outbox_dispatch_summary` | per-run counts, `backlog`, `lag_seconds` | each dispatcher run |

`storage.call` outcomes: `ok`; `missing` (a `stat` found nothing, as when a client completes
before uploading); `precondition_failed` (the upload changed during `complete`); `final_exists`
(an earlier attempt already published the bytes); `credentials_expiring`; and `error`. Only
`error` is a fault. The others are answers the protocol expects.

## Smoke test

`scripts/smoke-upload.sh` checks a deployed instance end to end: health, create a review,
upload a photo through intent, PUT and complete, then fetch its URL and compare the bytes. It
deletes the media item and the review it created, names the failed step and its request id, and
never prints the key. Give it a key for a dedicated smoke application (scopes `reviews:read`,
`reviews:write`, `media:write`):

```sh
OCTOREVIEW_BASE_URL=https://reviews.example.com OCTOREVIEW_API_KEY=... \
OCTOREVIEW_TENANT_ID=example OCTOREVIEW_SMOKE_APPLICATION_ID=smoke scripts/smoke-upload.sh
```

Each request may take `OCTOREVIEW_CURL_MAX_TIME` seconds (default 60); a stalled one fails its
step with curl's timeout. The script does not read `~/.curlrc`. An mTLS ingress in front of the
API gets the PEM client certificate in `OCTOREVIEW_CURL_CERT` (curl's `--cert`,
`FILE[:PASSWORD]`; convert a PKCS#12 bundle with `openssl pkcs12`) and its key in
`OCTOREVIEW_CURL_KEY`; a store on another origin never gets it. curl itself reads a private CA
bundle from `CURL_CA_BUNDLE` and a proxy from `https_proxy`: export them (in an env file too).
An `https://` proxy with a private CA needs its bundle in `OCTOREVIEW_CURL_PROXY_CACERT`;
`CURL_CA_BUNDLE` does not cover it.
Run it after each deployment and from your monitoring on a schedule.
A failed `upload_put` or `media_fetch` points at the bucket (CORS, credentials, a presign host
the network cannot reach); `check_storage` from a pod narrows it down. The CI
`compose-quickstart` job runs it against the compose stack on both backends.

## Alerts

| Alert | Condition | First look |
| --- | --- | --- |
| Outbox lag | `outbox.lag_seconds` `seconds` above 600 | Is the dispatcher running? Is the webhook receiver answering? |
| Storage errors | `storage.call` with `outcome` `error` above 5% of all `storage.call` for 5 minutes | `manage.py check_storage` names the failing step; see below |
| Cleanup failing | `cleanup_media.failed` `count` above 0 on every run for 1 hour | The command lists the failed keys on stderr and exits 1 |
| Dead letters | `outbox.dead_letter_count` `count` above 0 | Fix the receiver, then replay once by hand: `dispatch_outbox_events --retry-failed` (it ignores the backoff and gives dead letters a fresh retry budget) |

## Scheduled jobs

`deploy/kubernetes/` ships each as a CronJob with `concurrencyPolicy: Forbid`, and
`deploy/docker/compose.yaml` runs the dispatcher and cleanup as loops. Elsewhere, schedule them
with the same image and environment as the server:

| Command | Schedule | Why |
| --- | --- | --- |
| `python manage.py dispatch_outbox_events` | every minute | delivers events (webhook transport) and retries failed ones after their backoff; never schedule `--retry-failed`, which replays dead letters |
| `python manage.py cleanup_media` | every 15 minutes | deletes abandoned uploads and the media of removed reviews; exits 1 on a failed key |
| `python manage.py prune_outbox_events` | daily | drops delivered and old dead-letter events (`--published-older-than`, `--dead-letter-older-than`) |
| `python manage.py recompute_ratings --check` | nightly | exits non-zero and lists rating or media-count mismatches; writes nothing |

## When something fails

- **503 `storage_unavailable`** (`details.backend`, `details.operation`). The bucket or the disk
  is failing. Run `manage.py check_storage` from a server pod: it names the step, and for S3 the
  likely missing permission. Clients retry after `Retry-After`. Readiness never calls storage, so
  pods stay in rotation and reviews without media keep working.
- **503 `storage_credentials_expiring`.** The role credentials could not be refreshed (STS or
  IRSA trouble). URLs never outlive their credential, so the server refuses to sign until it
  can. Check the pod's service account and STS reachability.
- **503 `too_many_completions`.** More than `OCTOREVIEW_MAX_CONCURRENT_COMPLETIONS` completions
  are copying in one process. Clients retry; scale out, or raise the cap together with
  `GUNICORN_THREADS`.
- **409 `complete_in_progress` after a proxy 504.** The first `complete` is still copying inside
  its lease; see the idle-timeout note in [`deployment.md`](deployment.md).
- **`recompute_ratings --check` reports a mismatch.** Run `recompute_ratings` without `--check`
  to rebuild the aggregates, then look for a code path that wrote around the lifecycle service.

## Privacy and retention

- **Token paths in logs.** `/api/v1/media-uploads/<token>` and `/api/v1/media-files/<token>`
  carry bearer tokens, and presigned URLs carry signatures in their query strings (`X-Amz-*`).
  The server scrubs both from its own logs; redact them in proxy, load-balancer and CDN logs as
  well.
- **Erasure and copies.** `POST /authors/erase` (or `manage.py erase_author`) redacts the
  author's reviews and marks their media for deletion, per application (`cleanup_media` deletes
  the objects), and emits `author.erased` so webhook consumers purge their copies. It cannot reach copies outside the database and bucket:
  - **CDN.** In public-CDN mode (`OCTOREVIEW_MEDIA_PUBLIC_BASE_URL`), purge the erased media's
    URLs, or keep the CDN TTL short.
  - **Backups.** Database and bucket backups keep erased data until they expire; give them a
    retention you can state in your privacy policy.
  - **Logs.** Request logs hold no review content, but your pipeline's retention still applies.
  - **Bucket versioning.** Keep it off, or expire noncurrent versions ([`storage.md`](storage.md)).

## Admin console

An optional operator console at `/admin/` (django-unfold), for looking things up and moderating
by hand, and on a local stack for adding and editing data. The REST API stays the product
surface.

- **Turning it on.** Set `OCTOREVIEW_ADMIN_ENABLED=true` (off in the image; on for `make run` and
  in compose). When off, `/admin/` does not exist. Create a login:
  - `make run`: `make superuser` prompts for a username, email and password, migrating first so
    it works before the first `make run`. Without a terminal (CI, a script), set the password
    in the environment: `DJANGO_SUPERUSER_PASSWORD=... make superuser` creates `admin`
    (`admin@example.com`; `DJANGO_SUPERUSER_USERNAME` and `DJANGO_SUPERUSER_EMAIL` change them).
    Give it the same `DATABASE_URL=...` you gave `make run`, if any.
  - Compose: `docker compose exec octoreview python manage.py createsuperuser`.
  - Anywhere else: `python manage.py createsuperuser` with the server's environment.
- **Who gets in.** Active superusers only; a staff account without superuser cannot enter.
- **Finding a page.** The sidebar groups the pages by task: Moderation (Reviews, Review media,
  Review revisions), Entities (Entities, Application settings), Diagnostics (Audit logs, Outbox
  events) and Access (Service clients, Service client grants, Users, Groups). The home page lists
  the same groups with one line on what each page holds; below 1280px wide, where the sidebar
  starts closed, it is the first menu.
- **Keys.** With focus outside a form field (a text box or a checkbox; Tab to a link first),
  Ctrl+K (Cmd+K on macOS) finds a page by name, the two moderation queues and the home page
  included; `[` shows or hides the sidebar, does not move focus, and may not fire on keyboard
  layouts that type `[` with AltGr; Shift+? lists every shortcut.
- **Moderation queues.** Reviews and Review media each have an "Awaiting moderation" tab: pending
  reviews, and ready media waiting for approval, oldest first unless you sort by a column. A
  review waits there when its application was in pre-moderation as the review was created, and a
  file added to a published review when its application was in pre-moderation as its upload
  completed. Switching the mode back leaves waiting items waiting until someone decides them. An
  application with no settings row, or an empty mode, auto-publishes; Application settings shows
  the mode in effect.
- **What it does.**
  - Every octoreview model is read-only unless the development controls are on (below):
    service clients (the key hash never shows), service client grants, entities, application
    settings, reviews, revisions, media, audit logs and outbox events. Users and Groups are editable Django auth models; their edits show on each
    account's or group's History page (Django's `django_admin_log`), not in Audit logs. Groups
    grant nothing: the console admits superusers only.
  - Moderation actions call the same lifecycle services as the API, recorded with the actor
    `admin:<username>`. Reviews can be rejected, hidden or removed. Publishing a review or
    approving a media item first shows a confirmation page that lists the content, each row's
    tenant and application, and a link to each file; a review that changed after that page
    rendered is refused, and you reload it. One confirmation takes at most 100 items. Selected
    items that left the list before the action (someone else decided them, or they no longer
    match its filter) are named in a warning and left untouched. When the list shrinks past the
    page you are on, the action still runs and you land on the list's last page.
  - Review revisions are decided through the API, not the console ("Deciding a review revision"
    below).
- **In production.** Serve it over HTTPS to trusted operators only (a VPN or an IP allowlist on
  `/admin/`). `manage.py check --deploy` warns (`octoreview.W001`) while it is on with DEBUG off.
  Its static files are collected into the image and served by the app.

#### Development controls

On a local stack the console can also add and edit data, so you can try the moderation queues,
the rating summary or an SDK against rows you made by hand. Applications still create and change
everything through `/api/v1`; nothing here changes the API.

- **The gate.** The controls exist only while all three hold, read on every request:
  `OCTOREVIEW_ADMIN_ENABLED=true`, `OCTOREVIEW_ADMIN_DEV_CRUD=true` and `DJANGO_DEBUG=true`.
  `make run` and Compose set the first two (DEBUG is already on there):
  `OCTOREVIEW_ADMIN_DEV_CRUD=false make run` or `OCTOREVIEW_ADMIN_DEV_CRUD=false make up` keeps the
  console read-only. While they are on, the header shows a "Development CRUD" badge and each
  add or editable change form starts with a note. With any one off, every octoreview page is
  read-only exactly as above. `manage.py check --deploy` warns (`octoreview.W003`) while the flag
  is on with DEBUG off: it does nothing there, so unset it.
- **A published image.** An image from the first release whose CHANGELOG lists the controls
  has them with `DJANGO_DEBUG=true`, `OCTOREVIEW_ADMIN_ENABLED=true` and
  `OCTOREVIEW_ADMIN_DEV_CRUD=true`; 1.1.0 and earlier have none.
- **What each page can change.** Every write goes through the same domain service as the API,
  with the actor `admin:<username>`, so it leaves the same audit rows and outbox events.
  - Application settings: add a tenant and application's settings, or change them. A blank
    field means "inherit" (stored as null), and each field's help names the value that then
    applies. Blanking every field is the reset; there is no delete. The add form opens with
    tenant `demo` and application `storefront` (the demo key's), and a link can prefill any
    field, for example `/admin/entities/applicationsettings/add/?application_id=storefront-queue`.
  - Entities: add one (tenant, application, an optional namespace type and id, type, external
    id, metadata, media overrides), change its metadata, overrides and Active flag, or select
    some and run "Deactivate selected entities" (at most 100; turning Active back on in the
    change form reactivates one). The key fields are fixed once the entity exists.
  - Reviews: add one for an entity (search the picker, or add the entity there with "Add
    another entity" in the menu beside it); its status follows the application's moderation
    mode, as through the API. Change a pending or published review's rating, title, body,
    metadata, author metadata and verified-purchase flag. Under pre-moderation, a published
    review's rating, title and body wait as a pending revision ("Deciding a review revision"
    below) and the page says which fields applied now and which wait. Rejected, hidden and removed reviews stay read-only. Source ref and the
    verified-purchase flag need the `reviews:attest` scope through the API; the console is a
    superuser tool and does not check it.
  - Review media: "Delete selected media" removes the files from storage after a confirmation
    page (at most 100); each row stays as `deleted` for audit. A file stored under another
    storage location than this server's is not attempted. When storage does not confirm, the
    row stays `deleting`, no further file in that run is attempted, and the message names the
    request id; the server log's `console.media_delete_incomplete` line lists the media ids.
    Selecting them again does not retry: run `make cleanup-media` (with the same overrides you
    gave `make run`) or, for Compose, `docker compose exec octoreview python manage.py
    cleanup_media` once storage is back.
  - Service clients: "Add service client" mints a key with one grant (tenant, an optional
    application, global rows, one namespace or the namespace wildcard, and its scopes), as
    `manage.py create_service_token` does; a client that needs two grants gets two keys. The
    next page shows the key once, with the same lines `seed` writes to `.octoreview-dev.env`;
    keep them in a file of your own, since `make run` and `make dev-env` write that file with
    the demo key. Sending the same form twice (a reload, Back) mints nothing more: the error
    names the key the first send made. "Revoke selected keys" lists each key's grants on a
    confirmation page first (at most 100); a revoked key answers 401 at once, and revoking the
    demo key means restarting `make run`, or `docker compose restart octoreview` then `make
    dev-env`, for a new one. A key's own page stays read-only, and neither the add nor a revoke
    writes an audit row (History records both), as with the commands.
- **When a save is refused.** A mistake the form can see (a value outside the API's rules, a key
  that already exists) is an error beside the field, with what you typed kept. A refusal from a
  service reloads the page with "Nothing was saved: <message> (<code>; request <id>). Enter the
  values again."; an API code links to [`errors.md`](errors.md). The console's own codes:

  | Code | Meaning |
  | --- | --- |
  | `stale_form` | The row changed since you opened the page (an API call or another tab); reload it and enter the change again. |
  | `review_not_editable` | The review was rejected, hidden or removed since the page opened. |
  | `entity_inactive` | The entity is inactive; reactivate it on its Entities page first. |
  | `settings_exist`, `entity_exists`, `review_exists` | The row already exists; the error links to it. |
  | `invalid_namespace` | Namespace type and id go together, or both stay blank for global; on a key, a namespace needs an application and cannot go with the wildcard. |
  | `entity_created_concurrently` | Another request created the same entity a moment before the save. |
  | `expiry_in_past` | A key's expiry must be in the future, or blank for none. |
  | `form_already_submitted` | This add-key form already minted a key; the error links to it. |
  | `form_token_missing` | The add-key form lost its one-use token; open "Add service client" again. |

  If the page after "Add service client" fails, that request creates no key and the console
  answers "The key page failed; this request created no key (request <id>)"; the server log's
  `console.service_key_page_failed` line has the error. A double-click on Save sends the form
  twice and mints one key: on PostgreSQL the second send is refused with
  `form_already_submitted`, which names the key; on `make run`'s SQLite it can lose the single
  writer and answer that failed page instead, so check Service clients before adding the key
  again.

  On `make run`'s SQLite database two writes at the same moment (a save while a quickstart
  runs) can fail with "database is locked", SQLite's single writer; save again.
- **Starting over.** Nothing is hard-deleted, so to start from an empty database: for `make
  run`, stop it, `rm -rf db.sqlite3 var/media .octoreview-dev.env`, and run `make run` and `make
  superuser` again; for Compose, `make down`, `docker compose down -v`, `make up`, and create the
  login again.

### Filling a local moderation queue

The queues fill only while an application is in pre-moderation, and the demo application
auto-publishes.

**From the console** (development controls on: `make run` or `make up`, signed in). This path
uses its own application, `storefront-queue`, so `storefront` keeps auto-publishing for `make
quickstart` and the SDK quickstarts:

1. Open <http://127.0.0.1:8000/admin/entities/applicationsettings/add/?application_id=storefront-queue&moderation_mode=pre_moderation>.
   The form shows tenant `demo`, application `storefront-queue` and moderation mode
   Pre-moderation. Save: Application settings lists `demo / storefront-queue` in
   `pre_moderation`.
2. Entities, "Add entity": tenant `demo`, application `storefront-queue`, entity type `product`,
   external id `sku-queue-1`. Save: the list shows `product / sku-queue-1`.
3. Reviews, "Add review": search the entity picker for `sku-queue-1` and pick `demo /
   storefront-queue / global / product/sku-queue-1`, author id `queue-1`, rating 4, title
   `Waiting 1`. Save: the message says it was added as pending. Add a second the same way with
   author id `queue-2` and title `Waiting 2`.
4. Reviews, "Awaiting moderation" lists the 2 reviews. Select `Waiting 1`, run "Publish selected
   reviews (after confirming their content)" and confirm: the queue shows 1.
5. The Review media queue needs an uploaded file, which goes through the API with a key for
   `storefront-queue` (the demo key covers only `storefront`). Service clients, "Add service
   client": name `queue-media`, tenant `demo`, application `storefront-queue`, scope
   `media:write`. Save: the next page shows the key once.
6. Open the published review `Waiting 1` from Reviews and copy its id from the address bar
   (`/admin/reviews/review/<id>/change/`). Fill in the key and that id on the first two lines
   below and run the block: Review media, "Awaiting moderation" then lists 1 photo.

   ```sh
   (
   key='paste the key from step 5'
   review='paste the review id from step 6'
   # The photo and the signed upload URL stay in a temporary directory, removed when the block ends.
   dir=$(mktemp -d); trap 'rm -rf "$dir"' EXIT
   auth=(-H "Authorization: Bearer $key" -H "X-Tenant-ID: demo")
   api=http://127.0.0.1:8000/api/v1
   app=storefront-queue
   python3 - "$dir/photo.png" <<'PY'
   import struct, sys, zlib
   def chunk(kind, data):
       return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
   png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
   png += chunk(b"IDAT", zlib.compress(b"\x00\xff\x99\x00")) + chunk(b"IEND", b"")
   open(sys.argv[1], "wb").write(png)
   PY
   size=$(wc -c < "$dir/photo.png" | tr -d ' ')
   curl -q -sSf "${auth[@]}" -H 'Content-Type: application/json' \
     "$api/reviews/$review/media?application_id=$app" \
     -d "{\"kind\": \"image\", \"content_type\": \"image/png\", \"size_bytes\": $size}" > "$dir/intent.json"
   media=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["data"]["media"]["id"])' "$dir/intent.json")
   python3 -c 'import json, sys; u = json.load(open(sys.argv[1]))["data"]["upload"]
   print(u["url"]); [print(f"{k}: {v}") for k, v in u["headers"].items()]' "$dir/intent.json" > "$dir/upload.txt"
   headers=(); while IFS= read -r h; do headers+=(-H "$h"); done < <(tail -n +2 "$dir/upload.txt")
   curl -q -sSf -X PUT "${headers[@]}" --data-binary @"$dir/photo.png" "$(head -n 1 "$dir/upload.txt")"
   curl -q -sSf "${auth[@]}" -H 'Content-Type: application/json' -d '{}' > /dev/null \
     "$api/reviews/$review/media/$media/complete?application_id=$app"
   )
   ```

   On another port (`make run PORT=...`, `OCTOREVIEW_PORT`), change `api=` to match.
7. When you are done, Service clients: select `queue-media`, run "Revoke selected keys (development;
   after confirming)" and confirm. The key now answers 401.

The blocks below fill the same queues through the API alone, with the demo key and
`storefront`.

**Through the API.** On the Compose stack (`make up`) or `make run`, these two blocks put two
reviews in the Reviews queue and one photo in the Review media queue, using the variables in
`.octoreview-dev.env`. Block 1 saves the application's settings, switches only the moderation
mode, and creates two reviews:

```sh
. ./.octoreview-dev.env
auth=(-H "Authorization: Bearer $OCTOREVIEW_API_KEY" -H "X-Tenant-ID: $OCTOREVIEW_TENANT_ID")
api=$OCTOREVIEW_BASE_URL/api/v1
app=$OCTOREVIEW_APPLICATION_ID
curl -q -sSf "${auth[@]}" "$api/applications/$app/settings" | python3 -c 'import json, sys
d = json.load(sys.stdin)["data"]
keys = ("max_images", "max_videos", "max_image_bytes", "max_video_bytes",
        "allowed_content_types", "moderation_mode", "max_storage_bytes")
print(json.dumps({k: d[k] for k in keys}))' > queue-settings.json
python3 -c 'import json; d = json.load(open("queue-settings.json"))
d["moderation_mode"] = "pre_moderation"; print(json.dumps(d))' |
  curl -q -sSf -X PUT "${auth[@]}" -H 'Content-Type: application/json' -d @- \
    "$api/applications/$app/settings" > /dev/null
for n in 1 2; do
  curl -q -sSf "${auth[@]}" -H 'Content-Type: application/json' "$api/reviews" -d "{
    \"application_id\": \"$app\", \"entity_type\": \"product\", \"external_id\": \"sku-queue\",
    \"author_id\": \"queue-$n-$(date +%s)\", \"rating\": 4, \"title\": \"Waiting $n\"}" |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["data"]["id"])'
done > queue-reviews.txt
```

Both reviews now wait under Reviews, "Awaiting moderation". Publish one from there. Block 2 then
adds a photo to the published review, which waits under Review media, "Awaiting moderation",
and puts the saved settings back:

```sh
(
# The photo and the signed upload URL stay in a temporary directory, removed when the block ends.
dir=$(mktemp -d); trap 'rm -rf "$dir"' EXIT
. ./.octoreview-dev.env
auth=(-H "Authorization: Bearer $OCTOREVIEW_API_KEY" -H "X-Tenant-ID: $OCTOREVIEW_TENANT_ID")
api=$OCTOREVIEW_BASE_URL/api/v1
app=$OCTOREVIEW_APPLICATION_ID
for id in $(cat queue-reviews.txt); do
  status=$(curl -q -sSf "${auth[@]}" "$api/reviews/$id?application_id=$app" |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["data"]["status"])')
  [ "$status" = published ] && review=$id
done
python3 - "$dir/photo.png" <<'PY'
import struct, sys, zlib
def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
png += chunk(b"IDAT", zlib.compress(b"\x00\xff\x99\x00")) + chunk(b"IEND", b"")
open(sys.argv[1], "wb").write(png)
PY
size=$(wc -c < "$dir/photo.png" | tr -d ' ')
curl -q -sSf "${auth[@]}" -H 'Content-Type: application/json' \
  "$api/reviews/$review/media?application_id=$app" \
  -d "{\"kind\": \"image\", \"content_type\": \"image/png\", \"size_bytes\": $size}" > "$dir/intent.json"
media=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["data"]["media"]["id"])' "$dir/intent.json")
python3 -c 'import json, sys; u = json.load(open(sys.argv[1]))["data"]["upload"]
print(u["url"]); [print(f"{k}: {v}") for k, v in u["headers"].items()]' "$dir/intent.json" > "$dir/upload.txt"
headers=(); while IFS= read -r h; do headers+=(-H "$h"); done < <(tail -n +2 "$dir/upload.txt")
curl -q -sSf -X PUT "${headers[@]}" --data-binary @"$dir/photo.png" "$(head -n 1 "$dir/upload.txt")"
curl -q -sSf "${auth[@]}" -H 'Content-Type: application/json' -d '{}' > /dev/null \
  "$api/reviews/$review/media/$media/complete?application_id=$app"
curl -q -sSf -X PUT "${auth[@]}" -H 'Content-Type: application/json' -d @queue-settings.json \
  "$api/applications/$app/settings" > /dev/null
)
```

Until block 2 restores the settings, the demo application stays in pre-moderation, so
`make quickstart` and the SDK quickstarts create pending reviews too. If a run stops between the
blocks, restore the settings on their own:

```sh
. ./.octoreview-dev.env
curl -q -sSf -X PUT -H "Authorization: Bearer $OCTOREVIEW_API_KEY" \
  -H "X-Tenant-ID: $OCTOREVIEW_TENANT_ID" -H 'Content-Type: application/json' \
  -d @queue-settings.json \
  "$OCTOREVIEW_BASE_URL/api/v1/applications/$OCTOREVIEW_APPLICATION_ID/settings"
```

### Deciding a review revision

Review revisions lists pending edits to published reviews; the console cannot decide them. Check
the edit on its row (open it for the body), then use a key with `reviews:read` and
`reviews:moderate` (the demo key has both), the row's "Review id" and "Revision id", and the
row's tenant and application. For a row whose Namespace type is not "global", also send its
Namespace type and Namespace id as `X-Namespace-Type` and `X-Namespace-ID` on every call.
Replace `ROW_REVIEW_ID` and `ROW_REVISION_ID` with the row's values:

```sh
. ./.octoreview-dev.env
auth=(-H "Authorization: Bearer $OCTOREVIEW_API_KEY" -H "X-Tenant-ID: $OCTOREVIEW_TENANT_ID")
api=$OCTOREVIEW_BASE_URL/api/v1
app=$OCTOREVIEW_APPLICATION_ID
review=ROW_REVIEW_ID
revision=ROW_REVISION_ID
read -r version media_version < <(curl -q -sSf "${auth[@]}" "$api/reviews/$review?application_id=$app" |
  python3 -c 'import json, sys; d = json.load(sys.stdin)["data"]; print(d["version"], d["media_version"])')
curl -q -sS "${auth[@]}" -H 'Content-Type: application/json' \
  "$api/reviews/$review/revision/approve?application_id=$app" \
  -d "{\"revision_id\": \"$revision\", \"expected_version\": $version, \"expected_media_version\": $media_version}"
# or reject it:
# curl -q -sS "${auth[@]}" -H 'Content-Type: application/json' \
#   "$api/reviews/$review/revision/reject?application_id=$app" -d "{\"revision_id\": \"$revision\"}"
```

A 409 names what moved:

- `review_changed`: the review's `version` or `media_version` moved. Read the review again and
  retry once.
- `revision_superseded`: a newer edit replaced the one you checked. Reload Review revisions,
  check the new row, and decide that one.
- `revision_stale`: the review moved past the revision's base, so approving cannot succeed.
  Reject it.

### Preview unavailable

A confirmation row shows "Preview unavailable: the <backend> storage backend could not sign a link
to this file (<cause>; request <request id>)" when the storage backend could not sign the file's
link:

- `StorageError`: the backend refused, or could not be reached.
- `CredentialsExpiring`: the backend's credentials expire before the link would.

Each page with such a row logs one warning, `console_preview_unsigned`, carrying the
`request_id` and an `event` with the number of files, the backend, the causes and up to five
media ids; search the logs by the request id. Check the backend's credentials and bucket
([`storage.md`](storage.md)), then cancel and try once more. Approving anyway approves the file
unseen: it is public while its review is published.

## Rotating secrets

| Secret | How |
| --- | --- |
| `OCTOREVIEW_MEDIA_TOKEN_SECRET` (local backend) | Move the current value to `OCTOREVIEW_MEDIA_TOKEN_SECRET_PREVIOUS`, set a new one, deploy. Tokens name the secret that signed them, so URLs issued before the rotation keep working; drop the previous value once the longest URL lifetime (`OCTOREVIEW_UPLOAD_URL_TTL_SECONDS`, `OCTOREVIEW_MEDIA_URL_TTL_SECONDS`) has passed |
| Service keys | `create_service_token` a new key, switch the caller, then `revoke_service_token` the old prefix |
| `DJANGO_SECRET_KEY` | Replace and deploy; it signs only admin console sessions, so console users log in again |
| `OCTOREVIEW_SERVICE_TOKEN_PEPPER` | A cutover with downtime: stored key hashes depend on the pepper, so every key, old or new, stops working when it changes, and keys created before the switch are hashed with the old pepper. Create each caller's replacement key with the new pepper in that command's environment (`OCTOREVIEW_SERVICE_TOKEN_PEPPER=<new> python manage.py create_service_token ...`), then deploy the new pepper and switch the callers together. Rotate it only after a suspected leak |
| `OCTOREVIEW_ERASURE_HMAC_KEY` | Never rotate it: erased authors are recorded by its HMAC |
| S3 credentials | Use a role; botocore refreshes it. Rotate static keys by deploying the new pair |
