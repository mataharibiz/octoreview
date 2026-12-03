"""Admin registrations for the operator console (docs/spec.md section 13).

Every model is read-only here unless the development controls are on
(`console.base.dev_crud_enabled`): then application settings, entities and reviews can be added
and changed, entities deactivated, media deleted, and service keys added and revoked, all through
the domain services. Status,
rating, counter and version fields change only through the lifecycle services. The moderation
actions on reviews and media call those services with an `admin:<username>` actor. Publishing a
review or approving a media item goes through a confirmation page that shows the content and
carries the review's `version` and `media_version`, so the version guard holds: nothing the
moderator has not seen goes public (spec section 4.4).
"""

from __future__ import annotations

import json
import logging

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.options import IS_POPUP_VAR, TO_FIELD_VAR
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, SuspiciousOperation
from django.db.models import Prefetch, Value, prefetch_related_objects
from django.db.models.functions import Coalesce, NullIf
from django.http import Http404, HttpResponse, HttpResponseServerError
from django.shortcuts import render
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html

from octoreview.audit.models import AuditLog
from octoreview.console.base import (
    ConsoleRefusal,
    DevCrudMixin,
    QueueModelAdmin,
    ReadOnlyModelAdmin,
    bounded_selection,
    dev_crud_enabled,
    entity_label,
    pretty_json,
    run_each,
    warn_left_the_list,
)
from octoreview.console.forms import (
    EDITABLE_REVIEW_FIELDS,
    FORM_TOKEN_KEY,
    ApplicationSettingsForm,
    EntityChoiceField,
    EntityForm,
    ReviewForm,
    ServiceClientForm,
    already_submitted,
    client_minted_by,
)
from octoreview.console.navigation import MEDIA_QUEUE, REVIEW_QUEUE
from octoreview.core.namespaces import scope_from_values
from octoreview.entities.models import POLICY_FIELDS, ApplicationSettings, Entity, ModerationMode
from octoreview.entities.services import (
    SETTINGS_FIELDS,
    deactivate_entity,
    get_or_create_entity,
    put_settings,
    update_entity,
)
from octoreview.events.models import OutboxEvent
from octoreview.lifecycle import transitions
from octoreview.lifecycle.media import delete_media, moderate_media
from octoreview.lifecycle.services import NewReview, create_review, transition_review, update_review
from octoreview.media import files
from octoreview.media import selectors as media_selectors
from octoreview.media.models import VISIBLE_MODERATION, MediaStatus, ReviewMedia
from octoreview.reviews.models import Review, ReviewRevision, ReviewStatus
from octoreview.service_auth.models import ServiceClient, ServiceClientGrant
from octoreview.service_auth.services import create_service_client_token, revoke_service_client

# The note above an add form or an editable change form while the development controls are on.
API_NOTE = "Development only. Applications create and change this through the REST API."
REVIEW_NOTE = f"{API_NOTE} There, source_ref and a verified purchase need the reviews:attest scope."


# --- service keys: an allowlist, so `hashed_key` (or any later secret column) never renders ---

KEY_NOTE = "Development only. Outside development, keys come from manage.py create_service_token."
SERVICE_CLIENT_FIELDS = (
    "name",
    "key_prefix",
    "is_active",
    "expires_at",
    "last_used_at",
    "created_at",
    "updated_at",
    "metadata_pretty",
)
DEMO_KEY_MARK = (
    "demo key in .octoreview-dev.env: restart make run, or run docker compose restart "
    "octoreview then make dev-env, for a new one"
)


def grant_text(grant) -> str:
    """One grant as the key page and the revoke confirmation list it."""

    if grant.namespace_wildcard:
        scope = "every namespace"
    elif grant.namespace_type is None:
        scope = "global rows only"
    else:
        scope = (
            f"namespace type={json.dumps(grant.namespace_type, ensure_ascii=False)} "
            f"id={json.dumps(grant.namespace_id, ensure_ascii=False)}"
        )
    application = grant.application_id or "every application"
    return (
        f"tenant {grant.tenant_id}, application {application}, {scope}; "
        f"scopes {', '.join(grant.scopes)}"
    )


def key_page_failed(request) -> HttpResponse:
    """The add view's answer to any failure: a fixed page, never Django's technical 500 page."""

    # "This request": after a double-click on SQLite, the other send may have minted the key
    # while this one lost the single writer (ServiceClientAdmin.service_create).
    response = HttpResponseServerError(
        format_html(
            "<!DOCTYPE html><html><head><title>The key page failed</title></head><body><p>The "
            "key page failed; this request created no key (request {}). If the form was sent "
            'twice, the other send may have created one: check <a href="{}">Service clients</a> '
            'before you <a href="{}">add a key again</a>.</p></body></html>',
            getattr(request, "request_id", None) or "unknown",
            reverse("admin:service_auth_serviceclient_changelist"),
            reverse("admin:service_auth_serviceclient_add"),
        )
    )
    response["Cache-Control"] = "no-store"
    return response


