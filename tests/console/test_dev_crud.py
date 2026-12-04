"""The console's development controls (docs/operations.md "Admin console", #83).

Add and change for application settings, entities and reviews, "Deactivate selected entities"
and "Delete selected media", all through the domain services and only while the gate is open:
the console mounted, `ADMIN_DEV_CRUD` on and DEBUG on.
"""

from __future__ import annotations

import io
import json
import logging
import uuid

import pytest
from django import forms
from django.conf import settings as conf
from django.contrib import admin, messages
from django.contrib.admin.models import LogEntry
from django.contrib.admin.widgets import AutocompleteSelect
from django.core.checks import run_checks
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.template.defaulttags import URLNode
from django.test import RequestFactory
from django.utils import timezone

from octoreview.audit.models import AuditLog
from octoreview.console.admin import DEMO_KEY_MARK, KEY_NOTE, PENDING_ADDED
from octoreview.console.base import dev_crud_enabled, entity_label
from octoreview.console.forms import ReviewForm, ServiceClientForm
from octoreview.core.audit_context import AuditContext
from octoreview.core.namespaces import GLOBAL_SCOPE, scope_from_values
from octoreview.entities.models import ApplicationSettings, Entity
from octoreview.entities.services import get_or_create_entity
from octoreview.events.models import OutboxEvent
from octoreview.lifecycle import transitions
from octoreview.lifecycle.erasure import erase_author
from octoreview.lifecycle.services import (
    NewReview,
    create_review,
    transition_review,
    update_review,
)
from octoreview.media import files
from octoreview.media.models import MediaStatus, ReviewMedia, StorageLocation
from octoreview.media.selectors import storage_usage
from octoreview.reviews.models import Review, ReviewRevision, ReviewStatus
from octoreview.service_auth import services as key_services
from octoreview.service_auth.models import ServiceClient, ServiceClientGrant
from octoreview.service_auth.services import create_service_client_token, revoke_service_client
from tests.console.conftest import admin_enabled, make_media, make_review
from tests.test_media import SCOPES, path_of, upload
from tests.test_media import create_review as api_create_review

pytestmark = pytest.mark.django_db

SETTINGS = "/admin/entities/applicationsettings/"
ENTITIES = "/admin/entities/entity/"
REVIEWS = "/admin/reviews/review/"
MEDIA = "/admin/media/reviewmedia/"
KEYS = "/admin/service_auth/serviceclient/"
REQUEST_ID = "req_console-test"
OCTOREVIEW_ADMINS = (
    "entities.applicationsettings",
    "entities.entity",
    "reviews.review",
    "reviews.reviewrevision",
    "media.reviewmedia",
    "audit.auditlog",
    "events.outboxevent",
    "service_auth.serviceclient",
    "service_auth.serviceclientgrant",
)
DEV_ACTIONS = {"deactivate_selected", "delete_media_selected", "revoke_selected"}


@pytest.fixture
def dev(console, settings, root_client):
    """The gate open: the console mounted, the flag on, DEBUG on."""

    settings.ADMIN_DEV_CRUD = True
    settings.DEBUG = True
    return root_client


def ctx() -> AuditContext:
    return AuditContext(actor_id="test", request_id=None, operation_id=uuid.uuid4())


def entity(external_id="sku-1", *, tenant_id="tenant-a", application_id="app-1", scope=None):
    row, _ = get_or_create_entity(
        tenant_id=tenant_id,
        application_id=application_id,
        scope_context=scope or GLOBAL_SCOPE,
        entity_type="product",
        external_id=external_id,
        audit_context=ctx(),
    )
    return row


def form_data(response) -> dict:
    """What a browser would post back from the change or add page as rendered."""

    form = response.context["adminform"].form
    data = {}
    for name, field in form.fields.items():
        value = form[name].value()
        if isinstance(field.widget, forms.CheckboxInput):
            if value:
                data[name] = "on"
            continue
        if value is None:
            value = [] if isinstance(field, forms.MultipleChoiceField) else ""
        data[name] = value
    return data


def shown(response) -> list[tuple[int, str]]:
    return [(m.level, str(m.message)) for m in response.context["messages"]]


def errors(response) -> dict:
    """Field name ("__all__" for the form) to [(code, message)]."""

    form = response.context["adminform"].form
    return {
        name: [(error.code, " ".join(error.messages)) for error in data.as_data()]
        for name, data in form.errors.items()
    }


def audit_actions() -> list[str]:
    return list(AuditLog.objects.order_by("created_at", "id").values_list("action", flat=True))


def history() -> list[str]:
    return list(LogEntry.objects.order_by("id").values_list("object_repr", flat=True))


# --- the gate -------------------------------------------------------------------------------


@pytest.mark.parametrize("closed", ["ADMIN_DEV_CRUD", "DEBUG"])
def test_with_the_gate_closed_every_model_stays_read_only(console, root_client, settings, closed):
    settings.ADMIN_DEV_CRUD = True
    settings.DEBUG = True
    setattr(settings, closed, False)
    assert not dev_crud_enabled()
    row = entity()
    for path in (SETTINGS, ENTITIES, REVIEWS, KEYS):
        assert root_client.get(f"{path}add/").status_code == 403
        assert root_client.post(f"{path}add/", {}).status_code == 403
    page = root_client.get(f"{ENTITIES}{row.pk}/change/")
    assert page.status_code == 200
    assert page.context["has_change_permission"] is False
    assert root_client.post(f"{ENTITIES}{row.pk}/change/", {"metadata": "{}"}).status_code == 403
    for path in (ENTITIES, MEDIA, KEYS):
        listing = root_client.get(path).content.decode()
        assert "Deactivate selected entities" not in listing
        assert "Delete selected media" not in listing
        assert "Revoke selected keys" not in listing
    assert audit_actions() == ["entity.created"]


def test_with_the_console_unmounted_the_gate_is_closed(client, settings):
    settings.ADMIN_DEV_CRUD = True
    settings.DEBUG = True
    with admin_enabled(False):
        assert not dev_crud_enabled()
        assert client.get("/admin/").status_code == 404


@pytest.mark.parametrize("gate_open", [True, False])
def test_no_admin_ever_deletes(console, settings, superuser, gate_open):
    settings.ADMIN_DEV_CRUD = gate_open
    settings.DEBUG = gate_open
    request = RequestFactory().get("/admin/")
    request.user = superuser
    for label in OCTOREVIEW_ADMINS:
        model_admin = next(
            ma for model, ma in admin.site._registry.items() if model._meta.label_lower == label
        )
        assert not model_admin.has_delete_permission(request)
        assert "delete_selected" not in model_admin.get_actions(request)
        with pytest.raises(PermissionDenied):
            model_admin.delete_model(request, None)
        with pytest.raises(PermissionDenied):
            model_admin.delete_queryset(request, None)


