"""Moderation in the console goes through the lifecycle services (docs/spec.md section 13)."""

from __future__ import annotations

import json
import logging
from datetime import timedelta

import pytest
from django.contrib import admin
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from octoreview.audit.models import AuditLog
from octoreview.core.audit_context import AuditContext
from octoreview.core.logging import JsonFormatter
from octoreview.events.models import OutboxEvent
from octoreview.lifecycle import transitions
from octoreview.lifecycle.services import transition_review
from octoreview.media import files
from octoreview.media import selectors as media_selectors
from octoreview.media.models import ModerationStatus, ReviewMedia
from octoreview.reviews.models import Review, ReviewStatus
from octoreview.service_auth.models import ServiceClient
from tests.console.conftest import make_media, make_review
from tests.test_media import APP, SCOPES, create_review, set_settings, upload

pytestmark = pytest.mark.django_db

REVIEWS = "/admin/reviews/review/"
MEDIA = "/admin/media/reviewmedia/"


@pytest.fixture
def key(make_key):
    return make_key({"application_id": "app-1", "namespace_wildcard": True, "scopes": SCOPES})


@pytest.fixture
def pending(api_client, headers, key):
    set_settings(moderation_mode="pre_moderation")
    return Review.objects.get(pk=create_review(api_client, headers, key, title="Lovely")["id"])


def act(client, path, action, *ids, follow=False, **extra):
    data = {"action": action, "_selected_action": [str(i) for i in ids], **extra}
    return client.post(path, data, follow=follow)


def test_publishing_shows_the_content_and_carries_the_versions(console, root_client, pending):
    page = act(root_client, REVIEWS, "publish_selected", pending.id)
    assert page.status_code == 200
    html = page.content.decode()
    assert "Lovely" in html
    assert f'name="version_{pending.id}" value="{pending.version}"' in html
    assert f'name="media_version_{pending.id}" value="{pending.media_version}"' in html
    pending.refresh_from_db()
    assert pending.status == ReviewStatus.PENDING  # nothing happens before the confirmation

    done = act(
        root_client,
        REVIEWS,
        "publish_selected",
        pending.id,
        confirm="yes",
        **{
            f"version_{pending.id}": pending.version,
            f"media_version_{pending.id}": pending.media_version,
        },
    )
    assert done.status_code == 302
    pending.refresh_from_db()
    assert pending.status == ReviewStatus.PUBLISHED
    row = AuditLog.objects.filter(action="review.publish", aggregate_id=str(pending.id)).get()
    assert row.actor_id == "admin:root"
    assert OutboxEvent.objects.filter(event_type="review.published", resource_id=str(pending.id))


def test_a_review_edited_after_the_confirmation_page_is_refused(
    console, root_client, pending, api_client, headers, key
):
    shown = (pending.version, pending.media_version)
    edited = api_client.patch(
        f"/api/v1/reviews/{pending.id}?{APP}", {"title": "Changed"}, format="json", **headers(key)
    )
    assert edited.status_code == 200, edited.json()
    done = act(
        root_client,
        REVIEWS,
        "publish_selected",
        pending.id,
        confirm="yes",
        **{f"version_{pending.id}": shown[0], f"media_version_{pending.id}": shown[1]},
    )
    assert done.status_code == 302
    pending.refresh_from_db()
    assert pending.status == ReviewStatus.PENDING
    messages = [m.message for m in done.wsgi_request._messages]
    assert any("changed since you loaded it" in m for m in messages)


def test_reject_runs_through_the_service(console, root_client, pending):
    act(root_client, REVIEWS, "reject_selected", pending.id)
    pending.refresh_from_db()
    assert pending.status == ReviewStatus.REJECTED
    assert AuditLog.objects.get(action="review.reject").actor_id == "admin:root"


def test_a_refused_transition_is_a_message_not_an_error(console, root_client, pending):
    response = act(root_client, REVIEWS, "hide_selected", pending.id)  # pending cannot be hidden
    assert response.status_code == 302
    pending.refresh_from_db()
    assert pending.status == ReviewStatus.PENDING
    messages = [m.message for m in response.wsgi_request._messages]
    assert any("invalid_transition" in m for m in messages)