@admin.register(ServiceClient)
class ServiceClientAdmin(DevCrudMixin, ReadOnlyModelAdmin):
    list_display = ("name", "key_prefix", "is_active", "expires_at", "last_used_at", "created_at")
    list_filter = ("is_active",)
    search_fields = ("name", "key_prefix")
    ordering = ("name", "id")
    fields = SERVICE_CLIENT_FIELDS
    readonly_fields = fields
    actions = ("revoke_selected",)

    # Development controls: add a key with one grant; a key's own page stays read-only (a name or
    # expiry edit would need an audited service in the octonomy-copied service_auth).
    form = ServiceClientForm
    dev_crud_note = KEY_NOTE
    add_fields = (
        "name",
        "expires_at",
        "tenant_id",
        "application_id",
        "namespace_type",
        "namespace_id",
        "namespace_wildcard",
        "scopes",
    )
    change_readonly_fields = SERVICE_CLIENT_FIELDS

    @admin.display(description="Metadata")
    def metadata_pretty(self, obj) -> str:
        return pretty_json(obj.metadata)

    def get_form(self, request, obj=None, change=False, **kwargs):
        if obj is not None:
            # A key's page is read-only, field for field the allowlist above.
            kwargs["form"] = forms.ModelForm
        return super().get_form(request, obj, change, **kwargs)

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        if add:
            # Every save answers with the key page (response_add), so only Save is offered.
            context.update(show_save_and_add_another=False, show_save_and_continue=False)
        return super().render_change_form(request, context, add, change, form_url, obj)

    def service_create(self, request, form, ctx):
        # Like the commands, a key add writes no octoreview audit row; History records it.
        data = form.cleaned_data
        # Two sends of one form at the same moment (a double-click) both pass the form's token
        # check before either commits. Both come from this user, so this user's row serializes
        # them: on PostgreSQL the second waits here until the first commits, then finds its
        # token used and is refused by name. SQLite ignores the lock; its single writer fails
        # the second send instead ("database is locked"), which answers key_page_failed while
        # the first mints the one key.
        get_user_model().objects.select_for_update().filter(pk=request.user.pk).first()
        used = client_minted_by(data["form_token"])
        if used is not None:
            raise ConsoleRefusal(already_submitted(used), "form_already_submitted")
        token, client = create_service_client_token(
            name=data["name"],
            grants=[form.grant()],
            expires_at=data["expires_at"],
            metadata={FORM_TOKEN_KEY: data["form_token"]},
        )
        # The raw key lives on this request only, never in the session or a message:
        # response_add shows it once.
        request.console_new_key = token
        return client

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        if object_id is not None:
            return super().changeform_view(request, object_id, form_url, extra_context)
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except (PermissionDenied, Http404, SuspiciousOperation):
            raise
        except Exception:
            # The gate needs DEBUG, and DEBUG's technical 500 page lists frame locals, the raw
            # key among them once the mint ran. Django's atomic block has rolled the mint back
            # by now. The JSON log formatter redacts an ocr_ key.
            logger.exception(
                "console.service_key_page_failed",
                extra={"request_id": getattr(request, "request_id", None)},
            )
            return key_page_failed(request)

    def response_add(self, request, obj, post_url_continue=None):
        token = getattr(request, "console_new_key", None)
        if token is None:
            return super().response_add(request, obj, post_url_continue)
        grants = list(obj.grants.all())
        base_url = settings.PUBLIC_BASE_URL or request.build_absolute_uri("/").rstrip("/")
        # The lines seed writes to .octoreview-dev.env.
        env_lines = [
            f"OCTOREVIEW_BASE_URL={base_url}",
            f"OCTOREVIEW_API_KEY={token}",
            f"OCTOREVIEW_TENANT_ID={grants[0].tenant_id}",
        ]
        if grants[0].application_id:
            env_lines.append(f"OCTOREVIEW_APPLICATION_ID={grants[0].application_id}")
        # Rendered now, not as a lazy TemplateResponse: this runs inside the add view's atomic
        # block, so a page that fails to render rolls the mint back (changeform_view above).
        response = render(
            request,
            "console/service_key_created.html",
            {
                **self.admin_site.each_context(request),
                "title": "Key created",
                "opts": self.model._meta,
                "client": obj,
                "key": token,
                "grants": [grant_text(grant) for grant in grants],
                "env_lines": "\n".join(env_lines),
            },
        )
        response["Cache-Control"] = "no-store"
        return response

    @admin.action(
        description="Revoke selected keys (development; after confirming)",
        permissions=["dev_crud"],
    )
    def revoke_selected(self, request, queryset):
        clients = bounded_selection(request, queryset.prefetch_related("grants"), "revoke")
        if clients is None:
            return None
        if request.POST.get("confirm") != "yes":
            warn_left_the_list(request, clients)
            if not clients:
                return None
            rows = []
            for client in clients:
                # Revoking disables the client for every grant it holds, so each is listed.
                details = [grant_text(grant) for grant in client.grants.all()]
                if not client.is_active:
                    details.append("already revoked")
                if client.metadata.get("demo_seed"):
                    details.append(DEMO_KEY_MARK)
                rows.append(
                    {
                        "id": client.id,
                        "label": f"{client.name} ({client.key_prefix})",
                        "details": details,
                    }
                )
            return confirm_page(
                self,
                request,
                queryset,
                action="revoke_selected",
                title="Revoke",
                rows=rows,
                heading="Revoke these keys",
                consequence="These keys stop working at once (401). This cannot be undone.",
                button="Revoke keys",
            )

        def revoke(client, ctx):
            # Like the command, no octoreview audit row; each key revoked now gets a History
            # entry.
            if not client.is_active:
                return False
            revoke_service_client(client.key_prefix)
            self.log_change(request, client, "Revoked from the development console")
            return True

        def report(results):
            revoked = results.count(True)
            already = results.count(False)
            if revoked:
                messages.success(request, f"Revoked {revoked} key(s).")
            if already:
                messages.info(request, f"{already} key(s) were already revoked.")

        run_each(request, clients, revoke, "Revoked", report=report)
        return None


