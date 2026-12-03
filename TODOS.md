# TODOS

Staged in the `octoreview/` workspace during planning. The server repository's first commit moves
this file to `server/TODOS.md`. Each item was deferred by the 2026-11-18 /autoplan CEO review of
`octoreview-plan.md`.

## Product

### PRD-1: Helpfulness votes — DEFERRED

- **What:** "Was this review helpful?" votes per review, one per voter id, plus a
  `most_helpful` sort.
- **Why:** Long review lists need a quality signal beyond recency and stars.
- **Pros:** Better default ordering on busy entities.
- **Cons:** New table, new uniqueness rule, vote-stuffing defenses.
- **Context:** The v1 data model leaves room: votes hang off `Review` by id.
- **Effort:** human M / CC S. **Priority:** P2.
- **Trigger:** an integrating app asks for helpful-first sorting.

### PRD-2: Merchant / owner replies — DEFERRED

- **What:** One public reply per review from the entity owner, with its own moderation status.
- **Why:** Marketplaces expect sellers to answer reviews.
- **Pros:** Closes the loop for negative reviews.
- **Cons:** Needs an owner identity model (namespace + actor), new events and audit types.
- **Context:** The v1 namespace axis is the natural owner boundary.
- **Effort:** human M / CC S. **Priority:** P2.
- **Trigger:** an operator running a marketplace asks for seller replies. Gate rev 4 item q4
  (2026-11-18) keeps it deferred until then.

### PRD-3: Multi-criteria ratings — DEFERRED

- **What:** Optional per-criterion ratings (quality, delivery, value) configured per application.
- **Why:** Some domains rate several aspects.
- **Pros:** Richer summaries.
- **Cons:** Aggregates per criterion, config validation, SDK surface growth.
- **Context:** v1 keeps one overall 1..5 rating; criteria would be additive.
- **Effort:** human M / CC M. **Priority:** P3.
- **Trigger:** a product requirement names criteria.

### PRD-4: Weighted / Bayesian score — DEFERRED

- **What:** A `score` field that ranks entities fairly when review counts differ.
- **Why:** 5.0 from 1 review should not outrank 4.8 from 500.
- **Pros:** Sortable quality signal.
- **Cons:** Tunable prior; can be computed client-side from v1 summaries.
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** a listing page needs server-side ranking.

## Platform

### PLT-1: MCP server — DEFERRED

- **What:** An MCP server exposing review/rating reads and moderation actions to agents.
- **Why:** Agents could moderate and summarize reviews without custom glue.
- **Cons:** New auth surface; v1 agent-friendliness is covered by AGENTS.md + llms.txt.
- **Effort:** human L / CC M. **Priority:** P3.
- **Trigger:** an agent workflow needs live review data.

### PLT-2: Per-tenant storage backends — DEFERRED

- **What:** Let each tenant bring its own bucket/container.
- **Why:** Data-residency and cost isolation for large tenants.
- **Cons:** Credentials per tenant, rotation, key layout migration.
- **Context:** v1 stores `storage_backend` on every media row, so mixed backends stay readable.
- **Effort:** human L / CC M. **Priority:** P3.
- **Trigger:** a tenant requires its own storage account.

### PLT-3: Shared `octoverse-core` package — DEFERRED

- **What:** Extract the core, service_auth, audit and outbox code shared by octonomy and octoreview.
- **Why:** v1 copies that code; fixes must otherwise land twice.
- **Cons:** Touches a released service (octonomy) and couples release trains.
- **Effort:** human L / CC M. **Priority:** P3.
- **Trigger:** a third octoverse service, or the second security fix applied to both copies.

## Deployment

### DEP-1: systemd units — DEFERRED

- **What:** `deploy/systemd` units for web, outbox dispatcher and pending-media cleanup.
- **Why:** Bare-VM operators.
- **Cons:** Third deployment target to keep current.
- **Context:** octonomy ships `deploy/systemd`; copy and adapt when needed.
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** an operator deploys without containers.

### DEP-2: nginx `X-Accel-Redirect` for local-backend downloads — DEFERRED

- **What:** Let nginx serve local-backend media files after the server authorizes the signed
  token, via `OCTOREVIEW_LOCAL_ACCEL_REDIRECT_PREFIX` plus a shipped nginx config.