def test_media_approval_shows_the_file_then_approves(
    console, root_client, api_client, headers, key
):
    review = create_review(api_client, headers, key)  # published while auto_publish
    set_settings(moderation_mode="pre_moderation")
    assert upload(api_client, headers, key, review["id"]).status_code == 200
    media = ReviewMedia.objects.get()
    assert media.moderation_status == ModerationStatus.PENDING
    parent = Review.objects.get(pk=review["id"])

    page = act(root_client, MEDIA, "approve_selected", media.id)
    assert page.status_code == 200
    assert "/api/v1/media-files/" in page.content.decode()  # the moderator can view it

    act(
        root_client,
        MEDIA,
        "approve_selected",
        media.id,
        confirm="yes",
        **{
            f"version_{media.id}": parent.version,
            f"media_version_{media.id}": parent.media_version,
        },
    )
    media.refresh_from_db()
    assert media.moderation_status == ModerationStatus.APPROVED


def test_media_reject(console, root_client, api_client, headers, key):
    review = create_review(api_client, headers, key)
    upload(api_client, headers, key, review["id"])
    media = ReviewMedia.objects.get()
    act(root_client, MEDIA, "reject_selected", media.id)
    media.refresh_from_db()
    assert media.moderation_status == ModerationStatus.REJECTED


def test_every_model_is_read_only_and_renders(console, root_client, pending, key):
    for path in (
        REVIEWS,
        MEDIA,
        "/admin/entities/entity/",
        "/admin/audit/auditlog/",
        "/admin/events/outboxevent/",
        "/admin/service_auth/serviceclient/",
        "/admin/service_auth/serviceclientgrant/",
        "/admin/reviews/reviewrevision/",
        "/admin/entities/applicationsettings/",
    ):
        assert root_client.get(path).status_code == 200, path
        assert root_client.get(f"{path}add/").status_code == 403, path
    detail = root_client.get(f"{REVIEWS}{pending.id}/change/")
    assert detail.status_code == 200
    assert b"Lovely" in detail.content


def test_the_key_hash_never_renders(console, root_client, key):
    client = ServiceClient.objects.get()
    page = root_client.get(f"/admin/service_auth/serviceclient/{client.id}/change/")
    assert page.status_code == 200
    assert client.hashed_key.encode() not in page.content
    assert b"hashed_key" not in page.content


def test_publishing_shows_every_attachment_that_goes_public(
    console, root_client, pending, api_client, headers, key
):
    """Media uploaded to a pending review carry moderation `none` and go public with it."""

    assert upload(api_client, headers, key, pending.id).status_code == 200
    assert upload(api_client, headers, key, pending.id).status_code == 200
    page = act(root_client, REVIEWS, "publish_selected", pending.id).content.decode()
    assert "Attachments that go public with it" in page
    assert page.count("/api/v1/media-files/") == 2


def test_a_review_without_attachments_says_so(console, root_client, pending):
    page = act(root_client, REVIEWS, "publish_selected", pending.id).content.decode()
    assert "No attachments." in page


def test_several_media_of_one_review_approve_together(
    console, root_client, api_client, headers, key
):
    review = create_review(api_client, headers, key)
    set_settings(moderation_mode="pre_moderation")
    for _ in range(2):
        assert upload(api_client, headers, key, review["id"]).status_code == 200
    items = list(ReviewMedia.objects.order_by("created_at"))
    page = act(root_client, MEDIA, "approve_selected", *(m.id for m in items)).content.decode()
    assert "No attachments." not in page  # media rows have no attachment list
    parent = Review.objects.get(pk=review["id"])
    versions = {}
    for media in items:
        versions[f"version_{media.id}"] = parent.version
        versions[f"media_version_{media.id}"] = parent.media_version
    act(root_client, MEDIA, "approve_selected", *(m.id for m in items), confirm="yes", **versions)
    assert {m.moderation_status for m in ReviewMedia.objects.all()} == {ModerationStatus.APPROVED}