@admin.register(ServiceClientGrant)
class ServiceClientGrantAdmin(ReadOnlyModelAdmin):
    list_display = (
        "service_client",
        "tenant_id",
        "application_id",
        "namespace_type",
        "namespace_id",
        "namespace_wildcard",
    )
    list_filter = ("namespace_wildcard",)
    search_fields = ("tenant_id", "application_id")
    ordering = ("tenant_id", "application_id", "id")
    fields = (
        "service_client",
        "tenant_id",
        "application_id",
        "namespace_type",
        "namespace_id",
        "namespace_wildcard",
        "scopes",
    )
    readonly_fields = fields


# --- diagnostics ---------------------------------------------------------------------------


@admin.register(AuditLog)
class AuditLogAdmin(ReadOnlyModelAdmin):
    list_display = ("created_at", "action", "aggregate_type", "aggregate_id", "actor_id")
    list_filter = ("action", "aggregate_type")
    search_fields = ("aggregate_id", "request_id")
    ordering = ("-created_at", "-id")
    exclude = ("changes", "metadata")
    readonly_fields = ("changes_pretty", "metadata_pretty")

    @admin.display(description="Changes")
    def changes_pretty(self, obj) -> str:
        return pretty_json(obj.changes)

    @admin.display(description="Metadata")
    def metadata_pretty(self, obj) -> str:
        return pretty_json(obj.metadata)


@admin.register(OutboxEvent)
class OutboxEventAdmin(ReadOnlyModelAdmin):
    list_display = ("created_at", "event_type", "resource_type", "resource_id", "status")
    list_filter = ("status", "event_type")
    search_fields = ("resource_id",)
    ordering = ("-created_at", "-id")
    exclude = ("payload", "metadata")
    readonly_fields = ("payload_pretty",)

    @admin.display(description="Payload")
    def payload_pretty(self, obj) -> str:
        return pretty_json(obj.payload)


@admin.register(ApplicationSettings)
class ApplicationSettingsAdmin(DevCrudMixin, ReadOnlyModelAdmin):
    # The third column stays at index 2, so a sorted 1.0.0 bookmark (`?o=2`) keeps working.
    list_display = ("tenant_id", "application_id", "moderation_mode_in_effect", "max_storage_bytes")
    search_fields = ("tenant_id", "application_id")
    ordering = ("tenant_id", "application_id")

    # Development controls: put_settings replaces every field, blank stored as null ("inherit");
    # blanking every field is the reset, so there is no delete.
    form = ApplicationSettingsForm
    dev_crud_note = API_NOTE
    add_fields = ("tenant_id", "application_id", *SETTINGS_FIELDS)
    change_fields = SETTINGS_FIELDS
    change_readonly_fields = ("tenant_id", "application_id")

    def _put(self, form, tenant_id, application_id, ctx):
        return put_settings(
            tenant_id=tenant_id,
            application_id=application_id,
            values={field: form.cleaned_data[field] for field in SETTINGS_FIELDS},
            audit_context=ctx,
        )

    def service_create(self, request, form, ctx):
        data = form.cleaned_data
        return self._put(form, data["tenant_id"], data["application_id"], ctx)

    def service_update(self, request, obj, form, ctx):
        return self._put(form, obj.tenant_id, obj.application_id, ctx)

    # Sorts by the mode that applies, the value shown: a null or empty mode sorts with an
    # explicit auto_publish (ApplicationSettings.effective_moderation_mode).
    @admin.display(
        description="Moderation mode",
        ordering=Coalesce(NullIf("moderation_mode", Value("")), Value(ModerationMode.AUTO_PUBLISH)),
    )
    def moderation_mode_in_effect(self, obj) -> str:
        # Null inherits the server default, so it reads as the mode that applies, not "-".
        return obj.effective_moderation_mode


