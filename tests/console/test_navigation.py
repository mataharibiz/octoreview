"""The console's navigation, names and moderation queues (docs/spec.md section 13)."""

from __future__ import annotations

from html.parser import HTMLParser

import pytest
from django.core.cache import cache

from octoreview.reviews.models import ReviewStatus
from tests.console.conftest import make_media, make_review

pytestmark = pytest.mark.django_db

# Vendor markup these tests read, as rendered by Unfold 0.102.0. An Unfold upgrade rechecks this
# block (TODOS.md ADM-4); every other assertion reads hrefs, headings and aria-labels.
SIDEBAR_NAV_ID = "nav-sidebar-inner"
SIDEBAR_APPS_ID = "nav-sidebar-apps"

REVIEWS = "/admin/reviews/review/"
MEDIA = "/admin/media/reviewmedia/"


# --- an HTML helper: Django's parse_html cannot select by id, and no test dependency is added ---


class _ElementFinder(HTMLParser):
    """Collects the inner HTML of the first element matching a tag name and/or attributes.

    Depth counts only the matched element's own tag name, so void elements (`<input>`,
    `<hr />`) and other tags can never leave it open or close it early.
    """

    def __init__(self, tag: str | None, attrs: dict[str, str]):
        super().__init__(convert_charrefs=False)
        self.want_tag = tag
        self.want_attrs = attrs
        self.tag: str | None = None
        self.depth = 0
        self.parts: list[str] = []
        self.done = False

    def _matches(self, tag, attrs) -> bool:
        if self.want_tag is not None and tag != self.want_tag:
            return False
        found = dict(attrs)
        return all(found.get(name) == value for name, value in self.want_attrs.items())

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        if self.tag is None:
            if self._matches(tag, attrs):
                self.tag, self.depth = tag, 1
            return
        if tag == self.tag:
            self.depth += 1
        self.parts.append(self.get_starttag_text())

    def handle_startendtag(self, tag, attrs):
        if self.tag is not None and not self.done:
            self.parts.append(self.get_starttag_text())

    def handle_endtag(self, tag):
        if self.tag is None or self.done:
            return
        if tag == self.tag:
            self.depth -= 1
            if self.depth == 0:
                self.done = True
                return
        self.parts.append(f"</{tag}>")

    def _text(self, text):
        if self.tag is not None and not self.done:
            self.parts.append(text)

    def handle_data(self, data):
        self._text(data)

    def handle_entityref(self, name):
        self._text(f"&{name};")

    def handle_charref(self, name):
        self._text(f"&#{name};")

    def handle_comment(self, data):
        self._text(f"<!--{data}-->")


def element(html: str, tag: str | None = None, **attrs: str) -> str:
    """The inner HTML of the first element matching `tag` and `attrs` (`aria_label` for
    `aria-label`); fails the test when there is none."""

    wanted = {name.replace("_", "-"): value for name, value in attrs.items()}
    finder = _ElementFinder(tag, wanted)
    finder.feed(html)
    finder.close()
    assert finder.tag is not None, f"no <{tag or '*'} {wanted}> in the page"
    return "".join(finder.parts)


class _Collector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs: list[str] = []
        self.texts: dict[str, list[str]] = {}
        self._open: list[tuple[str, list[str]]] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a" and (href := dict(attrs).get("href")) is not None:
            self.hrefs.append(href)
        if tag in {"h1", "h2", "a", "p", "li"}:
            self._open.append((tag, []))

    def handle_endtag(self, tag):
        for index in range(len(self._open) - 1, -1, -1):
            if self._open[index][0] == tag:
                name, chunks = self._open.pop(index)
                self.texts.setdefault(name, []).append(" ".join("".join(chunks).split()))
                break

    def handle_data(self, data):
        for _, chunks in self._open:
            chunks.append(data)


def collect(fragment: str) -> _Collector:
    collector = _Collector()
    collector.feed(fragment)
    collector.close()
    return collector


def hrefs(fragment: str) -> list[str]:
    return collect(fragment).hrefs


def texts(fragment: str, tag: str) -> list[str]:
    """The whitespace-normalized text of every `<tag>` in `fragment`, in document order of
    their closing tags."""

    return collect(fragment).texts.get(tag, [])


def text(fragment: str) -> str:
    """`fragment`'s text with tags dropped and whitespace normalized."""

    return texts(f"<p>{fragment}</p>", "p")[-1]


def test_the_element_helper_ignores_void_and_nested_tags():
    page = (
        '<div id="outer"><input type="checkbox"><hr />'
        '<div id="inner"><img src="x.png"><a href="/a/">A</a></div>'
        '<a href="/b/">B</a></div><a href="/c/">C</a>'
    )

    outer = element(page, id="outer")
    assert hrefs(outer) == ["/a/", "/b/"]
    assert hrefs(element(page, id="inner")) == ["/a/"]
    assert texts(outer, "a") == ["A", "B"]
    with pytest.raises(AssertionError):
        element(page, id="missing")


# --- readable names ---------------------------------------------------------------------------

NAME_PAGES = {
    "/admin/entities/entity/": "entities",
    "/admin/entities/applicationsettings/": "application settings",
    "/admin/media/reviewmedia/": "review media",
    "/admin/service_auth/serviceclient/": "service clients",
}
BROKEN_NAMES = ("Entitys", "entitys", "settingss", "medias", "Service_Auth")


@pytest.mark.parametrize("path", NAME_PAGES)
def test_model_names_read_as_english(console, root_client, path):
    html = root_client.get(path).content.decode()

    assert NAME_PAGES[path] in text(element(html, "h1")).lower()
    for broken in BROKEN_NAMES:
        assert broken not in html, broken


def test_the_command_palette_names_review_media(console, root_client):
    cache.clear()  # Unfold caches results per user and term
    html = root_client.get("/admin/search/", {"s": "review"}).content.decode()

    assert "Review media" in html
    assert "Review medias" not in html


def test_a_review_reads_as_its_title_and_short_id(console, root_client):
    review = make_review(title="x" * 200)
    untitled = make_review(title=None, author_id="u2")

    assert str(review) == f"{'x' * 60}… ({str(review.id)[:8]})"
    assert str(untitled) == f"(no title) ({str(untitled.id)[:8]})"
    media = make_media(review)
    assert str(media) == f"image {str(media.id)[:8]}"

    listing = root_client.get(MEDIA).content.decode()
    assert f"{'x' * 60}… ({str(review.id)[:8]})" in listing
    assert "Review object (" not in listing


def test_a_refusal_message_names_the_review(console, root_client):
    review = make_review(title="Lovely")  # pending: it cannot be hidden

    response = root_client.post(
        REVIEWS, {"action": "hide_selected", "_selected_action": [str(review.id)]}, follow=True
    )

    html = response.content.decode()
    assert f"Lovely ({str(review.id)[:8]}): " in html
    assert "Review object (" not in html
    review.refresh_from_db()
    assert review.status == ReviewStatus.PENDING
