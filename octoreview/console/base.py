"""Shared pieces of the operator console, ported from octonomy's `core/admin_base.py`.

The console is a thin presentation layer: it reads models directly, and every write goes
through the domain services, which enforce the state machine, the version guard and the
audit + outbox side effects. A service refusal becomes a form error or an admin message, never
a 500. The development controls (add, change and the `dev_crud` actions) exist only while
`dev_crud_enabled()`.
"""

from __future__ import annotations

import json
import uuid
from typing import Any
from urllib.parse import urlencode

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.contrib.admin.views.autocomplete import AutocompleteJsonView
from django.contrib.admin.views.main import IGNORED_PARAMS, PAGE_VAR
from django.core.exceptions import PermissionDenied
from django.core.paginator import EmptyPage, Paginator
from django.http import HttpRequest, HttpResponseRedirect
from django.utils.html import format_html
from django.utils.text import smart_split, unescape_string_literal
from unfold.admin import ModelAdmin as UnfoldModelAdmin
from unfold.views import ChangeList

from octoreview.console.navigation import queue_requested
from octoreview.core.audit_context import AuditContext
from octoreview.core.errors import DomainError
from octoreview.entities.models import Entity
from octoreview.service_auth.demo import DEMO_APPLICATION, DEMO_TENANT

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


def dev_crud_enabled() -> bool:
    """The development controls' gate (docs/operations.md "Admin console").

    The console mounted, `OCTOREVIEW_ADMIN_DEV_CRUD` on and DEBUG on, read per request: with any
    one off every octoreview model stays read-only, as it was before the controls existed.
    """

    return bool(settings.ADMIN_ENABLED and settings.ADMIN_DEV_CRUD and settings.DEBUG)


def environment_badge(request) -> list[str] | None:
    """Unfold's `ENVIRONMENT` callback: a header badge while the development controls are on."""

    return ["Development CRUD", "warning"] if dev_crud_enabled() else None


class ConsoleRefusal(Exception):
    """A refusal only the console makes, rendered by the save trap like a `DomainError`.

    Its code is console-local (docs/operations.md "Admin console" lists them), not an API error,
    so it gets no doc link and docs/errors.md does not list it.
    """

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.message = message
        self.code = code


# Codes whose service message names an API call: the save trap shows the console form's wording.
ENTITY_INACTIVE = "This entity is inactive; reactivate it on its Entities page first."
REVIEW_EXISTS = (
    "This author already has a review of this entity (and source ref) that is not removed; "
    "find it in the Reviews list."
)
CONSOLE_WORDING = {"entity_inactive": ENTITY_INACTIVE, "review_exists": REVIEW_EXISTS}


def trap_message(request, exc: DomainError | ConsoleRefusal):
    """ "Nothing was saved: <message> (<code>; request <id>). Enter the values again."

    Built with `format_html`, so the message and every value are escaped; a `DomainError` code
    links to its entry in docs/errors.md.
    """

    message = CONSOLE_WORDING.get(exc.code, exc.message).rstrip(".")
    request_id = getattr(request, "request_id", None) or "unknown"
    if isinstance(exc, DomainError):
        code = format_html(
            '<a href="{}" class="underline">{}</a>',
            f"{settings.ERROR_DOC_BASE_URL}#{exc.code}",
            exc.code,
        )
    else:
        code = exc.code
    return format_html(
        "Nothing was saved: {} ({}; request {}). Enter the values again.",
        message,
        code,
        request_id,
    )


def entity_label(entity) -> str:
    """`tenant / application / ns type="<type>" id="<id>" / type/external_id` (or `global`).

    The picker tells apart entities with the same key in different scopes. The namespace parts
    are JSON-quoted, so ("team:a", "b") and ("team", "a:b") never read alike.
    """

    if entity.namespace_type is None:
        scope = "global"
    else:
        scope = (
            f"ns type={json.dumps(entity.namespace_type, ensure_ascii=False)} "
            f"id={json.dumps(entity.namespace_id, ensure_ascii=False)}"
        )
    return (
        f"{entity.tenant_id} / {entity.application_id} / {scope} / "
        f"{entity.entity_type}/{entity.external_id}"
    )


class EntityLabelAutocompleteJsonView(AutocompleteJsonView):
    """The site's autocomplete: entities read as `entity_label` while the controls are on.

    With the gate closed the answer is Django's stock one, as before the controls existed.
    """

    def serialize_result(self, obj, to_field_name):
        result = super().serialize_result(obj, to_field_name)
        if dev_crud_enabled() and isinstance(obj, Entity):
            result["text"] = entity_label(obj)
        return result


class ReadOnlyModelAdmin(UnfoldModelAdmin):
    """View, list, search and filter only: every add, change and delete is denied.

    The base of every octoreview admin. Its actions are Django's permission-filtered ones, so an
    action declared `permissions=["dev_crud"]` shows only while the development controls are on,
    and its change form carries `dev_crud_note` (false here) for `console/dev_note.html`.
    """

    change_form_before_template = "console/dev_note.html"
    # The note shown above an add form or an editable change form (DevCrudMixin admins).
    dev_crud_note: str | None = None

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def has_dev_crud_permission(self, request) -> bool:
        return dev_crud_enabled()

    def delete_model(self, request, obj):
        # Defense in depth: delete permission is off everywhere, so Django never offers its
        # delete view or `delete_selected` (a hard QuerySet.delete()); removal is a domain verb.
        raise PermissionDenied

    def delete_queryset(self, request, queryset):
        raise PermissionDenied

    def get_actions(self, request):
        return admin.ModelAdmin.get_actions(self, request)

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        editable = add or self.has_change_permission(request, obj)
        context["dev_crud_note"] = (
            self.dev_crud_note if dev_crud_enabled() and editable and self.dev_crud_note else False
        )
        return super().render_change_form(request, context, add, change, form_url, obj)