@admin.register(Entity)
class EntityAdmin(DevCrudMixin, ReadOnlyModelAdmin):
    list_display = (
        "entity_type",
        "external_id",
        "tenant_id",
        "application_id",
        "is_active",
        "rating_count",
        "created_at",
    )
    list_filter = ("is_active",)
    search_fields = ("external_id",)
    ordering = ("tenant_id", "application_id", "entity_type", "external_id")
    actions = ("deactivate_selected",)

    # Development controls: the key fields are fixed once the entity exists.
    form = EntityForm
    dev_crud_note = API_NOTE
    add_fields = (
        "tenant_id",
        "application_id",
        "namespace_type",
        "namespace_id",
        "entity_type",
        "external_id",
        "metadata",
        *POLICY_FIELDS,
    )
    change_fields = ("metadata", *POLICY_FIELDS, "is_active")
    change_readonly_fields = (
        "tenant_id",
        "application_id",
        "namespace_type",
        "namespace_id",
        "entity_type",
        "external_id",
        "rating_count",
        "created_at",
    )

    def service_create(self, request, form, ctx):
        data = form.cleaned_data
        entity, created = get_or_create_entity(
            tenant_id=data["tenant_id"],
            application_id=data["application_id"],
            scope_context=scope_from_values(data["namespace_type"], data["namespace_id"]),
            entity_type=data["entity_type"],
            external_id=data["external_id"],
            audit_context=ctx,
            defaults={field: data[field] for field in ("metadata", *POLICY_FIELDS)},
        )
        if not created:
            # The form found no such entity; another request created it since.
            raise ConsoleRefusal(
                "Someone else created this entity a moment ago; find it in the Entities list.",
                "entity_created_concurrently",
            )
        return entity

    def service_update(self, request, obj, form, ctx):
        values = {field: form.cleaned_data[field] for field in ("metadata", *POLICY_FIELDS)}
        values["is_active"] = form.cleaned_data["is_active"]
        return update_entity(Entity.objects.get(pk=obj.pk, tenant_id=obj.tenant_id), values, ctx)

    def response_add(self, request, obj, post_url_continue=None):
        # The review form's "+" popup: Django would send str(entity) (type/external_id only) to
        # the picker; it gets the same scoped label as the search results.
        if IS_POPUP_VAR in request.POST and dev_crud_enabled():
            opts = obj._meta
            to_field = request.POST.get(TO_FIELD_VAR)
            value = obj.serializable_value(str(to_field) if to_field else opts.pk.attname)
            return TemplateResponse(
                request,
                self.popup_response_template
                or [
                    f"admin/{opts.app_label}/{opts.model_name}/popup_response.html",
                    f"admin/{opts.app_label}/popup_response.html",
                    "admin/popup_response.html",
                ],
                {
                    "popup_response_data": json.dumps(
                        {"value": str(value), "obj": entity_label(obj)}
                    )
                },
            )
        return super().response_add(request, obj, post_url_continue)

    @admin.action(description="Deactivate selected entities", permissions=["dev_crud"])
    def deactivate_selected(self, request, queryset):
        # Acts at once, like reject, hide and remove: reactivating on the change page undoes it.
        entities = bounded_selection(request, queryset, "deactivate")
        if entities is None:
            return None
        run_each(
            request, entities, lambda entity, ctx: deactivate_entity(entity, ctx), "Deactivated"
        )
        return None


# --- moderation ------------------------------------------------------------------------------


def confirm_page(
    modeladmin,
    request,
    queryset,
    *,
    action: str,
    title: str,
    rows: list[dict],
    heading: str | None = None,
    consequence: str | None = None,
    button: str | None = None,
):
    """The confirmation step: shows what the action acts on and carries the versions it showed.

    Publish and approve keep the default heading, sentence and button; an action that cannot be
    undone says so in its own words.
    """

    return TemplateResponse(
        request,
        "console/confirm.html",
        {
            **modeladmin.admin_site.each_context(request),
            "title": title,
            "action": action,
            "rows": rows,
            "opts": modeladmin.model._meta,
            "queryset": queryset,
            "heading": heading or f"{title}: check the content below",
            "consequence": consequence
            or (
                "Only what is listed here is published. If a review changes before you confirm, "
                "it is refused and you reload it."
            ),
            "button": button or title,
        },
    )


logger = logging.getLogger("octoreview.console")