- **Why:** v1 streams local files through gunicorn (`FileResponse`), which ties up a worker thread
  per download.
- **Cons:** Needs an nginx deployment shape v1 does not ship; local backend is dev/single-node.
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** a single-node production deployment serves enough media to saturate workers.

## Added by the CEO dual-voice review (2026-11-18)

### PRD-5: Abuse reports on reviews — DEFERRED
- **What:** `POST /reviews/{id}/reports` (reason, reporter id) feeding the moderation queue.
- **Why:** Codex CEO voice: moderation needs an intake, not only status transitions.
- **Effort:** human M / CC S. **Priority:** P2. **Trigger:** first public-facing consumer.

### PRD-6: Entity merge and identifier migration — DEFERRED
- **What:** Merge two entities (aggregates, reviews, media keys) and rename `external_id`.
- **Why:** Catalog migrations change ids; reputation would otherwise split.
- **Effort:** human M / CC M. **Priority:** P3. **Trigger:** a consumer re-keys its catalog.

### PRD-7: `import_reviews` command — DEFERRED
- **What:** JSONL import keeping original timestamps, `--no-events`, dedupe on `source_ref`.
- **Why:** Switching cost is the main adoption barrier for review systems.
- **Effort:** human M / CC S. **Priority:** P2. **Trigger:** first adopter with existing reviews.

### PLT-4: Public read-only key + schema.org JSON-LD helper — DEFERRED
- **What:** A key type limited to published reads for storefront rendering, and an
  `AggregateRating`/`Review` JSON-LD helper in the JS SDK.
- **Why:** Storefront reads and SEO star snippets are the hot path.
- **Effort:** human M / CC S. **Priority:** P2. **Trigger:** first storefront integration.

### PLT-5: Resumable / multipart uploads — DEFERRED
- **What:** S3 multipart, Azure block blobs, GCS resumable sessions behind the same intent API.
- **Why:** v1 caps video at 500 MiB single PUT; large mobile uploads restart from zero.
- **Effort:** human L / CC M. **Priority:** P3. **Trigger:** a consumer needs videos above 500 MiB.

### PLT-6: Python SDK — DEFERRED
- **What:** `octoreview-python` mirroring the other SDKs.
- **Why:** A Python consumer (for example Octocart Core, Python/Django) would otherwise hand-roll
  HTTP calls.
- **Effort:** human M / CC S. **Priority:** P3. **Trigger:** a Python consumer commits to integrate.
- **Status (2026-11-18):** not triggered. Release line 1 ships the Go, PHP and JavaScript SDKs
  (owner correction), so the earlier "trigger fired" note and gate item q2 are withdrawn.

### PLT-7: PHP 7.4 compatibility line — CLOSED
- **What:** A rector-generated `support/php7.4` 1.x line, as octonomy-php built.
- **Why:** octonomy-php's one known prospect runs PHP 7.4.
- **Effort:** human M / CC S. **Priority:** P3. **Trigger:** a consumer on PHP below 8.2 commits
  to integrate.
- **Status (2026-11-19):** closed. The owner set the floor at PHP 8.2 (PHP 8.1 reached end of
  life on 2025-12-31), so octoreview-php ships one line requiring PHP 8.2 or later.

## Added by the Eng review (2026-11-18)

### DEP-3: Server-side rate limiting — DEFERRED
- **What:** Per-service-key DRF throttling with a shared cache backend, returning 429 + Retry-After.
- **Why:** One buggy key can flood intents or exhaust an application's quota.
- **Cons:** Needs a shared cache (Redis) in every deployment; v1 relies on a gateway.
- **Effort:** human S / CC S. **Priority:** P2. **Trigger:** first multi-team deployment.

## Added by the Eng rerun (2026-11-18)

### PLT-8: Storage migration command — DEFERRED
- **What:** Move media objects between storage locations and update `storage_location` ids.
- **Why:** One backend per deployment; changing provider later has no tool.
- **Effort:** human M / CC S. **Priority:** P3. **Trigger:** first provider change.

### PLT-9: Cursor pagination for review lists — DEFERRED
- **What:** Cursor (keyset) pagination; v1 caps offset at 10,000.
- **Why:** Deep offsets on popular entities are slow.
- **Effort:** human S / CC S. **Priority:** P3. **Trigger:** an entity with >10k reviews.

## Added by the Eng rerun, cycle 2 (2026-11-18)

