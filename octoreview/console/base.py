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
from django.contrib.admin import helpers
from django.contrib.admin.views.main import IGNORED_PARAMS, PAGE_VAR
from django.core.paginator import EmptyPage, Paginator
from django.http import HttpRequest
from django.utils.html import format_html
from django.utils.text import smart_split, unescape_string_literal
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
        """Apply `write(row, ctx)` per row under one operation id; report successes, refusals and
        selected rows that are no longer in the list."""

        ctx = admin_audit_context(request)
        succeeded = 0
        ran = []
        for row in rows:
            ran.append(row)
            try:
                write(row, ctx)
            except DomainError as exc:
                messages.error(request, f"{row}: {exc.message} ({exc.code})")
            else:
                succeeded += 1
        if succeeded:
            messages.success(request, f"{done} {succeeded} item(s).")
        warn_left_the_list(request, ran)


# The console's page size, and the most one confirmation page lists: each row posts three
# fields, and Django refuses a form over DATA_UPLOAD_MAX_NUMBER_FIELDS (1,000).
MAX_CONFIRMED_ITEMS = 100


def bounded_selection(request, queryset, verb: str) -> list | None:
    """The selected rows, or None (and an error message) over the confirmation limit.

    One read of at most one row past the limit, and the caller lists and acts on exactly those
    rows: with a separate count, rows matching a select-across could arrive between the count
    and the read, and the page would list more than the limit.
    """

    rows = list(queryset[: MAX_CONFIRMED_ITEMS + 1])
    if len(rows) <= MAX_CONFIRMED_ITEMS:
        return rows
    # The count only words the message; the refusal rests on the read above.
    count = max(queryset.count(), len(rows))
    messages.error(
        request,
        f"Select at most {MAX_CONFIRMED_ITEMS} items to {verb} at once; "
        f"this selection has {count}.",
    )
    return None


def left_the_list(request, rows) -> int:
    """How many posted ids the list no longer holds.

    Django rebuilds the list's filtered queryset on every action POST and keeps only the posted
    ids still in it, so an item another moderator decided, or one that changed so the filter no
    longer matches, drops out silently. With `select_across=1` the posted ids are only the
    visible page, so nothing is compared.
    """

    if request.POST.get("select_across") == "1":
        return 0
    posted = set(request.POST.getlist(helpers.ACTION_CHECKBOX_NAME))
    return len(posted - {str(row.pk) for row in rows})


def warn_left_the_list(request, rows) -> int:
    missing = left_the_list(request, rows)
    if missing:
        messages.warning(
            request,
            f"{missing} selected item(s) are no longer in this list: someone else decided them, "
            "or they changed so the list's filter no longer matches. Nothing was done to them; "
            "reload the list to see where they are.",
        )
    return missing


class LastPagePaginator(Paginator):
    """A page number past the end means the last page.

    A list shrinks while moderators work it, so the page in the URL can pass the last page
    between a GET and the action POST (or the redirect after it). Django answers that with the
    bare list at `?e=1`, dropping the action without a message. The paginator caches its one
    count, so the check and the rows it reads agree however the list moves meanwhile; a number
    below one still raises.
    """

    def validate_number(self, number):
        try:
            return super().validate_number(number)
        except EmptyPage:
            # Only reached once `number` parsed as an integer.
            if int(number) > self.num_pages:
                return self.num_pages
            raise


class QueueChangeList(ChangeList):
    """The Reviews and Review media lists: queue-aware sort arrows, and a page that shrank.

    Django orders the rows with `ModelAdmin.get_ordering` but draws the arrows from the default
    ordering read here, so without this the "Created at" arrow would point the wrong way.
    """

    def _get_default_ordering(self):
        if queue_requested(self.model_admin.queue, self.filter_params):
            return QUEUE_ORDERING
        return super()._get_default_ordering()

    def get_results(self, request):
        super().get_results(request)
        # LastPagePaginator served the last page for a number past it; the page links mark the
        # page shown. Same paginator, so the same count.
        if self.multi_page and self.page_num > self.paginator.num_pages:
            self.page_num = self.paginator.num_pages
        if not self.show_full_result_count:
            # No whole-table total: Unfold's header would read "N results (Show all)" on every
            # page, its link opening the unfiltered list while the pagination bar's own "Show
            # all" keeps this filter. Equal counts drop that header line; the footer still shows
            # the count, and the "All" tab opens the unfiltered list.
            self.full_result_count = self.result_count

    @property
    def queue_narrowed(self) -> bool:
        """On the queue view: a search or a filter beyond the queue's own hides waiting items.

        Reads `query`, the search Django validated: one its form rejects (a null character, say)
        searches nothing.
        """

        return narrows_queue(self.model_admin.queue, self.params, self.query)


class QueueModelAdmin(ModerationModelAdmin):
    """A moderation list with an "Awaiting moderation" tab, filtered by `queue`.

    On the queue view the list runs oldest first (a column sort still wins), shows a note on what
    waits there, and an empty queue says so instead of Unfold's "Create a new item or reset your
    filters", whose button would leave the queue.
    """

    queue: dict[str, str] = {}
    paginator = LastPagePaginator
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
        return super().changelist_view(request, {**context, **(extra_context or {})})


def narrows_queue(queue: dict[str, str], params, query: str) -> bool:
    """A search term, or a filter beyond the queue's own, hides some waiting items.

    `params` are the list's query parameters and `query` its validated search. Django's display
    controls (sort, page, show all, facets, popup; the search itself is `query`) hide nothing.
    """

    if has_search_term(query):
        return True
    return any(key not in queue and key not in IGNORED_PARAMS and key != PAGE_VAR for key in params)


def has_search_term(search: str) -> bool:
    """A non-empty term, split as `ModelAdmin.get_search_results` splits it.

    Spaces give no term, and `""` or `''` unquote to an empty one, which matches every row.
    """

    for bit in smart_split(search):
        if bit.startswith(('"', "'")) and bit[0] == bit[-1]:
            bit = unescape_string_literal(bit)
        if bit:
            return True
    return False