class Previews:
    """The moderator's file links for one confirmation page, and the line shown instead of a
    link that could not be signed."""

    def __init__(self, request):
        self.request = request
        self.now = timezone.now()
        self.failed: list[tuple[str, str]] = []

    def link(self, media: ReviewMedia) -> dict:
        """`{"url": <link>}`, or `{"url": None, "unavailable": <the line shown instead>}`."""

        result = media_selectors.media_url(
            media, media_selectors.MODERATOR, now=self.now, cause=True
        )
        if result.get("url"):
            return {"url": result["url"]}
        if result.get("url_unavailable") != "signing":
            return {"url": None, "unavailable": "No stored file for this item."}
        cause = result.get("cause", "unknown")
        self.failed.append((str(media.id), cause))
        # The class name only, never the exception's message, which can name a bucket or key.
        return {
            "url": None,
            "unavailable": (
                f"Preview unavailable: the {files.backend_name()} storage backend could not "
                f"sign a link to this file ({cause}; request {self.request_id}). Cancel and try "
                "once more; if it fails again, the storage backend needs attention "
                "(docs/operations.md, “Preview unavailable”). Approving now approves this file "
                "unseen."
            ),
        }

    @property
    def request_id(self) -> str | None:
        return getattr(self.request, "request_id", None)

    def log(self) -> None:
        """One warning per page render with any signing failure (read-path signing is not
        otherwise logged); ids, backend and causes only, no URL, storage key or credential."""

        if not self.failed:
            return
        logger.warning(
            "console_preview_unsigned",
            extra={
                "request_id": self.request_id,
                "event": {
                    "failed": len(self.failed),
                    "backend": files.backend_name(),
                    "causes": sorted({cause for _, cause in self.failed}),
                    "media_ids": [media_id for media_id, _ in self.failed[:5]],
                },
            },
        )


def verbatim(value: str) -> str:
    """A value shown with every space kept (HTML collapses runs of spaces), escaped."""

    return format_html('<span style="white-space: pre-wrap">{}</span>', value)


def versions_from(request, review_id) -> tuple[int | None, int | None]:
    """The review versions the confirmation page showed; None (refused) when absent."""

    def number(name):
        value = request.POST.get(f"{name}_{review_id}")
        return int(value) if value and value.isdigit() else None

    return number("version"), number("media_version")


PENDING_ADDED = (
    "Added as pending: the application is in pre-moderation, so the review waits under Reviews, "
    "'Awaiting moderation', and the rating summary changes only once it is published."
)