def test_with_the_gate_open_the_moderation_actions_stay(dev):
    reviews = dev.get(REVIEWS).context["action_form"].fields["action"].choices
    media = dev.get(MEDIA).context["action_form"].fields["action"].choices
    review_actions = {name for name, _ in reviews if name}
    media_actions = {name for name, _ in media if name}
    assert {"publish_selected", "reject_selected", "hide_selected", "remove_selected"} <= (
        review_actions
    )
    assert {"approve_selected", "reject_selected", "delete_media_selected"} <= media_actions
    entity_actions = dev.get(ENTITIES).context["action_form"].fields["action"].choices
    assert "deactivate_selected" in {name for name, _ in entity_actions}
    key_actions = dev.get(KEYS).context["action_form"].fields["action"].choices
    assert "revoke_selected" in {name for name, _ in key_actions}


@pytest.mark.parametrize(
    ("flag", "debug", "warned"),
    [(True, False, True), (True, True, False), (False, False, False), (False, True, False)],
)
def test_w003_warns_only_for_the_flag_without_debug(settings, flag, debug, warned):
    settings.ADMIN_DEV_CRUD = flag
    settings.DEBUG = debug
    settings.ADMIN_ENABLED = False  # keeps W001 out of the way
    deploy = [m for m in run_checks(include_deployment_checks=True) if m.id == "octoreview.W003"]
    plain = [m for m in run_checks() if m.id.startswith("octoreview.")]
    assert plain == []
    assert bool(deploy) is warned
    if warned:
        (message,) = deploy
        assert message.level == 30  # a Warning: the image's start-up check never stops on it
        assert message.msg == (
            "OCTOREVIEW_ADMIN_DEV_CRUD is true with DEBUG=false; the console's development "
            "controls stay off."
        )
        assert message.hint == (
            "Unset it; it has no effect outside development. See docs/operations.md "
            "'Admin console'."
        )


# --- badge, note and defaults ---------------------------------------------------------------


def test_the_badge_and_note_show_only_while_the_gate_is_open(dev, settings):
    page = dev.get(f"{REVIEWS}add/").content.decode()
    assert "Development CRUD" in page
    assert "Development only. Applications create and change this through the REST API." in page
    assert "source_ref and a verified purchase need the reviews:attest scope" in page
    settings.ADMIN_DEV_CRUD = False
    row = entity()
    page = dev.get(f"{ENTITIES}{row.pk}/change/")
    assert "Development CRUD" not in page.content.decode()
    assert page.context["dev_crud_note"] is False


def test_a_view_only_review_page_shows_no_note(dev):
    review = make_review(status="rejected")
    page = dev.get(f"{REVIEWS}{review.pk}/change/")
    assert page.status_code == 200
    assert page.context["has_change_permission"] is False
    assert page.context["dev_crud_note"] is False
    assert "Applications create and change this" not in page.content.decode()


def test_an_add_form_opens_on_the_demo_scope_and_the_url_wins(dev):
    initial = dev.get(f"{SETTINGS}add/").context["adminform"].form.initial
    assert (initial["tenant_id"], initial["application_id"]) == ("demo", "storefront")
    initial = (
        dev.get(f"{ENTITIES}add/?application_id=storefront-queue").context["adminform"].form.initial
    )
    assert (initial["tenant_id"], initial["application_id"]) == ("demo", "storefront-queue")
    # Typed values win over both: a re-shown form keeps what was posted.
    page = dev.post(
        f"{ENTITIES}add/?application_id=storefront-queue",
        {"tenant_id": "tenant-z", "application_id": "app-z", "entity_type": "", "external_id": ""},
    )
    form = page.context["adminform"].form
    assert (form["tenant_id"].value(), form["application_id"].value()) == ("tenant-z", "app-z")


def test_an_add_form_shows_blank_json_fields(dev):
    # Not the text "null": blank is what the help text says stores {}.
    for path in (ENTITIES, REVIEWS):
        form = dev.get(f"{path}add/").context["adminform"].form
        assert form["metadata"].value() == ""
    assert 'name="metadata"' in dev.get(f"{ENTITIES}add/").content.decode()
    assert ">null</textarea>" not in dev.get(f"{REVIEWS}add/").content.decode()


@pytest.mark.parametrize("path", [SETTINGS, ENTITIES, REVIEWS, KEYS])
def test_every_form_field_is_styled_like_the_rest_of_the_console(dev, path):
    # Unfold styles only the fields it generates from model fields; a declared field with a
    # plain Django widget renders as a bare input without a border.
    pages = [dev.get(f"{path}add/")]
    if path == ENTITIES:
        pages.append(dev.get(f"{path}{entity().pk}/change/"))
    elif path == REVIEWS:
        pages.append(dev.get(f"{path}{published().pk}/change/"))
    elif path == KEYS:
        _, row = create_service_client_token(
            name="sdk", grants=[{"tenant_id": "demo", "scopes": ["entities:read"]}]
        )
        pages.append(dev.get(f"{path}{row.pk}/change/"))
    else:
        row = ApplicationSettings.objects.create(tenant_id="tenant-a", application_id="app-1")
        pages.append(dev.get(f"{path}{row.pk}/change/"))
    for page in pages:
        for name, field in page.context["adminform"].form.fields.items():
            widget = getattr(field.widget, "widget", field.widget)  # the related-field wrapper
            if widget.is_hidden or isinstance(widget, AutocompleteSelect):
                continue  # Unfold keeps Django's autocomplete widget and styles it in CSS
            assert type(widget).__module__.startswith("unfold."), (name, type(widget))


def test_blank_policy_fields_name_the_value_in_effect(dev, settings):
    page = dev.get(f"{SETTINGS}add/").context["adminform"].form
    default = settings.MEDIA_POLICY_DEFAULTS["max_images"]
    assert page.fields["max_images"].help_text == f"Blank: the server default ({default})."
    row = entity()
    form = dev.get(f"{ENTITIES}{row.pk}/change/").context["adminform"].form
    assert form.fields["max_images"].help_text == (
        f"Blank: the server default ({default}); the application sets none."
    )
    ApplicationSettings.objects.create(tenant_id="tenant-a", application_id="app-1", max_images=7)
    form = dev.get(f"{ENTITIES}{row.pk}/change/").context["adminform"].form
    assert form.fields["max_images"].help_text == "Blank: the application's value (7)."


# --- application settings -------------------------------------------------------------------


def settings_post(**values) -> dict:
    data = {
        "tenant_id": "tenant-a",
        "application_id": "app-1",
        "max_images": "",
        "max_videos": "",
        "max_image_bytes": "",
        "max_video_bytes": "",
        "moderation_mode": "",
        "max_storage_bytes": "",
    }
    data.update(values)
    return data


def test_adding_settings_writes_an_audit_row_and_stores_blanks_as_null(dev):
    page = dev.post(f"{SETTINGS}add/", settings_post(max_images="3"), follow=True)
    assert page.status_code == 200
    row = ApplicationSettings.objects.get(tenant_id="tenant-a", application_id="app-1")
    assert row.max_images == 3
    assert row.max_videos is None
    assert row.allowed_content_types is None
    assert row.moderation_mode is None
    log = AuditLog.objects.get(action="application_settings.updated")
    assert log.actor_id == "admin:root"


