"""Console navigation that `settings.UNFOLD` names by dotted path (docs/spec.md section 13).

The two moderation queues are defined once, here. `config/settings.py` keeps the two filtered
`TABS` links as literal query strings, since importing console code into settings would load
app modules before the app registry; tests/console/test_navigation.py compares each with its
constant.
"""

from __future__ import annotations

from urllib.parse import urlencode

from django.urls import reverse
from unfold.dataclasses import SearchResult

REVIEW_QUEUE = {"status__exact": "pending"}
MEDIA_QUEUE = {"status__exact": "ready", "moderation_status__exact": "pending"}

REVIEWS_CHANGELIST = "admin:reviews_review_changelist"
MEDIA_CHANGELIST = "admin:media_reviewmedia_changelist"


def queue_url(changelist: str, queue: dict[str, str]) -> str:
    """The "Awaiting moderation" tab's URL: the changelist filtered to its queue."""

    return f"{reverse(changelist)}?{urlencode(queue)}"


# --- which tab is active ----------------------------------------------------------------------
# Search, sort, page and the other filters never change the active tab; a status filter that
# matches neither tab (`?status__exact=published`) marks neither. Every tab names its `active`
# test: Unfold's default match would also light an unfiltered "All" tab on the filtered URL, and
# drops blank values, so it would mark the queue tab where the list is not the queue view.


def queue_requested(queue: dict[str, str], params) -> bool:
    """`params` (`request.GET`, or a changelist's `filter_params`) filters on exactly the queue.

    Each queue key must come once, with the queue's value: Django filters a repeated key on any
    of its values, so `status__exact=rejected&status__exact=pending` also lists rejected reviews
    and is not the queue. (`ChangeList.params` keeps only a key's last value, so it cannot tell.)
    """

    given = dict(params.lists() if hasattr(params, "lists") else params.items())
    return bool(queue) and all(given.get(key) == [value] for key, value in queue.items())


def review_queue_requested(params) -> bool:
    return queue_requested(REVIEW_QUEUE, params)


def media_queue_requested(params) -> bool:
    return queue_requested(MEDIA_QUEUE, params)


def review_queue_active(request) -> bool:
    return review_queue_requested(request.GET)


def media_queue_active(request) -> bool:
    return media_queue_requested(request.GET)


def all_reviews_active(request) -> bool:
    return "status__exact" not in request.GET


def all_media_active(request) -> bool:
    return not {"status__exact", "moderation_status__exact"} & request.GET.keys()


def search_pages(request, search_term: str) -> list[SearchResult]:
    """Command palette results beyond Unfold's model names: the queues and the home page.

    Ctrl+K reaches them from any page, also on keyboard layouts where `[` does not fire. Static
    titles, no database query; Unfold caches the results per user and term with the rest.
    """

    pages = (
        SearchResult(
            title="Reviews awaiting moderation",
            description="Moderation",
            link=queue_url(REVIEWS_CHANGELIST, REVIEW_QUEUE),
            icon="rate_review",
        ),
        SearchResult(
            title="Review media awaiting moderation",
            description="Moderation",
            link=queue_url(MEDIA_CHANGELIST, MEDIA_QUEUE),
            icon="perm_media",
        ),
        SearchResult(
            title="Operator console",
            description="Home",
            link=reverse("admin:index"),
            icon="home",
        ),
    )
    term = search_term.lower()
    return [page for page in pages if term in page.title.lower()]