### PRD-8: Video codec sniffing and playability warning — DEFERRED
- **What:** Read the MP4/MOV `stsd` box at `complete` and return `codec` plus a warning for HEVC
  (`hvc1`/`hev1`), which Chrome and Firefox often cannot play.
- **Why:** iPhones record HEVC by default; v1 accepts it (magic bytes pass) and only documents the
  playback risk (Eng cycle-2 N17).
- **Effort:** human S / CC S. **Priority:** P3. **Trigger:** an operator reports unplayable review
  videos, or asks for transcoding.

## Added by the Eng rerun, cycle 3 (2026-11-18)

### PLT-10: Write-once presigned uploads — DEFERRED
- **What:** Sign S3 `If-None-Match: *` and GCS `x-goog-if-generation-match: 0` into upload URLs so
  objects cannot change after the first PUT, and validate in place without the staging copy.
- **Why:** Removes the copy, lease and `upload_changed` path for providers that enforce it (Eng
  cycle-3 A2). Kept out of line 1 because Azure SAS cannot enforce it and one completion path for
  every backend is simpler to build and test.
- **Effort:** human M / CC S. **Priority:** P3. **Trigger:** copy cost or `complete` latency shows up
  in an operator's production metrics.

### PLT-11: Quota delta counter — DEFERRED
- **What:** An `ApplicationStorageUsage` row locked last and updated by deltas, plus a nightly
  `--check`, replacing the N2 `SUM` when a quota is set.
- **Why:** The SUM grows with an application's media rows (Eng cycle-3 E1); d19a was owner-confirmed.
- **Effort:** human S / CC S. **Priority:** P3. **Trigger:** the M2 measurement shows intent p95 over
  budget with a quota set.

### PLT-12: Audit log retention — DEFERRED
- **What:** `prune_audit_logs --older-than <days>` with a per-application default and an export hook.
- **Why:** `audit_logs` is append-only and grows without bound (Eng cycle-3 E7).
- **Effort:** human S / CC S. **Priority:** P3. **Trigger:** audit table above 10M rows or an
  operator's retention requirement.

### PLT-13: `reviews:read_unpublished` scope — DEFERRED
- **What:** A separate scope for reading unpublished review text (author path, detail of
  non-published reviews).
- **Why:** Today any `reviews:read` key can read pending or rejected text (Eng cycle-3 S5). All
  line-1 keys are server-side, so the risk is low.
- **Effort:** human S / CC S. **Priority:** P3. **Trigger:** a consumer issues read keys to a
  less-trusted surface.

## Added by the s3 backend (2026-11-19)

### PLT-14: Attempt-key fallback for stores without conditional copy — DEFERRED
- **What:** For a store that ignores `CopySourceIfMatch`, copy to a per-attempt final key
  (`{media_id}-{attempt_id}.{ext}`) persisted before the copy, and let `cleanup_media` delete the
  attempt keys no row committed (`docs/spec.md` 7.4, Eng N4).
- **Why:** Without it such a store would publish whatever the staging object holds at copy time.
- **Effort:** human M / CC S. **Priority:** P3. **Trigger:** a consumer's store fails
  `check_storage` at `conditional_copy`.
- **Status (2026-11-19):** not triggered. The week-1 spike found conditional copy on RustFS, MinIO
  and versitygw, and AWS S3 documents it (`docs/storage.md`).

## Added by the README review (2026-11-26)

### DOC-1: Run the README's commands in CI — DEFERRED
- **What:** Inside the existing `compose-quickstart` job (no new required check name), run the
  README's curl blocks twice in a row, the no-Docker path (`make run`, then `make quickstart`),
  the published-image fast path and the section 8 key run (create the README's four-scope key,
  run each API example with it), and print the quickstart wall time in the job summary.
- **Why:** The README promises that every command runs as written; today only `make up`,
  `make up-s3` and `make quickstart` run in CI.