def test_a_bulk_approval_still_refuses_an_outside_change(
    console, root_client, api_client, headers, key
):
    review = create_review(api_client, headers, key)
    set_settings(moderation_mode="pre_moderation")
    assert upload(api_client, headers, key, review["id"]).status_code == 200
    media = ReviewMedia.objects.get()
    parent = Review.objects.get(pk=review["id"])
    shown = {
        f"version_{media.id}": parent.version,
        f"media_version_{media.id}": parent.media_version,
    }
    # Another upload completes after the page rendered: media_version moves on.
    assert upload(api_client, headers, key, review["id"]).status_code == 200
    act(root_client, MEDIA, "approve_selected", media.id, confirm="yes", **shown)
    media.refresh_from_db()
    assert media.moderation_status == ModerationStatus.PENDING


# --- confirmation pages -----------------------------------------------------------------------

REVIEW_QUEUE_URL = f"{REVIEWS}?status__exact=pending"
SIGNING_FAILED = {"url": None, "url_unavailable": "signing", "cause": "CredentialsExpiring"}


def messages_of(response) -> list[str]:
    return [m.message for m in response.wsgi_request._messages]


def reject_elsewhere(review) -> None:
    """Another moderator decides `review` after this one's page rendered."""

    transition_review(
        review.id, transitions.REJECT, AuditContext(actor_id="admin:other"), tenant_id="tenant-a"
    )


def test_the_confirmation_names_tenant_application_and_returns_to_the_queue(console, root_client):
    review = make_review(tenant_id="tenant-x", application_id="app-x")

    html = act(root_client, REVIEW_QUEUE_URL, "publish_selected", review.id).content.decode()

    assert "Only what is listed here is published." in html
    assert "tenant tenant-x, application app-x" in html
    assert f'<a href="{REVIEWS}?status__exact=pending" class="ml-3 underline">Cancel</a>' in html


def test_the_approve_confirmation_names_the_review_status_and_tenant(console, root_client):
    media = make_media(make_review(title="Lovely", status=ReviewStatus.HIDDEN))

    html = act(root_client, MEDIA, "approve_selected", media.id).content.decode()

    assert f"review {media.review_id}: Lovely (hidden)" in html
    assert "tenant tenant-a, application app-1" in html
    assert "No stored file for this item." in html  # the row has no storage key


def test_publishing_lists_only_attachments_that_go_public(
    console, root_client, django_assert_max_num_queries
):
    first = make_review()
    for size, moderation in ((11, "none"), (22, "approved"), (33, "rejected"), (44, "pending")):
        make_media(first, size_bytes=size, moderation_status=moderation)

    html = act(root_client, REVIEWS, "publish_selected", first.id).content.decode()

    assert "11 bytes" in html and "22 bytes" in html
    assert "33 bytes" not in html and "44 bytes" not in html

    with CaptureQueriesContext(connection) as one:
        act(root_client, REVIEWS, "publish_selected", first.id)
    second = make_review(author_id="u2")
    make_media(second, size_bytes=55, moderation_status="none")
    with django_assert_max_num_queries(len(one.captured_queries)):
        act(root_client, REVIEWS, "publish_selected", first.id, second.id)


def test_a_file_that_could_not_be_signed_says_why_on_both_pages(console, root_client, monkeypatch):
    monkeypatch.setattr(media_selectors, "media_url", lambda *args, **kwargs: SIGNING_FAILED)
    pending = make_review()
    make_media(pending, moderation_status="none")
    waiting = make_media(make_review(author_id="u2", status=ReviewStatus.PUBLISHED))

    for path, action, row in (
        (REVIEWS, "publish_selected", pending.id),
        (MEDIA, "approve_selected", waiting.id),
    ):
        response = act(root_client, path, action, row)
        html = response.content.decode()
        request_id = response["X-Request-ID"]
        assert (
            "Preview unavailable: the local storage backend could not sign a link to this file "
            f"(CredentialsExpiring; request {request_id})."
        ) in html, action
        assert "Approving now approves this file unseen." in html
        assert "View the file" not in html and ">view</a>" not in html