def test_an_all_blank_settings_add_creates_the_row_without_an_audit_row(dev):
    page = dev.post(f"{SETTINGS}add/", settings_post(), follow=True)
    row = ApplicationSettings.objects.get(tenant_id="tenant-a", application_id="app-1")
    assert row.max_images is None
    assert audit_actions() == []
    # Messages and History name the row by its scope, not "ApplicationSettings object (<id>)".
    assert history() == ["tenant-a / app-1"]
    assert any("tenant-a / app-1" in text for _, text in shown(page))


def test_content_types_are_normalised_and_none_means_inherit(dev):
    dev.post(
        f"{SETTINGS}add/",
        settings_post(allowed_content_types=["video/mp4", "image/png"]),
        follow=True,
    )
    row = ApplicationSettings.objects.get()
    assert row.allowed_content_types == ["image/png", "video/mp4"]


def test_an_existing_settings_pair_is_one_linked_error(dev):
    existing = ApplicationSettings.objects.create(tenant_id="tenant-a", application_id="app-1")
    page = dev.post(f"{SETTINGS}add/", settings_post(max_images="2"))
    assert page.status_code == 200
    found = errors(page)
    assert list(found) == ["application_id"]
    ((code, message),) = found["application_id"]
    assert code == "settings_exist"
    assert f"{SETTINGS}{existing.pk}/change/" in message
    assert ApplicationSettings.objects.get().max_images is None
    assert audit_actions() == []


def test_a_settings_form_opened_before_another_save_is_stale(dev):
    row = ApplicationSettings.objects.create(tenant_id="tenant-a", application_id="app-1")
    page = dev.get(f"{SETTINGS}{row.pk}/change/")
    data = form_data(page)
    # Another save lands between opening the page and saving it.
    dev.post(
        f"{SETTINGS}{row.pk}/change/",
        {**data, "moderation_mode": "auto_publish"},
        follow=True,
    )
    stale = dev.post(f"{SETTINGS}{row.pk}/change/", {**data, "moderation_mode": "pre_moderation"})
    assert errors(stale) == {
        "__all__": [
            (
                "stale_form",
                "This settings row changed since you opened it; reload the page to see the "
                "current values. Nothing was saved.",
            )
        ]
    }
    row.refresh_from_db()
    assert row.moderation_mode == "auto_publish"


def test_saving_unchanged_settings_writes_nothing(dev):
    row = ApplicationSettings.objects.create(
        tenant_id="tenant-a", application_id="app-1", max_images=2
    )
    data = form_data(dev.get(f"{SETTINGS}{row.pk}/change/"))
    assert dev.post(f"{SETTINGS}{row.pk}/change/", data).status_code == 302
    assert audit_actions() == []


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("max_images", "999999", "max_value"),
        ("max_image_bytes", "0", "min_value"),
        ("max_storage_bytes", str(2**53), "max_value"),
        ("tenant_id", "-bad", "invalid"),
        ("tenant_id", " tenant-a", "invalid"),
    ],
)
def test_settings_values_outside_the_api_rules_are_field_errors(dev, field, value, code):
    page = dev.post(f"{SETTINGS}add/", settings_post(**{field: value}))
    assert page.status_code == 200
    assert [c for c, _ in errors(page)[field]] == [code]
    assert not ApplicationSettings.objects.exists()


# --- entities -------------------------------------------------------------------------------


def entity_post(**values) -> dict:
    data = {
        "tenant_id": "tenant-a",
        "application_id": "app-1",
        "namespace_type": "",
        "namespace_id": "",
        "entity_type": "product",
        "external_id": "sku-42",
        "metadata": "",
        "max_images": "",
        "max_videos": "",
        "max_image_bytes": "",
        "max_video_bytes": "",
    }
    data.update(values)
    return data


def test_adding_an_entity_writes_entity_created(dev):
    page = dev.post(f"{ENTITIES}add/", entity_post(), follow=True)
    assert page.status_code == 200
    row = Entity.objects.get(external_id="sku-42")
    assert row.metadata == {}
    assert row.namespace_type is None
    assert audit_actions() == ["entity.created"]
    assert AuditLog.objects.get().actor_id == "admin:root"


def test_entity_identifiers_keep_their_spaces_but_the_type_is_trimmed(dev):
    dev.post(
        f"{ENTITIES}add/", entity_post(external_id=" sku 42 ", entity_type=" product "), follow=True
    )
    row = Entity.objects.get()
    assert row.external_id == " sku 42 "
    assert row.entity_type == "product"


def test_an_existing_entity_key_is_one_linked_error(dev):
    existing = entity("sku-42")
    page = dev.post(f"{ENTITIES}add/", entity_post())
    found = errors(page)
    assert list(found) == ["external_id"]
    ((code, message),) = found["external_id"]
    assert code == "entity_exists"
    assert message.startswith("An entity with this tenant, application, namespace, type and")
    assert f"{ENTITIES}{existing.pk}/change/" in message
    assert Entity.objects.count() == 1


@pytest.mark.parametrize(
    ("namespace_type", "namespace_id"),
    [("team", ""), ("", "a"), ("global", "a"), (" ", "a")],
)
def test_a_bad_namespace_pair_is_one_error(dev, namespace_type, namespace_id):
    page = dev.post(
        f"{ENTITIES}add/", entity_post(namespace_type=namespace_type, namespace_id=namespace_id)
    )
    found = errors(page)
    assert list(found) == ["namespace_type"]
    assert [code for code, _ in found["namespace_type"]] == ["invalid_namespace"]
    assert not Entity.objects.exists()


def test_a_tenant_id_outside_the_pattern_is_a_form_error(dev):
    page = dev.post(f"{ENTITIES}add/", entity_post(tenant_id="tenant a"))
    assert [code for code, _ in errors(page)["tenant_id"]] == ["invalid"]
    assert not Entity.objects.exists()


def test_an_entity_created_meanwhile_is_trapped(dev, monkeypatch):
    existing = entity("sku-42")
    monkeypatch.setattr(
        "octoreview.console.admin.get_or_create_entity", lambda **kwargs: (existing, False)
    )
    # The form finds no sku-43; the service then reports the row as not created by this call.
    page = dev.post(
        f"{ENTITIES}add/", entity_post(external_id="sku-43"), HTTP_X_REQUEST_ID=REQUEST_ID
    )
    assert page.status_code == 302
    assert page["Location"] == f"{ENTITIES}add/"
    page = dev.get(page["Location"])
    assert shown(page) == [
        (
            messages.ERROR,
            "Nothing was saved: Someone else created this entity a moment ago; find it in the "
            f"Entities list (entity_created_concurrently; request {REQUEST_ID}). Enter the "
            "values again.",
        )
    ]
    assert history() == []


