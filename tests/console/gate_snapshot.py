"""What the console offers each octoreview admin, captured for the gate-closed snapshot (#83).

`gate_closed_snapshot.json` was recorded with this module on `main` before the development
controls existed. With the gate closed, the console must still answer exactly that: the same
actions, permissions, change-form context and entity autocomplete.
"""

from __future__ import annotations

import uuid

from django.contrib import admin
from django.test import RequestFactory
from django.urls import reverse

from octoreview.audit.models import AuditLog
from octoreview.core.audit_context import AuditContext
from octoreview.core.namespaces import GLOBAL_SCOPE
from octoreview.entities.models import ApplicationSettings, Entity
from octoreview.entities.services import SETTINGS_FIELDS, get_or_create_entity, put_settings
from octoreview.events.models import OutboxEvent
from octoreview.lifecycle.services import NewReview, create_review
from octoreview.media.models import ReviewMedia
from octoreview.reviews.models import Review, ReviewRevision
from octoreview.service_auth.models import ServiceClient, ServiceClientGrant
from tests.console.conftest import make_media

MODELS = (
    ApplicationSettings,
    AuditLog,
    Entity,
    OutboxEvent,
    Review,
    ReviewMedia,
    ReviewRevision,
    ServiceClient,
    ServiceClientGrant,
)
AUTOCOMPLETE_URL = (
    "/admin/autocomplete/?app_label=reviews&model_name=review&field_name=entity&term=sku"
)


def build_rows(make_key) -> dict:
    """One row of every octoreview model, written through the services where one exists."""

    ctx = AuditContext(actor_id="test", request_id=None, operation_id=uuid.uuid4())
    put_settings(
        tenant_id="tenant-a",
        application_id="app-1",
        values={field: None for field in SETTINGS_FIELDS} | {"max_images": 3},
        audit_context=ctx,
    )
    entity, _ = get_or_create_entity(
        tenant_id="tenant-a",
        application_id="app-1",
        scope_context=GLOBAL_SCOPE,
        entity_type="product",
        external_id="sku-1",
        audit_context=ctx,
    )
    review = create_review(entity, NewReview(author_id="u1", rating=4, title="Lovely"), ctx)
    ReviewRevision.objects.create(review=review, rating=3, title="Edit", base_version=1)
    make_media(review)
    make_key({"application_id": "app-1", "namespace_wildcard": True, "scopes": ["audit:read"]})
    return {model: model.objects.order_by("pk").first() for model in MODELS}


def capture(client, user, rows: dict) -> dict:
    """Per admin: actions, permissions, and the change page's context (keys and booleans)."""

    factory = RequestFactory()
    result = {}
    for model in MODELS:
        model_admin = admin.site._registry[model]
        obj = rows[model]
        request = factory.get("/admin/")
        request.user = user
        opts = model._meta
        response = client.get(
            reverse(f"admin:{opts.app_label}_{opts.model_name}_change", args=[obj.pk])
        )
        context = response.context_data
        result[f"{opts.app_label}.{opts.model_name}"] = {
            "actions": sorted(model_admin.get_actions(request)),
            "add": model_admin.has_add_permission(request),
            "change": model_admin.has_change_permission(request),
            "change_obj": model_admin.has_change_permission(request, obj),
            "delete_obj": model_admin.has_delete_permission(request, obj),
            "view_obj": model_admin.has_view_permission(request, obj),
            "change_page_status": response.status_code,
            "context_keys": sorted(context),
            "context_flags": {
                key: value for key, value in sorted(context.items()) if isinstance(value, bool)
            },
        }
    response = client.get(AUTOCOMPLETE_URL)
    result["autocomplete"] = {
        "status": response.status_code,
        "results": [item["text"] for item in response.json().get("results", [])]
        if response.status_code == 200
        else None,
    }
    return result