@admin.register(Review)
class ReviewAdmin(DevCrudMixin, QueueModelAdmin):
    queue = REVIEW_QUEUE
    list_display = (
        "title",
        "rating",
        "status",
        "is_verified_purchase",
        "ready_media_count",
        "tenant_id",
        "application_id",
        "created_at",
    )
    list_filter = ("status", "rating", "is_verified_purchase")
    search_fields = ("id", "author_id")
    ordering = ("-created_at", "-id")
    actions = ("publish_selected", "reject_selected", "hide_selected", "remove_selected")

    # Development controls: add through create_review (its status follows the application's
    # moderation mode), change through update_review while pending or published.
    form = ReviewForm
    dev_crud_note = REVIEW_NOTE
    add_fields = (
        "entity",
        "author_id",
        "rating",
        "title",
        "body",
        "metadata",
        "author_metadata",
        "source_ref",
        "is_verified_purchase",
    )
    change_fields = EDITABLE_REVIEW_FIELDS
    change_readonly_fields = (
        "entity",
        "author_id",
        "source_ref",
        "status",
        "revision_waiting",
        "created_at",
    )

    def editable(self, request, obj) -> bool:
        # A POST is checked against the gate only: a review rejected, hidden or removed after
        # its page opened gets ReviewForm's `review_not_editable` error, never a 403.
        if obj is None or request.method == "POST":
            return True
        return obj.status in transitions.EDITABLE_STATUSES

    def get_autocomplete_fields(self, request):
        return ("entity",) if dev_crud_enabled() else ()

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "entity" and dev_crud_enabled():
            kwargs["form_class"] = EntityChoiceField
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    # Not `pending_revision`: that is ReviewRevision's reverse accessor on Review, which Django
    # would display instead of this method.
    @admin.display(description="Pending revision")
    def revision_waiting(self, obj):
        revision = ReviewRevision.objects.filter(review_id=obj.pk).first()
        if revision is None:
            return "None"
        return format_html(
            "Rating {}; title: {}; body: {}; submitted {}. Decided through the API "
            "(docs/operations.md, 'Deciding a review revision').",
            revision.rating,
            revision.title or "(no title)",
            revision.body or "(no body)",
            revision.created_at,
        )

    def service_create(self, request, form, ctx):
        data = form.cleaned_data
        review = create_review(
            data["entity"],
            NewReview(
                author_id=data["author_id"],
                rating=data["rating"],
                title=data["title"],
                body=data["body"],
                metadata=data["metadata"],
                author_metadata=data["author_metadata"],
                source_ref=data["source_ref"],
                is_verified_purchase=data["is_verified_purchase"],
            ),
            ctx,
        )
        if review.status == ReviewStatus.PENDING:
            request.console_message = (PENDING_ADDED, messages.INFO)
        return review

    def service_update(self, request, obj, form, ctx):
        # Only what the operator changed: an untouched field (a browser's CRLF included, see
        # forms.PlainTextField) never reaches update_review, so an untouched save writes nothing.
        values = {
            name: form.cleaned_data[name]
            for name in form.changed_data
            if name in EDITABLE_REVIEW_FIELDS
        }
        if not values:
            return Review.objects.get(pk=obj.pk, tenant_id=obj.tenant_id)
        replaced = ReviewRevision.objects.filter(review_id=obj.pk).exists()
        review = update_review(obj.pk, values, ctx, tenant_id=obj.tenant_id)
        submitted = (
            AuditLog.objects.filter(
                tenant_id=review.tenant_id,
                aggregate_type="review",
                aggregate_id=str(review.id),
                action="review.revision_submitted",
                operation_id=request.console_operation_id,
            )
            .values_list("changes", flat=True)
            .first()
        )
        if submitted is not None:
            waiting = list(submitted.get("fields", []))
            applied = sorted(set(values) - set(waiting))
            text = "Saved. "
            if applied:
                text += f"Applied now: {', '.join(applied)}. "
            text += (
                "Waiting as a pending revision (the application is in pre-moderation): "
                f"{', '.join(waiting)}. The published text stays until the revision is approved "
                "through the API (docs/operations.md, 'Deciding a review revision')."
            )
            if replaced:
                text += " It replaced the earlier pending revision."
            request.console_message = (text, messages.INFO)
        return review

    # History names a review by id, never its title: erase_author redacts audit rows, and
    # Django's django_admin_log would otherwise keep the title.
    def log_addition(self, request, obj, message):
        return self._history_by_id(super().log_addition(request, obj, message), obj)

    def log_change(self, request, obj, message):
        return self._history_by_id(super().log_change(request, obj, message), obj)

    @staticmethod
    def _history_by_id(entry, obj):
        if entry is not None:
            entry.object_repr = f"review {obj.pk}"
            entry.save(update_fields=["object_repr"])
        return entry

    def _transition(self, request, queryset, action: str, done: str) -> None:
        run_each(
            request,
            queryset,
            lambda review, ctx: transition_review(
                review.id, action, ctx, tenant_id=review.tenant_id
            ),
            done,
        )

    @admin.action(description="Publish selected reviews (after confirming their content)")
    def publish_selected(self, request, queryset):
        reviews = bounded_selection(request, queryset, "publish")
        if reviews is None:
            return None
        if request.POST.get("confirm") != "yes":
            # Publishing makes the review's ready attachments in a visible moderation state
            # public too (media uploaded while it was pending carry `none`), so the moderator
            # sees each one here, not only a count. One query for the whole selection.
            prefetch_related_objects(
                reviews,
                Prefetch(
                    "media",
                    queryset=ReviewMedia.objects.filter(
                        status=MediaStatus.READY, moderation_status__in=VISIBLE_MODERATION
                    ).order_by("position", "created_at", "id"),
                    to_attr="public_media",
                ),
            )
            warn_left_the_list(request, reviews)
            if not reviews:
                return None
            previews = Previews(request)
            rows = []
            for review in reviews:
                attachments = [
                    {
                        "label": f"{media.kind} {media.content_type}, {media.size_bytes} bytes",
                        **previews.link(media),
                    }
                    for media in review.public_media
                ]
                rows.append(
                    {
                        "id": review.id,
                        "label": f"{'★' * review.rating} {review.title or '(no title)'}",
                        "details": [
                            review.body or "(no body)",
                            f"status {review.status}",
                            f"tenant {review.tenant_id}, application {review.application_id}",
                        ],
                        "attachments": attachments,
                        "version": review.version,
                        "media_version": review.media_version,
                    }
                )
            previews.log()
            return confirm_page(
                self, request, queryset, action="publish_selected", title="Publish", rows=rows
            )

        def publish(review, ctx):
            expected_version, expected_media_version = versions_from(request, review.id)
            transition_review(
                review.id,
                transitions.PUBLISH,
                ctx,
                tenant_id=review.tenant_id,
                expected_version=expected_version,
                expected_media_version=expected_media_version,
            )

        run_each(request, reviews, publish, "Published")
        return None

    @admin.action(description="Reject selected reviews")
    def reject_selected(self, request, queryset):
        self._transition(request, queryset, transitions.REJECT, "Rejected")

    @admin.action(description="Hide selected reviews")
    def hide_selected(self, request, queryset):
        self._transition(request, queryset, transitions.HIDE, "Hid")

    @admin.action(description="Remove selected reviews")
    def remove_selected(self, request, queryset):
        self._transition(request, queryset, transitions.REMOVE, "Removed")