def test_deactivating_and_reactivating_an_entity(dev):
    row = entity("sku-42")
    page = dev.post(
        ENTITIES,
        {"action": "deactivate_selected", "_selected_action": [str(row.pk)]},
        follow=True,
    )
    assert (messages.SUCCESS, "Deactivated 1 item(s).") in shown(page)
    row.refresh_from_db()
    assert not row.is_active
    data = form_data(dev.get(f"{ENTITIES}{row.pk}/change/"))
    dev.post(f"{ENTITIES}{row.pk}/change/", {**data, "is_active": "on"}, follow=True)
    data = form_data(dev.get(f"{ENTITIES}{row.pk}/change/"))
    dev.post(f"{ENTITIES}{row.pk}/change/", {**data, "metadata": '{"color": "red"}'}, follow=True)
    row.refresh_from_db()
    assert row.is_active
    assert row.metadata == {"color": "red"}
    assert audit_actions() == [
        "entity.created",
        "entity.deactivated",
        "entity.reactivated",
        "entity.updated",
    ]


def test_deactivating_over_the_limit_is_refused(dev):
    rows = [entity(f"sku-{i}") for i in range(101)]
    page = dev.post(
        ENTITIES,
        {"action": "deactivate_selected", "_selected_action": [str(r.pk) for r in rows]},
        follow=True,
    )
    assert (
        messages.ERROR,
        "Select at most 100 items to deactivate at once; this selection has 101.",
    ) in shown(page)
    assert Entity.objects.filter(is_active=True).count() == 101


def test_a_stale_entity_form_is_refused(dev):
    row = entity("sku-42")
    data = form_data(dev.get(f"{ENTITIES}{row.pk}/change/"))
    dev.post(f"{ENTITIES}{row.pk}/change/", {**data, "max_images": "2"}, follow=True)
    stale = dev.post(f"{ENTITIES}{row.pk}/change/", {**data, "max_images": "4"})
    assert [code for code, _ in errors(stale)["__all__"]] == ["stale_form"]
    row.refresh_from_db()
    assert row.max_images == 2


def test_entity_labels_tell_namespaces_apart():
    first = entity(scope=scope_from_values("team:a", "b"))
    second = entity(scope=scope_from_values("team", "a:b"))
    assert entity_label(first) != entity_label(second)
    assert entity_label(first) == 'tenant-a / app-1 / ns type="team:a" id="b" / product/sku-1'
    assert entity_label(entity()) == "tenant-a / app-1 / global / product/sku-1"


def test_html_in_a_refusal_renders_escaped(dev):
    existing = entity("<script>x</script>")
    page = dev.post(f"{ENTITIES}add/", entity_post(external_id="<script>x</script>"))
    html = page.content.decode()
    assert "<script>x</script>" not in html
    assert f"{ENTITIES}{existing.pk}/change/" in html


# --- reviews --------------------------------------------------------------------------------


def review_post(row, **values) -> dict:
    data = {
        "entity": str(row.pk),
        "author_id": "u1",
        "rating": "5",
        "title": "Lovely",
        "body": "",
        "metadata": "",
        "author_metadata": "",
        "source_ref": "",
    }
    data.update(values)
    return data


def pre_moderation(tenant_id="tenant-a", application_id="app-1") -> None:
    ApplicationSettings.objects.update_or_create(
        tenant_id=tenant_id,
        application_id=application_id,
        defaults={"moderation_mode": "pre_moderation"},
    )


def published(row=None, **values) -> Review:
    return create_review(row or entity(), NewReview(author_id="u1", rating=4, **values), ctx())


def event_types() -> list[str]:
    return list(
        OutboxEvent.objects.order_by("created_at", "id").values_list("event_type", flat=True)
    )


def test_adding_a_review_on_an_auto_publish_application_publishes_it(dev):
    row = entity()
    page = dev.post(f"{REVIEWS}add/", review_post(row), follow=True)
    assert page.status_code == 200
    review = Review.objects.get()
    assert review.status == ReviewStatus.PUBLISHED
    assert {"review.created", "review.published"} <= set(event_types())
    row.refresh_from_db()
    assert row.rating_count == 1
    call_command("recompute_ratings", "--check", stdout=io.StringIO())  # exits 1 on a mismatch
    assert history() == [f"review {review.pk}"]


def test_a_review_added_under_pre_moderation_waits(dev):
    row = entity()
    pre_moderation()
    page = dev.post(f"{REVIEWS}add/", review_post(row), follow=True)
    assert Review.objects.get().status == ReviewStatus.PENDING
    assert (messages.INFO, PENDING_ADDED) in shown(page)
    row.refresh_from_db()
    assert row.rating_count == 0


def test_a_second_review_by_the_same_author_is_one_linked_error(dev):
    existing = published()
    page = dev.post(f"{REVIEWS}add/", review_post(existing.entity, title="Second"))
    found = errors(page)
    assert list(found) == ["author_id"]
    ((code, message),) = found["author_id"]
    assert code == "review_exists"
    assert message.startswith("This author already has a review of this entity")
    assert f"{REVIEWS}{existing.pk}/change/" in message
    assert page.context["adminform"].form["title"].value() == "Second"
    assert Review.objects.count() == 1


def test_an_inactive_entity_is_a_form_error_on_add(dev):
    row = entity()
    Entity.objects.filter(pk=row.pk).update(is_active=False)
    page = dev.post(f"{REVIEWS}add/", review_post(row))
    assert [code for code, _ in errors(page)["entity"]] == ["entity_inactive"]
    assert not Review.objects.exists()


@pytest.mark.parametrize("rating", ["0", "6", ""])
def test_a_rating_outside_one_to_five_is_a_field_error(dev, rating):
    row = entity()
    page = dev.post(f"{REVIEWS}add/", review_post(row, rating=rating))
    assert page.status_code == 200
    assert "rating" in errors(page)
    review = published()
    data = form_data(dev.get(f"{REVIEWS}{review.pk}/change/"))
    page = dev.post(f"{REVIEWS}{review.pk}/change/", {**data, "rating": rating})
    assert page.status_code == 200
    assert "rating" in errors(page)
    review.refresh_from_db()
    assert review.rating == 4


def test_the_entity_picker_labels_same_key_entities_by_scope(dev):
    entity(tenant_id="tenant-a")
    entity(tenant_id="tenant-b")
    response = dev.get(
        "/admin/autocomplete/?app_label=reviews&model_name=review&field_name=entity&term=sku"
    )
    texts = sorted(item["text"] for item in response.json()["results"])
    assert texts == [
        "tenant-a / app-1 / global / product/sku-1",
        "tenant-b / app-1 / global / product/sku-1",
    ]


def test_the_plus_popup_adds_an_entity_and_selects_it_by_label(dev):
    page = dev.post(
        f"{ENTITIES}add/?_to_field=id&_popup=1",
        {**entity_post(), "_popup": "1", "_to_field": "id"},
    )
    row = Entity.objects.get()
    data = json.loads(page.context["popup_response_data"])
    assert data == {"value": str(row.pk), "obj": "tenant-a / app-1 / global / product/sku-42"}
    assert audit_actions() == ["entity.created"]


