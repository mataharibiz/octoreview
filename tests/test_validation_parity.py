"""The console's forms accept and refuse what the API does (docs/operations.md "Admin console").

Each case runs one input through the API serializer (and, for tenant, application and namespace,
the auth layer's rules, which run before any serializer) and through the console form, and
expects the same verdict. A blank console field stands for the API's omitted value or null: a
browser form cannot send "absent".

Service keys have no API: their grant rules come from `manage.py create_service_token`, and one
case table runs each grant through that command and the console's key form.

The enumerations below fail when the API gains a field, or a model a constraint or validator,
that the console forms do not account for.
"""

from __future__ import annotations

import io
import json
import uuid

import pytest
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models import CheckConstraint, UniqueConstraint

from octoreview.api.entities import (
    EntityPatchSerializer,
    EntityUpsertSerializer,
    SettingsSerializer,
)
from octoreview.api.reviews import ReviewCreateSerializer, ReviewPatchSerializer
from octoreview.console.forms import (
    ApplicationSettingsForm,
    EntityForm,
    ReviewForm,
    ServiceClientForm,
)
from octoreview.core.audit_context import AuditContext
from octoreview.core.errors import InvalidNamespaceError
from octoreview.core.models import NAMESPACE_FIELD_MAX_LENGTH
from octoreview.core.namespaces import GLOBAL_SCOPE, scope_from_values
from octoreview.core.validators import JSON_MAX_BYTES, scope_id_error
from octoreview.entities.models import ApplicationSettings, Entity
from octoreview.entities.policy import MAX_STORAGE_BYTES
from octoreview.entities.services import get_or_create_entity
from octoreview.lifecycle.services import NewReview, create_review
from octoreview.reviews.models import Review
from octoreview.service_auth.models import ServiceClient, ServiceClientGrant

pytestmark = pytest.mark.django_db

CEILING = settings.MEDIA_POLICY_CEILINGS
DEEP = {"a": {"b": {"c": {"d": {"e": {"f": 1}}}}}}  # six levels; five is the limit
LARGE = {"k": "x" * JSON_MAX_BYTES}


