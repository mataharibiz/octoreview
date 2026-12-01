"""Shared pieces of the operator console, ported from octonomy's `core/admin_base.py`.

The console is a thin presentation layer: it reads models directly, and every write goes
through the lifecycle services, which enforce the state machine, the version guard and the
audit + outbox side effects. A service refusal becomes an admin message, never a 500.
"""

from __future__ import annotations

import json
import uuid
from typing import Any
from urllib.parse import urlencode

from django.contrib import admin, messages
from django.contrib.admin.views.main import ORDER_VAR, PAGE_VAR, SEARCH_VAR
from django.http import HttpRequest
from django.utils.html import format_html
from unfold.admin import ModelAdmin as UnfoldModelAdmin
from unfold.views import ChangeList

from octoreview.console.navigation import queue_requested
from octoreview.core.audit_context import AuditContext
from octoreview.core.errors import DomainError

# A queue lists the oldest waiting item first, so the next one to decide is on the first page.
QUEUE_ORDERING = ("created_at", "id")


def admin_audit_context(
    request: HttpRequest, operation_id: uuid.UUID | None = None
) -> AuditContext:
    """`admin:<username>` as the actor, so console writes are attributable in audit and events.

    One operation id per submission, shared by every row of a bulk action.
    """

    return AuditContext(
        actor_id=f"admin:{request.user.get_username()}"[:255],
        request_id=getattr(request, "request_id", None),
        operation_id=operation_id or uuid.uuid4(),
    )


def pretty_json(value: Any) -> str:
    try:
        text = json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(value)
    return format_html('<pre style="white-space:pre-wrap;margin:0">{}</pre>', text)


class ReadOnlyModelAdmin(UnfoldModelAdmin):
    """View, list, search and filter only: every add, change and delete is denied."""

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def get_actions(self, request):
        return {}


class ModerationModelAdmin(ReadOnlyModelAdmin):
    """Read-only, plus the moderation actions a subclass lists in `actions`."""

    def get_actions(self, request):
        return admin.ModelAdmin.get_actions(self, request)

    @staticmethod
    def run_each(request, rows, write, done: str) -> None:
        """Apply `write(row, ctx)` per row under one operation id; report successes and refusals."""

        ctx = admin_audit_context(request)
        succeeded = 0
        for row in rows:
            try:
                write(row, ctx)
            except DomainError as exc:
                messages.error(request, f"{row}: {exc.message} ({exc.code})")
            else:
                succeeded += 1
        if succeeded:
            messages.success(request, f"{done} {succeeded} item(s).")


class QueueChangeList(ChangeList):
    """Draws the header's sort arrows from the queue's order on a queue view.

    Django orders the rows with `ModelAdmin.get_ordering` but draws the arrows from the default
    ordering read here, so without this the "Created at" arrow would point the wrong way.
    """

    def _get_default_ordering(self):
        if queue_requested(self.model_admin.queue, self.params):
            return QUEUE_ORDERING
        return super()._get_default_ordering()


class QueueModelAdmin(ModerationModelAdmin):
    """A moderation list with an "Awaiting moderation" tab, filtered by `queue`.

    On the queue view the list runs oldest first (a column sort still wins), shows a note on what
    waits there, and an empty queue says so instead of Unfold's "Create a new item or reset your
    filters", whose button would leave the queue.
    """

    queue: dict[str, str] = {}
    list_before_template = "console/queue_note.html"
    change_list_template = "console/queue_change_list.html"
    # Drops the second, whole-table COUNT(*) Django runs on every page of these lists.
    show_full_result_count = False

    def get_ordering(self, request):
        if queue_requested(self.queue, request.GET):
            return QUEUE_ORDERING
        return super().get_ordering(request)

    def get_changelist(self, request, **kwargs):
        return QueueChangeList

    def changelist_view(self, request, extra_context=None):
        on_queue = queue_requested(self.queue, request.GET)
        context = {"queue_view": on_queue}
        if on_queue:
            context["queue_url"] = f"{request.path}?{urlencode(self.queue)}"
            context["queue_narrowed"] = narrows_queue(self.queue, request.GET)
        return super().changelist_view(request, {**context, **(extra_context or {})})


def narrows_queue(queue: dict[str, str], params) -> bool:
    """A search, or a filter beyond the queue's own, hides some waiting items."""

    for key, value in params.items():
        if key in queue or key in (ORDER_VAR, PAGE_VAR) or (key == SEARCH_VAR and not value):
            continue
        return True
    return False