def test_a_refused_popup_add_reloads_as_a_popup(dev, monkeypatch):
    existing = entity("sku-1")
    monkeypatch.setattr(
        "octoreview.console.admin.get_or_create_entity", lambda **kwargs: (existing, False)
    )
    page = dev.post(
        f"{ENTITIES}add/?_to_field=id&_popup=1",
        {**entity_post(external_id="sku-9"), "_popup": "1", "_to_field": "id"},
    )
    assert page.status_code == 302
    assert page["Location"] == f"{ENTITIES}add/?_to_field=id&_popup=1"


def test_a_reshown_review_form_keeps_the_scoped_entity_label(dev):
    row = entity()
    page = dev.post(f"{REVIEWS}add/", review_post(row, rating="9"))
    assert "tenant-a / app-1 / global / product/sku-1" in page.content.decode()


def test_editing_a_published_review_under_pre_moderation_submits_a_revision(dev):
    review = published(title="Original")
    pre_moderation()
    data = form_data(dev.get(f"{REVIEWS}{review.pk}/change/"))
    page = dev.post(f"{REVIEWS}{review.pk}/change/", {**data, "title": "Edited"}, follow=True)
    review.refresh_from_db()
    assert review.title == "Original"
    assert ReviewRevision.objects.get(review=review).title == "Edited"
    ((level, text),) = shown(page)
    assert level == messages.INFO
    assert text.startswith("Saved. Waiting as a pending revision")
    assert ": title. The published text stays until the revision is approved" in text
    assert "Applied now" not in text
    assert "replaced" not in text
    # The change page shows the revision, read-only.
    html = dev.get(f"{REVIEWS}{review.pk}/change/").content.decode()
    assert "Rating 4; title: Edited" in html
    # A second content edit replaces it, and says so.
    data = form_data(dev.get(f"{REVIEWS}{review.pk}/change/"))
    page = dev.post(f"{REVIEWS}{review.pk}/change/", {**data, "body": "More"}, follow=True)
    ((_, text),) = shown(page)
    assert text.endswith("It replaced the earlier pending revision.")
    assert ReviewRevision.objects.filter(review=review).count() == 1


def test_a_mixed_edit_names_what_applied_and_what_waits(dev):
    review = published()
    pre_moderation()
    data = form_data(dev.get(f"{REVIEWS}{review.pk}/change/"))
    page = dev.post(
        f"{REVIEWS}{review.pk}/change/",
        {**data, "rating": "2", "metadata": '{"channel": "store"}'},
        follow=True,
    )
    ((_, text),) = shown(page)
    assert "Applied now: metadata." in text
    assert "(the application is in pre-moderation): rating." in text
    review.refresh_from_db()
    assert review.metadata == {"channel": "store"}
    assert review.rating == 4


def test_a_metadata_edit_beside_a_waiting_revision_says_nothing_of_it(dev):
    review = published()
    pre_moderation()
    data = form_data(dev.get(f"{REVIEWS}{review.pk}/change/"))
    dev.post(f"{REVIEWS}{review.pk}/change/", {**data, "title": "Edited"}, follow=True)
    data = form_data(dev.get(f"{REVIEWS}{review.pk}/change/"))
    page = dev.post(f"{REVIEWS}{review.pk}/change/", {**data, "metadata": '{"a": 1}'}, follow=True)
    ((level, text),) = shown(page)
    assert level == messages.SUCCESS
    assert "pending revision" not in text


@pytest.mark.parametrize("status", ["rejected", "hidden", "removed"])
def test_a_decided_review_has_no_editable_change_form(dev, status):
    review = published()
    Review.objects.filter(pk=review.pk).update(status=status)
    page = dev.get(f"{REVIEWS}{review.pk}/change/")
    assert page.status_code == 200
    assert page.context["has_change_permission"] is False


def test_editing_a_review_of_an_inactive_entity_is_a_form_error(dev):
    review = published()
    data = form_data(dev.get(f"{REVIEWS}{review.pk}/change/"))
    Entity.objects.filter(pk=review.entity_id).update(is_active=False)
    page = dev.post(f"{REVIEWS}{review.pk}/change/", {**data, "title": "Edited"})
    assert [code for code, _ in errors(page)["__all__"]] == ["entity_inactive"]
    assert page.context["adminform"].form["title"].value() == "Edited"
    review.refresh_from_db()
    assert review.title is None


def test_a_service_refusal_is_trapped_with_one_message(dev, monkeypatch, settings):
    review = published()
    data = form_data(dev.get(f"{REVIEWS}{review.pk}/change/"))
    before = (audit_actions(), event_types())

    def refuse(*args, **kwargs):
        raise transitions.invalid_transition("published", "<script>edit</script>")

    monkeypatch.setattr("octoreview.console.admin.update_review", refuse)
    page = dev.post(
        f"{REVIEWS}{review.pk}/change/",
        {**data, "title": "Edited"},
        HTTP_X_REQUEST_ID=REQUEST_ID,
    )
    assert page.status_code == 302
    page = dev.get(page["Location"])
    ((level, text),) = shown(page)
    assert level == messages.ERROR
    doc = f"{settings.ERROR_DOC_BASE_URL}#invalid_transition"
    assert text == (
        "Nothing was saved: A published review cannot &lt;script&gt;edit&lt;/script&gt;; use one "
        f'of the allowed actions (<a href="{doc}" class="underline">invalid_transition</a>; '
        f"request {REQUEST_ID}). Enter the values again."
    )
    assert "<script>edit" not in page.content.decode()
    assert (audit_actions(), event_types()) == before
    assert history() == []


def test_a_review_decided_after_its_page_opened_is_not_editable(dev):
    pre_moderation()
    review = published()
    assert review.status == ReviewStatus.PENDING
    data = form_data(dev.get(f"{REVIEWS}{review.pk}/change/"))
    transition_review(review.pk, "reject", ctx(), tenant_id=review.tenant_id)
    before = audit_actions()
    page = dev.post(f"{REVIEWS}{review.pk}/change/", {**data, "title": "Edited"})
    assert page.status_code == 200
    assert [code for code, _ in errors(page)["__all__"]] == ["review_not_editable"]
    assert page.context["adminform"].form["title"].value() == "Edited"
    assert audit_actions() == before