def test_signing_failures_log_one_warning_per_page(console, root_client, monkeypatch, caplog):
    monkeypatch.setattr(media_selectors, "media_url", lambda *args, **kwargs: SIGNING_FAILED)
    review = make_review(status=ReviewStatus.PUBLISHED)
    items = [make_media(review, storage_key=f"tenant-a/app-1/secret-{i}.png") for i in range(3)]

    with caplog.at_level(logging.WARNING, logger="octoreview.console"):
        response = act(root_client, MEDIA, "approve_selected", *(m.id for m in items))

    records = [r for r in caplog.records if r.getMessage() == "console_preview_unsigned"]
    assert len(records) == 1
    line = JsonFormatter().format(records[0])
    logged = json.loads(line)
    assert logged["request_id"] == response["X-Request-ID"]
    assert logged["event"]["failed"] == 3
    assert logged["event"]["backend"] == "local"
    assert logged["event"]["causes"] == ["CredentialsExpiring"]
    assert sorted(logged["event"]["media_ids"]) == sorted(str(m.id) for m in items)
    assert "secret-" not in line and "http" not in line


def test_the_console_asks_for_the_signing_cause_and_the_api_never_shows_it(monkeypatch):
    def refuse(*args, **kwargs):
        raise files.StorageError("bucket refused")

    monkeypatch.setattr(files, "download_url", refuse)
    media = make_media(make_review(status=ReviewStatus.PUBLISHED), storage_key="k/one.png")
    now = timezone.now()

    console_view = media_selectors.media_url(media, media_selectors.MODERATOR, now=now, cause=True)
    api_view = media_selectors.media_representation(
        media, media.review, audience=media_selectors.MODERATOR, now=now
    )

    assert console_view["cause"] == "StorageError"
    assert api_view["url_unavailable"] == "signing"
    assert "cause" not in api_view


@pytest.mark.parametrize(
    ("path", "action", "verb"),
    [(REVIEW_QUEUE_URL, "publish_selected", "publish"), (MEDIA, "approve_selected", "approve")],
)
def test_more_than_100_items_are_refused(console, root_client, path, action, verb):
    review = make_review(status=ReviewStatus.PUBLISHED, author_id="owner")
    for number in range(101):
        if action == "publish_selected":
            visible = make_review(author_id=f"u{number}")
        else:
            visible = make_media(review)
    refusal = f"Select at most 100 items to {verb} at once; this selection has 101."

    # Django still needs one posted id: the visible page's checkboxes are ticked too.
    preview = act(root_client, path, action, visible.id, select_across="1")
    forged = act(root_client, path, action, visible.id, select_across="1", confirm="yes")

    for response in (preview, forged):
        assert response.status_code == 302
        assert refusal in messages_of(response)
    assert not Review.objects.filter(status=ReviewStatus.PUBLISHED).exclude(pk=review.pk)
    assert not ReviewMedia.objects.filter(moderation_status=ModerationStatus.APPROVED)


def test_the_approve_confirmation_tells_untitled_reviews_apart(console, root_client):
    first = make_media(make_review(title=None, status=ReviewStatus.PUBLISHED))
    second = make_media(make_review(title=None, status=ReviewStatus.PUBLISHED, author_id="u2"))

    html = act(root_client, MEDIA, "approve_selected", first.id, second.id).content.decode()

    for media in (first, second):
        assert f"review {media.review_id}: (no title) (published)" in html


# --- rows that left the list ------------------------------------------------------------------

LEFT = "1 selected item(s) are no longer in this list"


def test_a_confirmed_publish_reports_rows_that_left_the_queue(console, root_client):
    kept, decided = make_review(), make_review(author_id="u2")
    reject_elsewhere(decided)
    versions = {}
    for review in (kept, decided):
        versions[f"version_{review.id}"] = 1
        versions[f"media_version_{review.id}"] = 1

    done = act(
        root_client,
        REVIEW_QUEUE_URL,
        "publish_selected",
        kept.id,
        decided.id,
        confirm="yes",
        **versions,
    )

    shown = messages_of(done)
    assert "Published 1 item(s)." in shown
    assert any(message.startswith(LEFT) for message in shown)