class ModerationModelAdmin(ReadOnlyModelAdmin):
    """Read-only, plus the moderation actions a subclass lists in `actions`."""


def run_each(request, rows, write, done: str, report=None) -> uuid.UUID:
    """Apply `write(row, ctx)` per row under one operation id; report successes, refusals and
    selected rows that are no longer in the list. Returns the operation id.

    `report(results)`, given the values `write` returned for the rows that succeeded, replaces
    the "{done} N item(s)." line.
    """

    operation_id = uuid.uuid4()
    ctx = admin_audit_context(request, operation_id)
    results = []
    ran = []
    for row in rows:
        ran.append(row)
        try:
            result = write(row, ctx)
        except DomainError as exc:
            messages.error(request, f"{row}: {exc.message} ({exc.code})")
        else:
            results.append(result)
    if report is not None:
        report(results)
    elif results:
        messages.success(request, f"{done} {len(results)} item(s).")
    warn_left_the_list(request, ran)
    return operation_id


class ServiceAdminMixin:
    """Admin writes through a domain service (ported from octonomy's `core/admin_base.py`,
    commit 2c742c0; docs/architecture.md lists what differs).

    `save_model` never calls `obj.save()`: the service owns the write (its transaction, audit
    row and outbox event), and the row it returns replaces the form's unsaved instance for
    Django's History entry and redirect. A refusal that gets past the form is trapped after
    Django's atomic block rolled the whole submission back.
    """

    def new_operation(self, request: HttpRequest) -> tuple[uuid.UUID, AuditContext]:
        operation_id = uuid.uuid4()
        return operation_id, admin_audit_context(request, operation_id)

    def service_create(self, request, form, ctx: AuditContext):
        raise NotImplementedError

    def service_update(self, request, obj, form, ctx: AuditContext):
        raise NotImplementedError

    @staticmethod
    def sync_persisted_instance(target, source) -> None:
        """Copy the row the service saved, its real primary key included, onto Django's `obj`."""

        if source is None:
            return
        for field in source._meta.concrete_fields:
            setattr(target, field.attname, getattr(source, field.attname))
        target._state.adding = False
        target._state.db = source._state.db

    def save_model(self, request, obj, form, change):
        operation_id, ctx = self.new_operation(request)
        # The review change message finds its revision by this id (ReviewAdmin).
        request.console_operation_id = operation_id
        if change:
            persisted = self.service_update(request, obj, form, ctx)
        else:
            persisted = self.service_create(request, form, ctx)
        self.sync_persisted_instance(obj, persisted)

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        # Django runs the POST inside transaction.atomic, so a refusal raised by the service has
        # rolled back the row, its audit row and its outbox event by the time it reaches here.
        # The page reloads with its query string (a related-object popup stays a popup); the
        # typed values are not kept, and the message says so.
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except (DomainError, ConsoleRefusal) as exc:
            messages.error(request, trap_message(request, exc))
            return HttpResponseRedirect(request.get_full_path())


class DevCrudMixin(ServiceAdminMixin):
    """Add and change through the services while the development controls are on.

    With the gate closed the admin is exactly its read-only self: the stock form, the stock
    fields and no write permission.
    """

    # The fields of the add form and of the editable change form (gate open).
    add_fields: tuple[str, ...] = ()
    change_fields: tuple[str, ...] = ()
    # Shown read-only beside `change_fields` (gate open).
    change_readonly_fields: tuple[str, ...] = ()

    def has_add_permission(self, request) -> bool:
        return dev_crud_enabled() and bool(self.add_fields)

    def has_change_permission(self, request, obj=None) -> bool:
        return dev_crud_enabled() and bool(self.change_fields) and self.editable(request, obj)

    def editable(self, request, obj) -> bool:
        return True

    def get_form(self, request, obj=None, change=False, **kwargs):
        if not dev_crud_enabled():
            # Today's read-only page, field for field.
            kwargs["form"] = forms.ModelForm
        return super().get_form(request, obj, change, **kwargs)

    def get_fields(self, request, obj=None):
        if not dev_crud_enabled():
            return super().get_fields(request, obj)
        fields = self.add_fields if obj is None else self.change_fields
        return [*fields, *self.get_readonly_fields(request, obj)]

    def get_readonly_fields(self, request, obj=None):
        if not dev_crud_enabled():
            return super().get_readonly_fields(request, obj)
        # An add form has no read-only fields, even where the admin's read-only page lists some
        # (Service clients): Django would drop them from the form and show them empty.
        return () if obj is None else self.change_readonly_fields

    def get_changeform_initial_data(self, request):
        # The demo scope first; a `?field=value` in the URL wins, and typed values win over both.
        initial = {}
        if "tenant_id" in self.add_fields:
            initial = {"tenant_id": DEMO_TENANT, "application_id": DEMO_APPLICATION}
        return {**initial, **super().get_changeform_initial_data(request)}

    def message_user(self, request, message, level=messages.INFO, *args, **kwargs):
        # A save that needs more than Django's stock "added" / "changed" line puts its own on the
        # request (`console_message`); it replaces the stock success line once.
        replacement = getattr(request, "console_message", None)
        if replacement is not None and level == messages.SUCCESS:
            request.console_message = None
            message, level = replacement
        return super().message_user(request, message, level, *args, **kwargs)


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