def test_a_stale_review_form_is_refused(dev):
    review = published()
    data = form_data(dev.get(f"{REVIEWS}{review.pk}/change/"))
    update_review(review.pk, {"title": "Elsewhere"}, ctx(), tenant_id=review.tenant_id)
    page = dev.post(f"{REVIEWS}{review.pk}/change/", {**data, "title": "Edited"})
    assert [code for code, _ in errors(page)["__all__"]] == ["stale_form"]
    review.refresh_from_db()
    assert review.title == "Elsewhere"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("metadata", {"source": "api"}),
        ("author_metadata", {"display_name": "Ana"}),
        ("is_verified_purchase", True),
    ],
)
def test_an_immediate_field_change_since_the_page_opened_makes_the_form_stale(dev, field, value):
    # These apply without a content version bump, so `version` alone would miss them and the
    # form's old values (Django compares against the row as it is now) would win.
    review = published()
    data = form_data(dev.get(f"{REVIEWS}{review.pk}/change/"))
    update_review(review.pk, {field: value}, ctx(), tenant_id=review.tenant_id)
    page = dev.post(f"{REVIEWS}{review.pk}/change/", {**data, "title": "Edited"})
    assert [code for code, _ in errors(page)["__all__"]] == ["stale_form"]
    review.refresh_from_db()
    assert (getattr(review, field), review.title) == (value, None)


def test_a_revision_submitted_since_the_page_opened_makes_the_form_stale(dev):
    review = published()
    pre_moderation()
    data = form_data(dev.get(f"{REVIEWS}{review.pk}/change/"))
    update_review(review.pk, {"body": "From the API"}, ctx(), tenant_id=review.tenant_id)
    revision = ReviewRevision.objects.get()
    page = dev.post(f"{REVIEWS}{review.pk}/change/", {**data, "title": "Edited"})
    assert [code for code, _ in errors(page)["__all__"]] == ["stale_form"]
    assert list(ReviewRevision.objects.values_list("id", "body")) == [(revision.id, "From the API")]


def test_the_stale_check_reloads_the_row_inside_its_own_tenant(dev):
    review = published()
    assert ReviewForm(instance=review).initial["opened_at"]
    review.tenant_id = "tenant-b"  # the same id, read as another tenant's
    assert ReviewForm(instance=review).initial["opened_at"] is None


def test_a_crlf_round_trip_changes_nothing(dev):
    review = published(title="a\nb", body="a\nb")
    before = (audit_actions(), event_types(), review.version)
    data = form_data(dev.get(f"{REVIEWS}{review.pk}/change/"))
    data.update(title="a\r\nb", body="a\r\nb")  # as a browser posts a textarea
    assert dev.post(f"{REVIEWS}{review.pk}/change/", data).status_code == 302
    review.refresh_from_db()
    assert (audit_actions(), event_types(), review.version) == before
    assert not ReviewRevision.objects.exists()


def test_history_names_a_review_by_id_and_keeps_no_title_after_erasure(dev):
    row = entity()
    dev.post(f"{REVIEWS}add/", review_post(row, title="Secret title"), follow=True)
    review = Review.objects.get()
    data = form_data(dev.get(f"{REVIEWS}{review.pk}/change/"))
    dev.post(f"{REVIEWS}{review.pk}/change/", {**data, "title": "Secret two"}, follow=True)
    assert history() == [f"review {review.pk}", f"review {review.pk}"]
    erase_author(tenant_id="tenant-a", application_id="app-1", author_id="u1", audit_context=ctx())
    for text in LogEntry.objects.values_list("object_repr", "change_message"):
        assert "Secret" not in " ".join(text)


# --- media ----------------------------------------------------------------------------------


@pytest.fixture
def key(make_key):
    return make_key({"application_id": "app-1", "namespace_wildcard": True, "scopes": SCOPES})


@pytest.fixture
def uploaded(api_client, headers, key):
    """A review with one real image in local storage."""

    review_id = api_create_review(api_client, headers, key)["id"]
    response = upload(api_client, headers, key, review_id)
    assert response.status_code == 200, response.json()
    return ReviewMedia.objects.get(pk=response.json()["data"]["id"])


def here(media) -> ReviewMedia:
    """A row stored under this server's location (make_media uses another)."""

    location, _ = StorageLocation.objects.get_or_create(
        id=conf.STORAGE_LOCATION_ID, defaults={"backend": "local"}
    )
    ReviewMedia.objects.filter(pk=media.pk).update(storage_location=location)
    media.refresh_from_db()
    return media


def delete(client, *rows, confirm=True, **extra):
    data = {"action": "delete_media_selected", "_selected_action": [str(m.pk) for m in rows]}
    if confirm:
        data["confirm"] = "yes"
    return client.post(MEDIA, data, follow=extra.pop("follow", confirm), **extra)


def fail_storage(monkeypatch):
    def refuse(key):
        raise files.StorageError("down")

    monkeypatch.setattr(files, "delete", refuse)


def test_deleting_media_confirms_first(dev, uploaded):
    page = delete(dev, uploaded, confirm=False)
    html = page.content.decode()
    assert page.status_code == 200
    assert "Delete these files" in html
    assert (
        "These files are removed from storage; each row stays as deleted for audit. This cannot "
        "be undone."
    ) in html
    assert "Delete files 1 item(s)" in " ".join(html.split())
    assert f"stored under location {conf.STORAGE_LOCATION_ID}" in html
    uploaded.refresh_from_db()
    assert uploaded.status == MediaStatus.READY


def test_deleting_media_removes_the_object_and_keeps_the_row(dev, uploaded):
    assert path_of(uploaded.storage_key).exists()
    page = delete(dev, uploaded)
    assert shown(page) == [(messages.SUCCESS, "Deleted 1 item(s).")]
    uploaded.refresh_from_db()
    assert uploaded.status == MediaStatus.DELETED
    assert not path_of(uploaded.storage_key).exists()


def test_deleting_over_the_limit_is_refused(dev):
    review = make_review()
    rows = [make_media(review) for _ in range(101)]
    page = delete(dev, *rows, confirm=False, follow=True)
    assert (
        messages.ERROR,
        "Select at most 100 items to delete at once; this selection has 101.",
    ) in shown(page)


def test_a_failed_storage_delete_says_how_to_finish_it(dev, uploaded, monkeypatch, caplog):
    fail_storage(monkeypatch)
    with caplog.at_level(logging.WARNING, logger="octoreview.console"):
        page = delete(dev, uploaded, HTTP_X_REQUEST_ID=REQUEST_ID)
    uploaded.refresh_from_db()
    assert uploaded.status == MediaStatus.DELETING
    ((level, text),) = shown(page)
    assert level == messages.WARNING
    assert text.startswith("1 item(s) are still deleting: the local storage backend")
    assert f"request {REQUEST_ID}" in text
    assert "Selecting them again does not retry." in text
    assert "make cleanup-media" in text
    assert "'Admin console'" in text
    (record,) = [r for r in caplog.records if r.getMessage() == "console.media_delete_incomplete"]
    assert record.request_id == REQUEST_ID
    assert record.event["still_deleting"] == [str(uploaded.pk)]
    # Once storage is back, cleanup_media finishes it and the bytes stop counting.
    monkeypatch.undo()
    usage = storage_usage("tenant-a", "app-1", now=timezone.now())
    assert usage["stored_bytes"] == uploaded.size_bytes
    call_command("cleanup_media", stdout=io.StringIO())
    uploaded.refresh_from_db()
    assert uploaded.status == MediaStatus.DELETED
    assert storage_usage("tenant-a", "app-1", now=timezone.now())["stored_bytes"] == 0