def test_the_preview_warns_about_rows_that_left_the_queue(console, root_client):
    kept, decided = make_review(title="Kept"), make_review(title="Gone", author_id="u2")
    reject_elsewhere(decided)

    page = act(root_client, REVIEW_QUEUE_URL, "publish_selected", kept.id, decided.id)

    html = page.content.decode()
    assert page.status_code == 200
    assert LEFT in html
    assert "Kept" in html and "Gone" not in html
    assert "Publish 1 item(s)" in html


def test_a_preview_with_every_row_gone_shows_no_confirmation(console, root_client):
    first, second = make_review(), make_review(author_id="u2")
    reject_elsewhere(first)
    reject_elsewhere(second)

    page = act(root_client, REVIEW_QUEUE_URL, "publish_selected", first.id, second.id)

    assert page.status_code == 302
    assert any(message.startswith("2 selected item(s)") for message in messages_of(page))


def test_selecting_across_pages_never_warns(console, root_client):
    first, second = make_review(), make_review(author_id="u2")
    reject_elsewhere(first)

    done = act(
        root_client, REVIEW_QUEUE_URL, "reject_selected", first.id, second.id, select_across="1"
    )

    assert not any("no longer in this list" in message for message in messages_of(done))
    second.refresh_from_db()
    assert second.status == ReviewStatus.REJECTED


# --- a page that shrank ----------------------------------------------------------------------


def test_an_action_on_a_page_the_queue_no_longer_has_still_runs(console, root_client, monkeypatch):
    # Two rows a page: the third page holds one row until another moderator decides a review.
    # Django would answer the POST, and the redirect after it, with the bare list at `?e=1`.
    monkeypatch.setattr(admin.site._registry[Review], "list_per_page", 2)
    start = timezone.now() - timedelta(hours=1)
    reviews = [
        make_review(author_id=f"u{number}", created_at=start + timedelta(minutes=number))
        for number in range(5)
    ]
    reject_elsewhere(reviews[0])
    page_three = f"{REVIEW_QUEUE_URL}&p=3"

    done = act(root_client, page_three, "reject_selected", reviews[4].id)

    assert done.status_code == 302
    assert done.url == page_three
    assert "Rejected 1 item(s)." in messages_of(done)
    reviews[4].refresh_from_db()
    assert reviews[4].status == ReviewStatus.REJECTED
    with CaptureQueriesContext(connection) as queries:
        last_page = root_client.get(page_three)
    assert last_page.status_code == 200
    # One count decides the page and reads its rows: a second could see a list that moved.
    counts = [q["sql"] for q in queries if q["sql"].startswith("SELECT COUNT(*)")]
    assert len(counts) == 1
    assert 'FROM "reviews"' in counts[0]
    html = last_page.content.decode()
    assert f"{REVIEWS}{reviews[3].id}/change/" in html  # the last page: 3 pending, 2 a page
    assert f"{REVIEWS}{reviews[1].id}/change/" not in html


def test_a_page_below_one_still_resets_the_list(console, root_client, monkeypatch):
    monkeypatch.setattr(admin.site._registry[Review], "list_per_page", 2)
    for number in range(3):
        make_review(author_id=f"u{number}")

    response = root_client.get(f"{REVIEW_QUEUE_URL}&p=0")

    assert response.status_code == 302
    assert response.url == f"{REVIEWS}?e=1"


# --- escaping ---------------------------------------------------------------------------------


def test_titles_and_searches_render_as_text(console, root_client):
    review = make_review(title="<b>x</b>")
    make_media(review)
    escaped = "&lt;b&gt;x&lt;/b&gt;"

    pages = {
        "media list": root_client.get(MEDIA).content.decode(),
        "refusal": act(
            root_client, REVIEWS, "hide_selected", review.id, follow=True
        ).content.decode(),
        "confirmation": act(root_client, REVIEWS, "publish_selected", review.id).content.decode(),
    }
    for name, html in pages.items():
        assert "<b>x</b>" not in html, name
        assert escaped in html, name

    search = root_client.get(
        REVIEWS, {"status__exact": "pending", "q": "<i>q</i>"}
    ).content.decode()
    assert "No waiting item matches the search or filters." in search
    assert "<i>q</i>" not in search
