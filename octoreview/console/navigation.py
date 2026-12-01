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