def test_after_the_first_failure_no_other_row_is_attempted(dev, monkeypatch):
    review = make_review()
    first, second = here(make_media(review)), here(make_media(review))
    fail_storage(monkeypatch)
    page = delete(dev, first, second)
    statuses = dict(ReviewMedia.objects.values_list("pk", "status"))
    attempted = [pk for pk, status in statuses.items() if status == MediaStatus.DELETING]
    assert len(attempted) == 1
    assert MediaStatus.READY in statuses.values()
    found = shown(page)
    assert (messages.WARNING, "1 item(s) were not attempted after the first failure.") in found
    assert any(text.startswith("1 item(s) are still deleting") for _, text in found)


def test_media_delete_outcomes_are_counted_apart(dev):
    review = make_review()
    gone = here(make_media(review, status=MediaStatus.DELETED))
    earlier = here(make_media(review, status=MediaStatus.DELETING))
    invalid = here(make_media(review, status=MediaStatus.INVALID))
    elsewhere = make_media(review)
    page = delete(dev, gone, earlier, invalid, elsewhere)
    found = shown(page)
    assert (messages.SUCCESS, "Deleted 1 item(s).") in found  # the invalid row without a key
    assert (messages.INFO, "1 item(s) were already deleted.") in found
    assert (
        messages.INFO,
        "1 item(s) were already deleting from an earlier attempt; cleanup_media retries them.",
    ) in found
    assert (
        messages.WARNING,
        f"1 item(s) are stored under location test-location, not "
        f"{conf.STORAGE_LOCATION_ID}; not attempted.",
    ) in found
    elsewhere.refresh_from_db()
    assert elsewhere.status == MediaStatus.READY


def test_an_already_deleted_row_alone_never_reads_deleted_zero(dev):
    gone = here(make_media(make_review(), status=MediaStatus.DELETED))
    found = shown(delete(dev, gone))
    assert found == [(messages.INFO, "1 item(s) were already deleted.")]


# --- service keys ---------------------------------------------------------------------------


def key_form(client) -> dict:
    """The add form as a browser posts it back: the demo scope and the token the page issued."""

    return {**form_data(client.get(f"{KEYS}add/")), "name": "sdk-test", "scopes": ["entities:read"]}


def add_key(client, **values):
    data = {**key_form(client), **values}
    return client.post(f"{KEYS}add/", data), data


def revoke(client, *rows, confirm=True):
    data = {"action": "revoke_selected", "_selected_action": [str(row.pk) for row in rows]}
    if confirm:
        data["confirm"] = "yes"
    return client.post(KEYS, data, follow=confirm)


def answers(api_client, headers, token, tenant="demo") -> int:
    return api_client.get(
        "/api/v1/entities?application_id=storefront", **headers(token, tenant=tenant)
    ).status_code


def test_adding_a_key_shows_it_once_with_its_env_lines(dev, settings, api_client, headers):
    settings.PUBLIC_BASE_URL = ""
    response, data = add_key(dev, scopes=["entities:read", "media:write"])
    assert response.status_code == 200
    assert "no-store" in response["Cache-Control"].split(", ")
    client = ServiceClient.objects.get()
    token = response.context["key"]
    assert token.startswith(f"ocr_{client.key_prefix}_")
    page = response.content.decode()
    assert "Copy this key now; it is not shown again." in page
    assert "tenant demo, application storefront, global rows only; scopes entities:read, " in page
    assert (
        f"OCTOREVIEW_BASE_URL=http://testserver\nOCTOREVIEW_API_KEY={token}\n"
        "OCTOREVIEW_TENANT_ID=demo\nOCTOREVIEW_APPLICATION_ID=storefront"
    ) in page
    assert client.hashed_key not in page
    assert "hashed_key" not in page
    grant = client.grants.get()
    assert (grant.tenant_id, grant.application_id, grant.scopes) == (
        "demo",
        "storefront",
        ["entities:read", "media:write"],
    )
    assert client.metadata == {"console_form_token": data["form_token"]}
    assert answers(api_client, headers, token) == 200
    # History records the add; like the commands, no octoreview audit row. The key lives on the
    # response only: not in the session, not in a message.
    assert change_messages(client) == ["Added."]
    assert audit_actions() == []
    assert token not in str(dict(dev.session.items()))
    assert shown(dev.get(KEYS)) == []


def change_messages(row) -> list[str]:
    return [
        entry.get_change_message()
        for entry in LogEntry.objects.filter(object_id=str(row.pk)).order_by("action_time", "id")
    ]


def test_a_tenant_wide_key_names_no_application_and_its_page_stays_read_only(dev):
    response, _ = add_key(dev, application_id="", namespace_wildcard="on")
    page = response.content.decode()
    assert "tenant demo, application every application, every namespace;" in page
    assert "OCTOREVIEW_APPLICATION_ID" not in page
    client = ServiceClient.objects.get()
    view = dev.get(f"{KEYS}{client.pk}/change/")
    assert view.status_code == 200
    assert view.context["has_change_permission"] is False
    assert view.context["dev_crud_note"] is False
    assert client.hashed_key not in view.content.decode()
    assert "hashed_key" not in view.content.decode()


@pytest.mark.parametrize(
    ("values", "field", "code"),
    [
        (
            {"namespace_wildcard": "on", "namespace_type": "team", "namespace_id": "a"},
            "namespace_wildcard",
            "invalid_namespace",
        ),
        ({"namespace_type": "team"}, "namespace_id", "invalid_namespace"),
        ({"namespace_id": "a"}, "namespace_type", "invalid_namespace"),
        (
            {"application_id": "", "namespace_type": "team", "namespace_id": "a"},
            "application_id",
            "invalid_namespace",
        ),
        ({"scopes": []}, "scopes", "required"),
        ({"tenant_id": "bad tenant"}, "tenant_id", "invalid"),
        ({"application_id": "bad app"}, "application_id", "invalid"),
        (
            {"expires_at_0": "2000-01-01", "expires_at_1": "00:00:00"},
            "expires_at",
            "expiry_in_past",
        ),
    ],
)
def test_a_grant_outside_the_rules_is_a_field_error(dev, values, field, code):
    response, _ = add_key(dev, **values)
    assert response.status_code == 200
    assert [c for c, _ in errors(response)[field]] == [code]
    assert not ServiceClient.objects.exists()


def test_the_key_form_says_what_it_is_and_opens_on_the_demo_scope(dev):
    page = dev.get(f"{KEYS}add/")
    text = page.content.decode()
    assert KEY_NOTE in text
    assert "A console key carries one grant, as a manage.py create_service_token key does" in text
    form = page.context["adminform"].form
    assert (form.initial["tenant_id"], form.initial["application_id"]) == ("demo", "storefront")
    assert uuid.UUID(form.initial["form_token"])
    # Every save answers with the key page, so only Save is offered.
    assert (page.context["show_save_and_add_another"], page.context["show_save_and_continue"]) == (
        False,
        False,
    )
    assert "hashed_key" not in form.fields and "key_prefix" not in form.fields