@admin.register(ReviewRevision)
class ReviewRevisionAdmin(ReadOnlyModelAdmin):
    # Revisions are decided through the API (the note above the list says how); the appended
    # columns carry every value those calls need. Appended, so 1.0.0 sort bookmarks keep theirs.
    list_display = (
        "review",
        "rating",
        "title",
        "base_version",
        "created_at",
        "review_uuid",
        "revision_uuid",
        "review__tenant_id",
        "review__application_id",
        "namespace_type",
        "namespace_id",
    )
    list_select_related = ("review",)
    ordering = ("-created_at", "-id")
    list_before_template = "console/revision_note.html"

    @admin.display(description="Review id", ordering="review__id")
    def review_uuid(self, obj) -> str:
        return str(obj.review_id)

    # The API decides the revision the operator saw: a newer edit has a new id and is refused
    # with revision_superseded (docs/spec.md 4.4).
    @admin.display(description="Revision id", ordering="id")
    def revision_uuid(self, obj) -> str:
        return str(obj.id)

    # Two columns, not "type/id": either part may contain "/" (core.namespaces), and each is
    # one header. "global" is a reserved type, so it cannot be mistaken for a real one.
    # The API keeps namespace values as sent, spaces included, so the cell keeps every space:
    # an operator copies it into a header.
    @admin.display(description="Namespace type", ordering="review__namespace_type")
    def namespace_type(self, obj) -> str:
        return verbatim(obj.review.namespace_type or "global")

    @admin.display(description="Namespace id", ordering="review__namespace_id")
    def namespace_id(self, obj) -> str | None:
        value = obj.review.namespace_id
        return None if value is None else verbatim(value)


OTHER_LOCATION = "other_location"
NOT_ATTEMPTED = "not_attempted"


class MediaDelete:
    """ "Delete selected media": `delete_media` per row, and an outcome counted by status.

    A row stored under another storage location than this server's is never attempted (the
    delete would hit this server's store, report success and leave the file). After the first
    row that stays `deleting` (storage did not confirm) no further storage call is made: a dead
    backend would otherwise be called once per row. `delete_media` swallows the StorageError,
    so the request id and media ids reach the log here (`storage.call` lines carry no request id).
    """

    def __init__(self, request):
        self.request = request
        self.failed = False

    def write(self, media, ctx):
        before = media.status
        if media.storage_location_id != settings.STORAGE_LOCATION_ID:
            return media, before, OTHER_LOCATION
        if self.failed:
            return media, before, NOT_ATTEMPTED
        row = delete_media(media.review_id, media.id, ctx, tenant_id=media.tenant_id)
        if row.status == MediaStatus.DELETING and before != MediaStatus.DELETING:
            self.failed = True
        return media, before, row.status

    def run(self, items) -> None:
        run_each(self.request, items, self.write, "Deleted", report=self.report)

    def report(self, results) -> None:
        request = self.request
        gone = (MediaStatus.DELETED, MediaStatus.DELETING)
        deleted = [
            m for m, before, after in results if after == MediaStatus.DELETED and before not in gone
        ]
        already = [m for m, before, _ in results if before == MediaStatus.DELETED]
        earlier = [
            m
            for m, before, after in results
            if before == MediaStatus.DELETING and after not in (OTHER_LOCATION, NOT_ATTEMPTED)
        ]
        stuck = [
            m
            for m, before, after in results
            if after == MediaStatus.DELETING and before not in gone
        ]
        skipped = [m for m, _, after in results if after == NOT_ATTEMPTED]
        elsewhere: dict[str, int] = {}
        for media, _, after in results:
            if after == OTHER_LOCATION:
                elsewhere[media.storage_location_id] = (
                    elsewhere.get(media.storage_location_id, 0) + 1
                )
        request_id = getattr(request, "request_id", None) or "unknown"
        if deleted:
            messages.success(request, f"Deleted {len(deleted)} item(s).")
        if already:
            messages.info(request, f"{len(already)} item(s) were already deleted.")
        if earlier:
            messages.info(
                request,
                f"{len(earlier)} item(s) were already deleting from an earlier attempt; "
                "cleanup_media retries them.",
            )
        for location, count in sorted(elsewhere.items()):
            messages.warning(
                request,
                f"{count} item(s) are stored under location {location}, not "
                f"{settings.STORAGE_LOCATION_ID}; not attempted.",
            )
        if stuck:
            messages.warning(
                request,
                f"{len(stuck)} item(s) are still deleting: the {files.backend_name()} storage "
                "backend (OCTOREVIEW_STORAGE_BACKEND) did not confirm (request "
                f"{request_id}; the server log's console.media_delete_incomplete line lists "
                "them). Selecting them again does not retry. Run cleanup_media once storage is "
                "back: make cleanup-media with the same overrides you gave make run, docker "
                "compose exec octoreview python manage.py cleanup_media for Compose "
                "(docs/operations.md, 'Admin console').",
            )
        if skipped:
            messages.warning(
                request, f"{len(skipped)} item(s) were not attempted after the first failure."
            )
        if stuck or skipped:
            logger.warning(
                "console.media_delete_incomplete",
                extra={
                    "request_id": getattr(request, "request_id", None),
                    "event": {
                        "backend": files.backend_name(),
                        "still_deleting": [str(m.id) for m in stuck],
                        "not_attempted": [str(m.id) for m in skipped],
                    },
                },
            )


