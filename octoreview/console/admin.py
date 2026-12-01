"""Admin registrations for the operator console (docs/spec.md section 13).

Every model is read-only here: status, rating, counter and version fields change only through
the lifecycle services. The moderation actions on reviews and media call those services with an
`admin:<username>` actor. Publishing a review or approving a media item goes through a
confirmation page that shows the content and carries the review's `version` and
`media_version`, so the version guard holds: nothing the moderator has not seen goes public
(spec section 4.4).
"""

from __future__ import annotations

import logging

from django.contrib import admin
from django.db.models import Prefetch, Value, prefetch_related_objects
from django.db.models.functions import Coalesce, NullIf
from django.template.response import TemplateResponse
from django.utils import timezone
from django.utils.html import format_html

from octoreview.audit.models import AuditLog
from octoreview.console.base import (
    QueueModelAdmin,
    ReadOnlyModelAdmin,
    bounded_selection,
    pretty_json,
    warn_left_the_list,
)
from octoreview.console.navigation import MEDIA_QUEUE, REVIEW_QUEUE
from octoreview.entities.models import ApplicationSettings, Entity, ModerationMode
from octoreview.events.models import OutboxEvent
from octoreview.lifecycle import transitions
from octoreview.lifecycle.media import moderate_media
from octoreview.lifecycle.services import transition_review
from octoreview.media import files
from octoreview.media import selectors as media_selectors
from octoreview.media.models import VISIBLE_MODERATION, MediaStatus, ReviewMedia
from octoreview.reviews.models import Review, ReviewRevision
from octoreview.service_auth.models import ServiceClient, ServiceClientGrant

# --- service keys: an allowlist, so `hashed_key` (or any later secret column) never renders ---


@admin.register(ServiceClient)
class ServiceClientAdmin(ReadOnlyModelAdmin):
    list_display = ("name", "key_prefix", "is_active", "expires_at", "last_used_at", "created_at")
    list_filter = ("is_active",)
    search_fields = ("name", "key_prefix")
    ordering = ("name", "id")
    fields = (
        "name",
        "key_prefix",
        "is_active",
        "expires_at",
        "last_used_at",
        "created_at",
        "updated_at",
        "metadata_pretty",
    )
    readonly_fields = fields

    @admin.display(description="Metadata")
    def metadata_pretty(self, obj) -> str:
        return pretty_json(obj.metadata)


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
class ApplicationSettingsAdmin(ReadOnlyModelAdmin):
    # The third column stays at index 2, so a sorted 1.0.0 bookmark (`?o=2`) keeps working.
    list_display = ("tenant_id", "application_id", "moderation_mode_in_effect", "max_storage_bytes")
    search_fields = ("tenant_id", "application_id")
    ordering = ("tenant_id", "application_id")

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
class EntityAdmin(ReadOnlyModelAdmin):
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


# --- moderation ------------------------------------------------------------------------------


def confirm_page(modeladmin, request, queryset, *, action: str, title: str, rows: list[dict]):
    """The confirmation step: shows what will go public and carries the versions it showed."""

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


@admin.register(Review)
class ReviewAdmin(QueueModelAdmin):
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

    def _transition(self, request, queryset, action: str, done: str) -> None:
        self.run_each(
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

        self.run_each(request, reviews, publish, "Published")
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
    actions = ("approve_selected", "reject_selected")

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

        self.run_each(request, items, approve, "Approved")
        return None

    @admin.action(description="Reject selected media")
    def reject_selected(self, request, queryset):
        self.run_each(
            request,
            queryset,
            lambda media, ctx: moderate_media(
                media.review_id, media.id, "reject", ctx, tenant_id=media.tenant_id
            ),
            "Rejected",
        )