def test_two_add_forms_opened_in_turn_both_mint_a_key(dev):
    first = key_form(dev)
    second = key_form(dev)
    assert first["form_token"] != second["form_token"]
    assert dev.post(f"{KEYS}add/", {**first, "name": "one"}).status_code == 200
    assert dev.post(f"{KEYS}add/", {**second, "name": "two"}).status_code == 200
    assert sorted(ServiceClient.objects.values_list("name", flat=True)) == ["one", "two"]


def test_a_resubmitted_form_names_the_key_it_made_and_mints_no_second(dev):
    response, data = add_key(dev)
    client = ServiceClient.objects.get()
    again = dev.post(f"{KEYS}add/", data)
    assert again.status_code == 200
    ((code, message),) = errors(again)["__all__"]
    assert code == "form_already_submitted"
    assert (
        f"This form was already submitted and created key {client.key_prefix} (sdk-test). If "
        f"you did not copy it, revoke {client.key_prefix} under Service clients and add a new key."
    ) in message
    assert f"{KEYS}{client.pk}/change/" in message
    assert ServiceClient.objects.count() == 1


def test_a_second_send_racing_the_first_is_refused_at_the_mint(dev, monkeypatch):
    # Two sends of one form at the same moment both pass the form's token check before either
    # commits. Here the first is committed and the second skips that check, as it would have run
    # before the first commit: the mint looks again, under the user's row lock.
    response, data = add_key(dev)
    client = ServiceClient.objects.get()
    monkeypatch.setattr(ServiceClientForm, "_check_token", lambda self, token: None)
    second = dev.post(f"{KEYS}add/", data, follow=True, HTTP_X_REQUEST_ID=REQUEST_ID)
    assert shown(second) == [
        (
            messages.ERROR,
            f"Nothing was saved: This form was already submitted and created key "
            f"{client.key_prefix} (sdk-test). If you did not copy it, revoke "
            f"{client.key_prefix} under Service clients and add a new key "
            f"(form_already_submitted; request {REQUEST_ID}). Enter the values again.",
        )
    ]
    assert ServiceClient.objects.count() == 1


def test_a_form_reshown_for_a_missing_scope_then_corrected_mints_one_key(dev):
    data = {**key_form(dev), "scopes": []}
    reshown = dev.post(f"{KEYS}add/", data)
    assert [code for code, _ in errors(reshown)["scopes"]] == ["required"]
    assert reshown.context["adminform"].form["form_token"].value() == data["form_token"]
    assert dev.post(f"{KEYS}add/", {**data, "scopes": ["entities:read"]}).status_code == 200
    assert ServiceClient.objects.count() == 1


def test_a_form_without_its_token_mints_nothing(dev):
    response, _ = add_key(dev, form_token="")
    assert [code for code, _ in errors(response)["__all__"]] == ["form_token_missing"]
    assert not ServiceClient.objects.exists()


def test_a_key_page_that_fails_to_render_mints_nothing(dev, monkeypatch, caplog):
    data = key_form(dev)
    secret = "ocr_0badc0de_" + "s" * 43
    monkeypatch.setattr(key_services, "generate_service_token", lambda: (secret, "0badc0de"))

    def broken(self, context):
        raise RuntimeError("the page broke")

    with monkeypatch.context() as patch:
        patch.setattr(URLNode, "render", broken)
        with caplog.at_level(logging.ERROR, logger="octoreview.console"):
            response = dev.post(f"{KEYS}add/", data, HTTP_X_REQUEST_ID=REQUEST_ID)
    assert response.status_code == 500
    assert "no-store" in response["Cache-Control"].split(", ")
    body = response.content.decode()
    assert (
        f"The key page failed; this request created no key (request {REQUEST_ID}). If the form "
        "was sent twice, the other send may have created one: check"
    ) in body
    assert secret not in body
    assert not ServiceClient.objects.exists()
    assert not ServiceClientGrant.objects.exists()
    (record,) = [r for r in caplog.records if r.getMessage() == "console.service_key_page_failed"]
    assert record.request_id == REQUEST_ID
    assert secret not in caplog.text
    # The rolled-back mint left the token unused: the same form, sent again, mints one key.
    assert dev.post(f"{KEYS}add/", data).status_code == 200
    assert ServiceClient.objects.count() == 1


def test_revoking_keys_confirms_first_then_the_key_answers_401(dev, make_key, api_client, headers):
    token = make_key(
        {"tenant_id": "demo", "application_id": "storefront", "scopes": ["entities:read"]},
        {"tenant_id": "demo", "application_id": "storefront-queue", "scopes": ["media:write"]},
        name="two-grants",
    )
    make_key(
        {"tenant_id": "demo", "scopes": ["entities:read"]},
        name="seeded",
        metadata={"demo_seed": True},
    )
    make_key({"tenant_id": "demo", "scopes": ["entities:read"]}, name="old")
    two, seeded, old = (ServiceClient.objects.get(name=n) for n in ("two-grants", "seeded", "old"))
    revoke_service_client(old.key_prefix)
    page = revoke(dev, two, seeded, old, confirm=False)
    text = page.content.decode()
    assert "Revoke these keys" in text
    assert "These keys stop working at once (401). This cannot be undone." in text
    assert "Revoke keys 3 item(s)" in text
    assert "tenant demo, application storefront, global rows only; scopes entities:read" in text
    assert "tenant demo, application storefront-queue, global rows only; scopes media:write" in text
    assert DEMO_KEY_MARK in text
    assert "already revoked" in text
    assert answers(api_client, headers, token) == 200
    done = revoke(dev, two, seeded, old)
    assert shown(done) == [
        (messages.SUCCESS, "Revoked 2 key(s)."),
        (messages.INFO, "1 key(s) were already revoked."),
    ]
    assert answers(api_client, headers, token) == 401
    assert list(ServiceClient.objects.filter(is_active=True)) == []
    assert change_messages(two) == ["Revoked from the development console"]
    assert change_messages(old) == []
    assert audit_actions() == []


def test_revoking_over_the_limit_is_refused(dev):
    for n in range(101):
        create_service_client_token(
            name=f"k{n}", grants=[{"tenant_id": "demo", "scopes": ["entities:read"]}]
        )
    response = dev.post(
        KEYS,
        {
            "action": "revoke_selected",
            "select_across": "1",
            "index": "0",
            "_selected_action": [str(ServiceClient.objects.first().pk)],
        },
        follow=True,
    )
    assert shown(response) == [
        (messages.ERROR, "Select at most 100 items to revoke at once; this selection has 101.")
    ]
    assert ServiceClient.objects.filter(is_active=True).count() == 101