- **Pros:** A README command that breaks fails a PR; the measured time stays honest.
- **Cons:** Longer CI; extracting blocks from Markdown is brittle unless the blocks are marked.
- **Context:** The README PR (#69) ran these by hand and recorded them in the PR.
- **Effort:** human M / CC S. **Priority:** P2.
- **Trigger:** a README command breaks, or the measured quickstart time drifts.

### REL-1: A GitHub Release per final tag — DEFERRED
- **What:** `publish-image.yml` creates a GitHub Release for each `vX.Y.Z` tag with its
  CHANGELOG section, as octonomy publishes them.
- **Why:** The README's release badge reads tags; operators also look for Releases.
- **Pros:** Release notes where GitHub users look; watchers get notified.
- **Cons:** Outward-facing automation in the publish workflow; a wrong run notifies everyone.
- **Context:** `v1.0.0` has no Release; the owner may create it by hand from the existing tag.
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** the next final release, or an operator asks for Releases.

### DOC-2: Publish the API reference to GitHub Pages — DEFERRED
- **What:** Redoc built from the tagged `docs/openapi.yaml` and published to GitHub Pages.
- **Why:** The server renders the reference at `/api/docs/` (#71), but an evaluator without a
  running server reads the contract as YAML.
- **Pros:** A browsable reference before installing anything, from the file CI already checks.
- **Cons:** A Pages deployment to own; a second place where the contract is shown, which must
  track the release tag.
- **Context:** The server's pages (spec section 5.4) cover anyone with `make up`, `make run` or a
  deployment. A hosted Redoc viewer pointed at the raw tagged file is a stopgap with no
  deployment.
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** an evaluator asks for the reference without running a server.

### DEP-4: Production compose project name and bind address — DEFERRED
- **What:** `name: octoreview-prod` in `deploy/docker/compose.yaml`, and the API port published
  through `${OCTOREVIEW_BIND:-127.0.0.1}` with the port in `OCTOREVIEW_PORT`, the same meanings
  as the development stack.
- **Why:** Unset, the project is named after its directory, `docker`, which collides with any
  other project deployed from a `docker` directory (octonomy's `deploy/docker/compose.yaml` uses
  `db`, `migrate`, `app` and `dispatcher` too). The README asks for `COMPOSE_PROJECT_NAME` today.
- **Pros:** No collision without a manual step; the port moves without editing the file.
- **Cons:** An existing install named `docker` must move its data: a release note covers
  `docker_pgdata` (keep `COMPOSE_PROJECT_NAME=docker`, or dump and restore into the new volume).
- **Context:** Tell octonomy about the same collision.
- **Effort:** human S / CC S. **Priority:** P2.
- **Trigger:** the next minor release.

### DOC-3: Spec 3.6 and readiness disagree — DEFERRED
- **What:** Reconcile spec 3.6 ("`manage.py check --deploy` and readiness refuse to run when a
  media row references an unconfigured location", `docs/spec.md` 3.6) with spec section 5 and
  `octoreview/api/health.py`, where readiness checks the database only.
- **Why:** The spec of record contradicts the code; an operator reading 3.6 expects readiness to
  catch a storage misconfiguration.
- **Pros:** One answer for operators.
- **Cons:** A spec owner decision: either drop the readiness claim, or add a check readiness was
  designed to skip (a storage blip must not take every pod out of rotation).
- **Context:** Found by the README review's Eng phase; pre-existing.
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** the next edit to spec section 3.6 or 5.

## Added by the API docs review (2026-11-27)

### PLT-15: HEAD on GET API operations — DEFERRED
- **What:** `/api/v1` GET operations answer HEAD with the GET status and headers and no body, for
  proxies and monitors that probe with HEAD.
- **Why:** DRF's `@api_view(["GET"])` lists only GET and OPTIONS, so HEAD answers 405 today
  (`docs/spec.md` section 5). `HeadBodyMiddleware` already drops HEAD bodies (#71).
- **Pros:** A HEAD probe against `/api/v1/health/live` works.
- **Cons:** `contract._view_methods` and each view's method list change. A mixed-method view such
  as `review_collection` takes its create branch for any method other than GET, so every view
  needs a read-only HEAD test that checks grants as GET does.
- **Effort:** human S / CC S. **Priority:** P3. **Trigger:** an operator asks for HEAD probes.

### DOC-4: Per-operation SDK code samples in the API docs — DEFERRED
- **What:** Go, PHP and JS calls per operation as `x-codeSamples`, built from
  `docs/sdk-surface.yaml`.
- **Why:** Integrators copy SDK calls, not raw HTTP.
- **Pros:** Redoc renders `x-codeSamples` natively.
- **Cons:** It either edits the contract the SDKs vendor or makes the served bytes differ from
  `docs/openapi.yaml`.
- **Context:** `/api/schema/` serves the authored file byte for byte (#71); start from
  `docs/sdk-surface.yaml`. Start with the media upload workflow (signed URL, bytes to another
  origin, completion call), which the SDKs wrap in `uploadFile` and the quickstarts already show.
- **Effort:** human M / CC S. **Priority:** P3.
- **Trigger:** an SDK user asks for per-operation examples.

### DOC-5: Pre-fill tenant and application in Swagger's Try it out (development) — DEFERRED
- **What:** A Swagger `requestInterceptor` on the development server fills `X-Tenant-ID` and
  `application_id` from the dev env, without touching `docs/openapi.yaml`.
- **Why:** Every call needs the key plus two hand-filled ids.
- **Pros:** A first call in one click.
- **Cons:** Development-only JavaScript in the template; it must never ship enabled in
  production.
- **Context:** Try it out is development-only by default (spec section 22).
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** an integrator reports the manual ids as friction.

### DOC-7: Explicit `POST /reviews` request example — DEFERRED
- **What:** One `application/json` example on `POST /reviews` in the quickstart's external-key
  form (`application_id: storefront`, `entity_type: product`, `external_id: sku-quickstart`, an
  `author_id`, a `rating`).
- **Why:** Swagger's generated sample sends `entity_id` with `external_id` and fails validation,
  so Try it out's first write fails.
- **Pros:** Try it out's default body succeeds, and Redoc shows a request that works.
- **Cons:** A contract byte change (an example only; no SDK job fails).
- **Context:** Kept apart from #71's opening edit, which changes description text and tag order
  only. Start from `scripts/quickstart.sh:58`.
- **Depends on:** nothing. **Effort:** human S / CC S. **Priority:** P2.
- **Trigger:** the next contract change, or a report of the failing sample.

### DOC-8: Headless browser smoke for the docs pages — DEFERRED
- **What:** A CI step that loads both pages from the built image in a headless browser and
  asserts the mount nodes fill, no same-origin request fails and the only console error is the
  CSP refusing `cdn.redoc.ly`.
- **Why:** The curl smoke never runs the JavaScript, and Dependabot auto-merges sidecar bumps
  after a 7-day cooldown, so a bundle that throws reaches `:edge` before the release check.
- **Pros:** Pre-merge evidence for bundle bumps without a human queue.
- **Cons:** A browser in CI (a download, flake handling); `make check` stays toolchain-only, so
  it belongs in the `docker` job or `make release-check`.
- **Context:** `tests/openapi/test_upstream_assets.py` catches renamed classes and mount nodes;
  this catches runtime errors. Start from the smoke's `docs` step.
- **Depends on:** nothing. **Effort:** human M / CC S. **Priority:** P3.
- **Trigger:** a sidecar bump breaks a page on `:edge`.

### DEP-5: Strict boolean environment variables — DEFERRED
- **What:** `env_bool` raises `ImproperlyConfigured` naming the variable and the accepted values
  for anything other than true/false/1/0/yes/no/on/off.
- **Why:** `OCTOREVIEW_API_DOCS_ENABLED=ture` (or the same typo in any flag) silently reads as
  false, against "every boot error names the variable and the fix" (`docs/deployment.md`).
- **Pros:** A typo fails the boot with the fix.
- **Cons:** A value that boots today may stop booting; a CHANGELOG upgrade line.
- **Context:** One function in `config/settings.py`; every flag shares it, so #71 kept it.
  `make run`'s banner restates its true values until then.
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** a misconfigured flag reported in an issue.

## Added by the admin navigation review (2026-11-30)

### ADM-1: Pending-count badges and queue indexes — DEFERRED
- **What:** Counts on Reviews and Review media, or on their "Awaiting moderation" tabs, plus
  partial indexes for the queues: `Index(fields=["created_at", "id"],
  condition=Q(status="pending"))` on reviews and `condition=Q(status="ready",
  moderation_status="pending")` on media, built concurrently on PostgreSQL.
- **Why:** Operators see a queue's size only by opening it. Every review index leads with
  `tenant_id`/`application_id` or `entity` (`octoreview/reviews/models.py`), so a cross-tenant
  `status` count is a full scan on every console page render.
- **Pros:** The queue's size on every page; the same indexes serve the queue views' count and
  oldest-first sort.
- **Cons:** A cached counter or new indexes to own; a concurrent index build in a migration.
- **Context:** Today a queue view runs one filtered count and an unindexed oldest-first sort, like
  the plain list's newest-first one. The admin navigation plan set a 200 ms budget per queue
  query.
- **Effort:** human M / CC S. **Priority:** P2 (P1 if a queue query exceeds 200 ms).
- **Trigger:** an application in production with pre-publication moderation, where operators need
  the queue's size, or a queue view slower than that budget.

### ADM-2: Environment label in the console header — DEFERRED
- **What:** Unfold's `ENVIRONMENT` callback shows which deployment the console belongs to.
- **Why:** An operator should tell production from staging before moderating.
- **Pros:** One glance prevents a moderation decision on the wrong deployment.
- **Cons:** A new setting to document and set per deployment.
- **Context:** Compose already turns the console on for local runs; production turns it off by
  default.
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** the first production deployment with the console on.

### ADM-3: Exact-id search — DEFERRED
- **What:** `get_search_results` turns a UUID search term into a `pk` filter on Reviews and
  Review media, and the command palette searches models through it (`COMMAND["search_models"]`).
- **Why:** Changelist search runs `icontains` on `id` (Reviews `id` and `author_id`, Review media
  `id`, `octoreview/console/admin.py`), which PostgreSQL cannot serve from an index, and
  `search_models` would add the same scan to the palette.
- **Pros:** Finding a review or entity by id from any page, with a bounded query.
- **Cons:** Two search paths per list, each with its own tests.
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** operators asking to find an entity or review by id from any page, or a slow
  changelist search.

### ADM-4: Widen the Unfold range — DEFERRED
- **What:** Move `django-unfold` past `<0.103` (0.111 is the documented version, with `rail`).
- **Why:** `pyproject.toml` pins `>=0.101,<0.103` and Dependabot is lockfile-only, so newer
  releases need a manual PR.
- **Pros:** Upstream fixes, including security fixes, and the newer sidebar options.
- **Cons:** The console's vendor-coupled templates (`console/queue_change_list.html`,
  `console/index.html`) and the constants block in `tests/console/test_navigation.py` must be
  rechecked against the new markup.
- **Effort:** human M / CC M. **Priority:** P2.
- **Trigger:** an Unfold security advisory above 0.102, or the next console change after #76.

### ADM-5: Keyboard and screen-reader fixes in Unfold's chrome — DEFERRED
- **What:** Fix, upstream or through template overrides from a project `TEMPLATES["DIRS"]` entry:
  the header's sidebar toggle is a `<span x-on:click>` (`welcomemsg.html`); below 1280px the
  sidebar overlay neither takes focus when `[` opens it nor closes on Escape; the active tab and
  sidebar link carry no `aria-current`; the brand symbol link's accessible name is the symbol's
  name ("reviews"), not "Home"; the empty changelist block suggests creating an item on read-only
  lists; History pages name the app by its raw label.
- **Why:** Operators who rely on the keyboard or a screen reader hit each of these.
- **Pros:** The console works from the keyboard on narrow screens; assistive tech announces the
  current page.
- **Cons:** Template overrides of vendor markup break on upgrades; a copy inside the console app
  loses to Unfold's own templates, so it needs a `TEMPLATES["DIRS"]` entry.
- **Context:** The queues already have their own empty state (#76).
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** an operator who relies on the keyboard or a screen reader reports it, or ADM-4
  lands without an upstream fix.

### ADM-6: Revision decisions in the console — DEFERRED
- **What:** Approve and reject actions on Review revisions, with the same version-guarded
  confirmation page review publishing uses.
- **Why:** Pre-moderation edits are decided through the API today; the Review revisions page says
  how (`docs/operations.md`, "Deciding a review revision").
- **Pros:** One place for every moderation decision.
- **Cons:** Another confirmation flow and its tests.
- **Effort:** human M / CC S. **Priority:** P3.
- **Trigger:** operators handling pre-moderation edits in the console instead of the API.

### ADM-7: No approval of an unseen file — DEFERRED
- **What:** The media approve and review publish confirmations leave out items whose file link
  could not be signed, and show the count that will be approved.
- **Why:** #76 only says so on the row ("Preview unavailable"); approving still publishes a file
  the moderator could not open.
- **Pros:** Nothing goes public unseen.
- **Cons:** A moderation rule change, so `docs/spec.md` changes first; a storage outage blocks
  approvals of media until it ends.
- **Context:** Each such page logs `console_preview_unsigned` (`docs/operations.md`, "Preview
  unavailable"). The DX and eng outside voices of the admin navigation review would have brought
  it into #76.
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** a moderator approves a file they could not open, or signing failures show in
  production logs.

### ADM-8: A moderation action checks the state the operator saw — DEFERRED
- **What:** Pass the expected moderation status or review status into the write and refuse a
  mismatch under the row's lock.
- **Why:** `moderate_media` re-checks only `status == ready` under its lock, and review
  transitions check only the transition table, so a queue reject that reaches the lock after
  another moderator's approve overwrites it, and remove is still valid after a pending review was
  published. The queue filter on the action POST (#76) leaves only the time between that query
  and each row's lock.
- **Pros:** Two moderators on one queue cannot overwrite each other's decisions.
- **Cons:** A lifecycle rule change, so `docs/spec.md` changes first, and the API's reject has the
  same semantics.
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** two moderators working one queue, or an audit log showing an approve overwritten
  within seconds.

## Added by the admin development controls (2026-12-03, #83)

### ADM-9: Uploading media from the console — DEFERRED
- **What:** An upload control on a review's change page (development controls only) that runs
  the upload protocol server-side: intent, the PUT to storage, complete.
- **Why:** The Review media queue fills only through an API upload, so trying media moderation
  by hand still needs a key and a curl block.
- **Pros:** The whole local loop (add, upload, moderate) stays in the browser.
- **Cons:** A server-side path through a protocol built for clients holding a signed URL; the
  `s3` backend needs the bytes to pass through the server.
- **Context:** `docs/operations.md` "Filling a local moderation queue" fills the media queue
  through the API.
- **Effort:** human M / CC M. **Priority:** P3.
- **Trigger:** developers ask for media in the console, or the queue blocks keep breaking.

### ADM-10: The API call behind a console change — DEFERRED
- **What:** On an add or change page with the controls on, a collapsed `curl` that makes the
  same change through `/api/v1`.
- **Why:** The controls are a stepping stone; the application must still make the call.
- **Pros:** Shows the request an application sends, with the scope it needs.
- **Cons:** One snippet per form to keep in step with the API; a key never belongs in it.
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** developers copy console changes into their application by hand.

### ADM-11: `make queue` fills both moderation queues — DEFERRED
- **What:** One target that runs the API blocks of "Filling a local moderation queue" against
  `make run` or `make up`.
- **Why:** The blocks are long, and their two halves must run in order around a console step.
- **Pros:** One command to a full queue.
- **Cons:** A second copy of the blocks' logic, unless the docs call the target.
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** the queue blocks are pasted often, or go stale.

### ADM-12: Links from a development write to its audit and outbox rows — DEFERRED
- **What:** The success message of a console write links to the Audit logs and Outbox events it
  produced, filtered by its operation id.
- **Why:** Seeing the events a write emits is half of what a developer tries on a local stack.
- **Pros:** The ids exist: `request.console_operation_id` and `run_each`'s returned id.
- **Cons:** Both lists need an operation-id filter.
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** developers search Audit logs by time after a console write.

### ADM-13: `create_service_token` refuses what the auth layer never accepts — DEFERRED
- **What:** The command refuses tenant and application ids outside `SCOPE_ID_PATTERN` and an
  expiry in the past, as the console's key form will.
- **Why:** It mints keys that can never authenticate, without saying so.
- **Pros:** One rule for every way to mint a key.
- **Cons:** A behaviour change of a management command, so `docs/spec.md` changes first.
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** a minted key answers 401 for its own tenant.

### PLT-16: `delete_media` and `cleanup_media` check the storage location — DEFERRED
- **What:** Both refuse, or skip, a row stored under another storage location than this
  server's.
- **Why:** The delete would hit this server's store, report success and leave the file. The
  console's "Delete selected media" checks the location before it calls `delete_media`; the API
  and the cleanup job do not.
- **Pros:** One place guards every path.
- **Cons:** A lifecycle rule change (spec section 7), and a migrated location needs a way out.
- **Effort:** human S / CC S. **Priority:** P3.
- **Trigger:** a second storage location in one database (a backend migration).