@admin.register(ReviewMedia)
class ReviewMediaAdmin(QueueModelAdmin):
    queue = MEDIA_QUEUE
    # tenant and application are appended, so every 1.0.0 column keeps its `o=` index.
    list_display = (
        "review",
        "kind",
        "status",
        "moderation_status",
        "content_type",
        "size_bytes",
        "created_at",
        "tenant_id",
        "application_id",
    )
    list_filter = ("status", "moderation_status", "kind")
    search_fields = ("id",)
    ordering = ("-created_at", "-id")
    actions = ("approve_selected", "reject_selected", "delete_media_selected")

    @admin.action(description="Approve selected media (after viewing them)")
    def approve_selected(self, request, queryset):
        items = bounded_selection(request, queryset.select_related("review"), "approve")
        if items is None:
            return None
        if request.POST.get("confirm") != "yes":
            warn_left_the_list(request, items)
            if not items:
                return None
            previews = Previews(request)
            rows = []
            for media in items:
                review = media.review
                rows.append(
                    {
                        "id": media.id,
                        "label": f"{media.kind} {media.content_type}, {media.size_bytes} bytes",
                        # The review's full id tells apart reviews with no or equal titles, and
                        # the Reviews list finds it. Its status: approving media on a hidden or
                        # removed review does not make it public.
                        "details": [
                            f"review {review.id}: {review.title or '(no title)'} ({review.status})",
                            f"tenant {media.tenant_id}, application {media.application_id}",
                        ],
                        **previews.link(media),
                        # The guard is on the review: approving shows media publicly.
                        "version": review.version,
                        "media_version": review.media_version,
                    }
                )
            previews.log()
            return confirm_page(
                self, request, queryset, action="approve_selected", title="Approve", rows=rows
            )

        # Each approval adds exactly 1 to its review's media_version (touch_review). Several
        # items of one review approved together therefore chain: the first is checked against
        # the versions the page showed, each later one against the previous approval's result.
        # A change by anyone else still mismatches under the review lock and is refused.
        chained: dict = {}

        def approve(media, ctx):
            expected = chained.get(media.review_id) or versions_from(request, media.id)
            moderate_media(
                media.review_id,
                media.id,
                "approve",
                ctx,
                tenant_id=media.tenant_id,
                expected_version=expected[0],
                expected_media_version=expected[1],
            )
            chained[media.review_id] = (expected[0], expected[1] + 1)

        run_each(request, items, approve, "Approved")
        return None

    @admin.action(
        description="Delete selected media (development; after confirming)",
        permissions=["dev_crud"],
    )
    def delete_media_selected(self, request, queryset):
        items = bounded_selection(request, queryset.select_related("review"), "delete")
        if items is None:
            return None
        if request.POST.get("confirm") != "yes":
            warn_left_the_list(request, items)
            if not items:
                return None
            rows = [
                {
                    "id": media.id,
                    "label": f"{media.kind} {media.content_type}, {media.size_bytes} bytes",
                    "details": [
                        f"review {media.review_id}: {media.review.title or '(no title)'}",
                        f"tenant {media.tenant_id}, application {media.application_id}",
                        f"status {media.status}, stored under location {media.storage_location_id}",
                    ],
                }
                for media in items
            ]
            return confirm_page(
                self,
                request,
                queryset,
                action="delete_media_selected",
                title="Delete",
                rows=rows,
                heading="Delete these files",
                consequence=(
                    "These files are removed from storage; each row stays as deleted for audit. "
                    "This cannot be undone."
                ),
                button="Delete files",
            )
        MediaDelete(request).run(items)
        return None

    @admin.action(description="Reject selected media")
    def reject_selected(self, request, queryset):
        run_each(
            request,
            queryset,
            lambda media, ctx: moderate_media(
                media.review_id, media.id, "reject", ctx, tenant_id=media.tenant_id
            ),
            "Rejected",
        )