def blank(value):
    """The console's spelling of an API value: None is a blank field, JSON is typed as text."""

    if value is None:
        return ""
    if isinstance(value, dict | list):
        return json.dumps(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return value


def api_accepts(serializer_class, data: dict) -> bool:
    return serializer_class(data=data).is_valid()


# --- application settings ---------------------------------------------------------------------

SETTINGS_NULLS = {
    "max_images": None,
    "max_videos": None,
    "max_image_bytes": None,
    "max_video_bytes": None,
    "allowed_content_types": None,
    "moderation_mode": None,
    "max_storage_bytes": None,
}


def settings_form(**values) -> ApplicationSettingsForm:
    data = {"tenant_id": "tenant-a", "application_id": "app-1"}
    for name, value in {**SETTINGS_NULLS, **values}.items():
        if name == "allowed_content_types":
            data[name] = value or []
        else:
            data[name] = blank(value)
    return ApplicationSettingsForm(data=data)


@pytest.mark.parametrize(
    ("field", "value", "accepted"),
    [
        ("max_storage_bytes", MAX_STORAGE_BYTES, True),
        ("max_storage_bytes", MAX_STORAGE_BYTES + 1, False),
        ("max_storage_bytes", 0, True),
        ("max_storage_bytes", -1, False),
        ("max_image_bytes", 1, True),
        ("max_image_bytes", 0, False),
        ("max_video_bytes", 0, False),
        ("max_image_bytes", CEILING["max_image_bytes"], True),
        ("max_image_bytes", CEILING["max_image_bytes"] + 1, False),
        ("max_images", 0, True),
        ("max_images", -1, False),
        ("max_images", CEILING["max_images"], True),
        ("max_images", CEILING["max_images"] + 1, False),
        ("max_videos", CEILING["max_videos"] + 1, False),
        ("allowed_content_types", ["image/png", "video/mp4"], True),
        ("allowed_content_types", ["text/plain"], False),
        ("allowed_content_types", None, True),  # inherit: the API's null, no box checked
        ("moderation_mode", "pre_moderation", True),
        ("moderation_mode", "auto_publish", True),
        ("moderation_mode", "bogus", False),
        ("moderation_mode", None, True),
    ],
)
def test_settings_parity(field, value, accepted):
    api = api_accepts(SettingsSerializer, {**SETTINGS_NULLS, field: value})
    console = settings_form(**{field: value}).is_valid()
    assert (api, console) == (accepted, accepted)


def test_settings_store_content_types_alike():
    values = ["video/mp4", "image/png", "video/mp4"]
    serializer = SettingsSerializer(data={**SETTINGS_NULLS, "allowed_content_types": values})
    assert serializer.is_valid()
    form = settings_form(allowed_content_types=values)
    assert form.is_valid()
    assert (
        serializer.validated_data["allowed_content_types"]
        == form.cleaned_data["allowed_content_types"]
        == ["image/png", "video/mp4"]
    )


# --- scope ids and namespaces: the auth layer's rules, run before any serializer ---------------


@pytest.mark.parametrize(
    ("value", "accepted"),
    [
        ("tenant-a", True),
        ("T.1_x-y", True),
        ("a" * 100, True),
        ("a" * 101, False),
        ("-tenant", False),
        ("tenant a", False),
        (" tenant-a", False),
        ("tenant-a ", False),
    ],
)
@pytest.mark.parametrize("field", ["tenant_id", "application_id"])
def test_scope_id_parity(field, value, accepted):
    api = scope_id_error(value) is None
    entity = entity_form(**{field: value}).is_valid()
    app_settings = ApplicationSettingsForm(data={**settings_form().data, field: value}).is_valid()
    assert (api, entity, app_settings) == (accepted, accepted, accepted)


def api_namespace_accepts(namespace_type, namespace_id) -> bool:
    try:
        scope_from_values(namespace_type, namespace_id)
    except InvalidNamespaceError:
        return False
    return True


@pytest.mark.parametrize(
    ("namespace_type", "namespace_id", "accepted"),
    [
        (None, None, True),  # global: both headers absent, both fields blank
        ("team", "a", True),
        ("team:a", "b", True),
        (" team ", "a", True),  # never trimmed, either side
        ("team", None, False),
        (None, "a", False),
        (" ", "a", False),
        ("team", " ", False),
        ("global", "a", False),
        ("t" * 100, "a", True),
        ("t" * 101, "a", False),
    ],
)
def test_namespace_parity(namespace_type, namespace_id, accepted):
    api = api_namespace_accepts(namespace_type, namespace_id)
    form = entity_form(namespace_type=namespace_type, namespace_id=namespace_id)
    assert (api, form.is_valid()) == (accepted, accepted)
    if accepted:
        assert form.cleaned_data["namespace_type"] == namespace_type
        assert form.cleaned_data["namespace_id"] == namespace_id


# --- entities -----------------------------------------------------------------------------------


def entity_form(**values) -> EntityForm:
    data = {
        "tenant_id": "tenant-a",
        "application_id": "app-1",
        "namespace_type": None,
        "namespace_id": None,
        "entity_type": "product",
        "external_id": "sku-1",
        "metadata": None,
        "max_images": None,
        "max_videos": None,
        "max_image_bytes": None,
        "max_video_bytes": None,
        **values,
    }
    return EntityForm(data={name: blank(value) for name, value in data.items()})


ENTITY_CASES = [
    ("entity_type", "product", True),
    ("entity_type", " product ", True),  # trimmed on both sides before the pattern
    ("entity_type", "Product", False),
    ("entity_type", "pro duct", False),
    ("entity_type", "p" * 100, True),
    ("entity_type", "p" * 101, False),
    ("external_id", " sku 1 ", True),  # kept as typed on both sides
    ("external_id", "x" * 255, True),
    ("external_id", "x" * 256, False),
    ("external_id", "a\x00b", False),
    ("external_id", "a\tb", False),
    ("metadata", {"color": "red"}, True),
    ("metadata", DEEP, False),
    ("metadata", LARGE, False),
    ("metadata", [1, 2], False),
    ("max_image_bytes", 0, False),
    ("max_image_bytes", CEILING["max_image_bytes"] + 1, False),
    ("max_images", -1, False),
    ("max_images", CEILING["max_images"], True),
]


@pytest.mark.parametrize(("field", "value", "accepted"), ENTITY_CASES)
def test_entity_create_parity(field, value, accepted):
    data = {"application_id": "app-1", "entity_type": "product", "external_id": "sku-1"}
    api = api_accepts(EntityUpsertSerializer, {**data, field: value})
    form = entity_form(**{field: value})
    assert (api, form.is_valid()) == (accepted, accepted), form.errors
    if accepted and field in ("entity_type", "external_id"):
        serializer = EntityUpsertSerializer(data={**data, field: value})
        serializer.is_valid()
        assert form.cleaned_data[field] == serializer.validated_data[field]


def test_a_blank_entity_field_is_the_apis_omitted_one():
    form = entity_form()
    assert form.is_valid(), form.errors
    assert form.cleaned_data["metadata"] == {}  # the API's default for an omitted object
    assert all(form.cleaned_data[name] is None for name in CEILING)
    assert api_accepts(
        EntityUpsertSerializer,
        {"application_id": "app-1", "entity_type": "product", "external_id": "sku-1"},
    )


@pytest.mark.parametrize(
    ("field", "value", "accepted"),
    [case for case in ENTITY_CASES if case[0] not in ("entity_type", "external_id")],
)
def test_entity_change_parity(field, value, accepted):
    row = entity()
    api = api_accepts(EntityPatchSerializer, {field: value})
    data = {
        "metadata": "",
        "max_images": "",
        "max_videos": "",
        "max_image_bytes": "",
        "max_video_bytes": "",
        "is_active": "on",
        "opened_at": str(row.updated_at),
        field: blank(value),
    }
    form = change_form(EntityForm, row, ("metadata", *CEILING, "is_active"), data)
    assert (api, form.is_valid()) == (accepted, accepted), form.errors


# --- reviews ------------------------------------------------------------------------------------


def entity() -> Entity:
    row, _ = get_or_create_entity(
        tenant_id="tenant-a",
        application_id="app-1",
        scope_context=GLOBAL_SCOPE,
        entity_type="product",
        external_id="sku-1",
        audit_context=AuditContext(actor_id="test", request_id=None, operation_id=uuid.uuid4()),
    )
    return row


def review_form(row: Entity, **values) -> ReviewForm:
    data = {
        "entity": str(row.pk),
        "author_id": "u1",
        "rating": 4,
        "title": None,
        "body": None,
        "metadata": None,
        "author_metadata": None,
        "source_ref": None,
        **values,
    }
    return ReviewForm(data={name: blank(value) for name, value in data.items()})


def change_form(form_class, instance, fields, data):
    """The change form as the admin builds it: only the editable fields, plus the marker."""

    class Form(form_class):
        class Meta(form_class.Meta):
            pass

    Form._meta.fields = fields
    for name in list(Form.base_fields):
        if name not in fields and name != "opened_at":
            del Form.base_fields[name]
    return Form(data=data, instance=instance)


REVIEW_CASES = [
    ("rating", 1, True),
    ("rating", 5, True),
    ("rating", 0, False),
    ("rating", 6, False),
    ("title", "a\nb\tc", True),
    ("title", "t" * 200, True),
    ("title", "t" * 201, False),
    ("title", "a\x00b", False),
    ("title", "a\x1bb", False),
    ("title", " spaced ", True),
    ("body", "b" * 10_000, True),
    ("body", "b" * 10_001, False),
    ("body", "a\x07b", False),
    ("metadata", {"channel": "store"}, True),
    ("metadata", DEEP, False),
    ("metadata", LARGE, False),
    ("metadata", "text", False),
    ("author_metadata", {"avatar_url": "https://cdn.example/a.png"}, True),
    ("author_metadata", {"avatar_url": "http://cdn.example/a.png"}, False),
    ("author_metadata", {"avatar_url": 7}, False),
    ("author_metadata", DEEP, False),
]


@pytest.mark.parametrize(("field", "value", "accepted"), REVIEW_CASES)
def test_review_create_parity(field, value, accepted):
    row = entity()
    base = {"entity_id": str(row.pk), "application_id": "app-1", "author_id": "u1", "rating": 4}
    api = api_accepts(ReviewCreateSerializer, {**base, field: value})
    form = review_form(row, **{field: value})
    assert (api, form.is_valid()) == (accepted, accepted), form.errors


@pytest.mark.parametrize(
    ("field", "value", "accepted"),
    [
        ("author_id", " u1 ", True),
        ("author_id", "u" * 255, True),
        ("author_id", "u" * 256, False),
        ("author_id", None, False),
        ("source_ref", " order-1 ", True),
        ("source_ref", "o" * 255, True),
        ("source_ref", "o" * 256, False),
    ],
)
def test_review_identifier_parity(field, value, accepted):
    row = entity()
    base = {"entity_id": str(row.pk), "application_id": "app-1", "author_id": "u1", "rating": 4}
    payload = {**base, field: value}
    if value is None:
        payload.pop(field)
    serializer = ReviewCreateSerializer(data=payload)
    form = review_form(row, **{field: value})
    assert (serializer.is_valid(), form.is_valid()) == (accepted, accepted), form.errors
    if accepted:
        assert form.cleaned_data[field] == serializer.validated_data[field]  # untrimmed


def test_blank_review_fields_are_the_apis_omitted_ones():
    row = entity()
    form = review_form(row)
    assert form.is_valid(), form.errors
    serializer = ReviewCreateSerializer(
        data={"entity_id": str(row.pk), "application_id": "app-1", "author_id": "u1", "rating": 4}
    )
    assert serializer.is_valid()
    # The service stores an omitted title, body and source_ref as None, an omitted object as {}.
    assert [form.cleaned_data[name] for name in ("title", "body", "source_ref")] == [None] * 3
    assert form.cleaned_data["metadata"] == form.cleaned_data["author_metadata"] == {}
    for name in ("title", "body", "source_ref", "metadata", "author_metadata"):
        assert name not in serializer.validated_data


@pytest.mark.parametrize(
    ("field", "value", "accepted"),
    [case for case in REVIEW_CASES if case[0] in ("rating", "title", "metadata")],
)
def test_review_change_parity(field, value, accepted):
    review = create_review(
        entity(),
        NewReview(author_id="u1", rating=4),
        AuditContext(actor_id="test", request_id=None, operation_id=uuid.uuid4()),
    )
    api = api_accepts(ReviewPatchSerializer, {field: value})
    fields = ("rating", "title", "body", "metadata", "author_metadata", "is_verified_purchase")
    data = {
        "rating": "4",
        "title": "",
        "body": "",
        "metadata": "",
        "author_metadata": "",
        "opened_at": ReviewForm(instance=review).initial["opened_at"],
        field: blank(value),
    }
    form = change_form(ReviewForm, review, fields, data)
    assert (api, form.is_valid()) == (accepted, accepted), form.errors


# --- enumerations -------------------------------------------------------------------------------

# Serializer fields the console form does not carry, each with its reason.
NOT_IN_THE_FORM = {
    ReviewCreateSerializer: {
        "application_id": "the console picks the entity row, which carries its application",
        "entity_id": "the console's entity picker",
        "entity_type": "the entity row's key; add the entity first",
        "external_id": "the entity row's key; add the entity first",
    },
}
FORMS = [
    (SettingsSerializer, ApplicationSettingsForm),
    (EntityUpsertSerializer, EntityForm),
    (EntityPatchSerializer, EntityForm),
    (ReviewCreateSerializer, ReviewForm),
    (ReviewPatchSerializer, ReviewForm),
]


@pytest.mark.parametrize(("serializer_class", "form_class"), FORMS)
def test_every_api_field_is_handled_or_excluded(serializer_class, form_class):
    excluded = NOT_IN_THE_FORM.get(serializer_class, {})
    for name in serializer_class().fields:
        assert name in form_class.base_fields or name in excluded, (
            f"{serializer_class.__name__}.{name} is not in {form_class.__name__}: handle it in "
            "the form (with the serializer's rule), or list it in NOT_IN_THE_FORM with a reason."
        )


# Every constraint of a model a console form writes, and where the console meets it.
CONSTRAINTS = {
    "uniq_application_settings": "ApplicationSettingsForm.clean: settings_exist",
    "entities_entity_namespace_scope": "EntityForm.clean: scope_from_values, invalid_namespace",
    "uniq_entity_global": "EntityForm.clean: entity_exists; entity_created_concurrently trap",
    "uniq_entity_namespaced": "EntityForm.clean: entity_exists; entity_created_concurrently trap",
    "reviews_review_namespace_scope": "create_review copies the entity's namespace",
    "review_rating_1_5": "ReviewForm.clean_rating: rating_range",
    "uniq_review_author": "ReviewForm._clean_add: review_exists; create_review's review_exists",
    "uniq_review_author_source": "ReviewForm._clean_add: review_exists; create_review's too",
    "service_auth_serviceclientgrant_namespace_scope": (
        "ServiceClientForm._check_namespace, then the grant's full_clean"
    ),
    "svc_grant_wildcard_null_ns": "ServiceClientForm._check_namespace: invalid_namespace",
    # A console key's client is new and carries one grant, so no two grants can collide.
    "uniq_service_app_global_grant": "one grant per console key",
    "uniq_service_tenant_global": "one grant per console key",
    "uniq_service_app_ns_grant": "one grant per console key",
    "uniq_service_app_ns_wild": "one grant per console key",
    "uniq_service_tenant_ns_wild": "one grant per console key",
}
# Field validators (`validators=[...]`) on those models, and the console check that runs each.
FIELD_VALIDATORS: dict[str, str] = {}


def test_every_constraint_and_validator_is_listed():
    for model in (ApplicationSettings, Entity, Review, ServiceClient, ServiceClientGrant):
        for constraint in model._meta.constraints:
            assert isinstance(constraint, CheckConstraint | UniqueConstraint)
            assert constraint.name in CONSTRAINTS, (
                f"{model.__name__} constraint {constraint.name} has no console check: add one "
                "to the form (and a parity case), then list it in CONSTRAINTS."
            )
        for field in model._meta.fields:
            if field._validators:
                label = f"{model.__name__}.{field.name}"
                assert label in FIELD_VALIDATORS, (
                    f"{label} has validators the console form does not run: run them in the "
                    "form, then list them in FIELD_VALIDATORS."
                )


# --- service keys ----------------------------------------------------------------------------

# Each grant through `create_service_token` and the console's key form: (case, values, the
# form's verdict, the command's verdict). Blank values are the command's omitted options. The id
# pattern and a past expiry are the console's own refusals (TODOS ADM-13).
GRANT_CASES = [
    ("tenant-wide", {}, True, True),
    ("one application", {"application": "app-1"}, True, True),
    ("one namespace", {"application": "app-1", "namespace": ("team", "a")}, True, True),
    ("wildcard in an application", {"application": "app-1", "wildcard": True}, True, True),
    ("tenant-wide wildcard", {"wildcard": True}, True, True),
    (
        "wildcard with a namespace",
        {"application": "app-1", "wildcard": True, "namespace": ("team", "a")},
        False,
        False,
    ),
    ("namespace type alone", {"application": "app-1", "namespace": ("team", None)}, False, False),
    ("namespace id alone", {"application": "app-1", "namespace": (None, "a")}, False, False),
    ("namespace without application", {"namespace": ("team", "a")}, False, False),
    ("reserved global type", {"application": "app-1", "namespace": ("global", "a")}, False, False),
    ("whitespace namespace type", {"application": "app-1", "namespace": (" ", "a")}, False, False),
    (
        "over-long namespace id",
        {"application": "app-1", "namespace": ("team", "x" * (NAMESPACE_FIELD_MAX_LENGTH + 1))},
        False,
        False,
    ),
    ("over-long tenant", {"tenant": "t" * 101}, False, False),
    ("no scope", {"scopes": []}, False, False),
    ("unknown scope", {"scopes": ["reviews:everything"]}, False, False),
    ("future expiry", {"expires_at": "2999-01-01T00:00:00+00:00"}, True, True),
    # The console's own refusals.
    ("tenant outside the id pattern", {"tenant": "bad tenant"}, False, True),
    ("application outside the id pattern", {"application": "bad app"}, False, True),
    ("past expiry", {"expires_at": "2000-01-01T00:00:00+00:00"}, False, True),
]


def grant_values(values: dict) -> dict:
    namespace_type, namespace_id = values.get("namespace", (None, None))
    return {
        "tenant": values.get("tenant", "tenant-a"),
        "application": values.get("application"),
        "namespace_type": namespace_type,
        "namespace_id": namespace_id,
        "wildcard": values.get("wildcard", False),
        "scopes": values.get("scopes", ["reviews:read"]),
        "expires_at": values.get("expires_at"),
    }


def command_accepts(values: dict) -> bool:
    grant = grant_values(values)
    args = ["create_service_token", "--name", "parity", "--tenant", grant["tenant"]]
    for option, value in (
        ("--application", grant["application"]),
        ("--namespace-type", grant["namespace_type"]),
        ("--namespace-id", grant["namespace_id"]),
        ("--expires-at", grant["expires_at"]),
    ):
        if value is not None:
            args += [option, value]
    if grant["wildcard"]:
        args.append("--namespace-wildcard")
    for scope in grant["scopes"]:
        args += ["--scope", scope]
    try:
        call_command(*args, stdout=io.StringIO(), stderr=io.StringIO())
    except (CommandError, SystemExit):
        return False
    return True


def form_accepts(values: dict) -> bool:
    grant = grant_values(values)
    data = {
        "name": "parity",
        "expires_at": grant["expires_at"] or "",
        "tenant_id": grant["tenant"],
        "application_id": blank(grant["application"]),
        "namespace_type": blank(grant["namespace_type"]),
        "namespace_id": blank(grant["namespace_id"]),
        "scopes": grant["scopes"],
        "form_token": str(uuid.uuid4()),
    }
    if grant["wildcard"]:
        data["namespace_wildcard"] = "on"
    form = ServiceClientForm(data=data)
    return form.is_valid()


@pytest.mark.parametrize(
    ("values", "console", "command"),
    [case[1:] for case in GRANT_CASES],
    ids=[case[0] for case in GRANT_CASES],
)
def test_grant_parity_with_create_service_token(values, console, command, capsys):
    assert (form_accepts(values), command_accepts(values)) == (console, command)
