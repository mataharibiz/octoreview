"""The console's navigation, names and moderation queues (docs/spec.md section 13)."""

from __future__ import annotations

from datetime import timedelta
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlparse

import pytest
from django.conf import settings
from django.contrib import admin
from django.core.cache import cache
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from django.utils.module_loading import import_string

from octoreview.console import navigation
from octoreview.console.navigation import search_pages
from octoreview.entities.models import ApplicationSettings
from octoreview.media.models import ReviewMedia
from octoreview.reviews.models import Review, ReviewRevision, ReviewStatus
from tests.console.conftest import make_media, make_review
from tests.openapi.conftest import api_docs

pytestmark = pytest.mark.django_db

# Vendor markup these tests read, as rendered by Unfold 0.102.0. An Unfold upgrade rechecks this
# block (TODOS.md ADM-4); every other assertion reads hrefs, headings and aria-labels.
SIDEBAR_NAV_ID = "nav-sidebar-inner"  # the sidebar: brand, search box, groups, account links
SIDEBAR_APPS_ID = "nav-sidebar-apps"  # the groups alone (unfold/helpers/app_list.html)
ACTIVE_CLASS = "active"  # on the active sidebar link and tab
COLLAPSIBLE_STATE = "navigationOpen"  # Alpine state only a collapsible group carries
SEARCH_BOX = "$dispatch('opencommand')"  # unfold/helpers/search.html
ALL_APPLICATIONS = "All applications"  # unfold/helpers/app_list_all.html
BRAND_SYMBOL = '<span class="material-symbols-outlined md-18">reviews</span>'
DEFAULT_SYMBOL = 'md-18">settings</span>'  # unfold/helpers/site_icon.html's default gear
BRAND_LINK_CLASS = "bg-primary-600"  # the symbol link, before id="site-name"
TABS_ID = "tabs-items"  # unfold/helpers/tab_items.html
NOTE_CLASS = "leading-relaxed mb-3 text-sm text-subtle"  # the console's own notes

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
    `aria-label`, `class_` for `class`); fails the test when there is none."""

    wanted = {name.rstrip("_").replace("_", "-"): value for name, value in attrs.items()}
    finder = _ElementFinder(tag, wanted)
    finder.feed(html)
    finder.close()
    assert finder.tag is not None, f"no <{tag or '*'} {wanted}> in the page"
    return "".join(finder.parts)


class _Collector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs: list[str] = []
        self.links: list[dict] = []
        self.texts: dict[str, list[str]] = {}
        self._open: list[tuple[str, list[str]]] = []

    def handle_starttag(self, tag, attrs):
        found = dict(attrs)
        if tag == "a" and (href := found.get("href")) is not None:
            self.hrefs.append(href)
            self.links.append({"href": href, "classes": (found.get("class") or "").split()})
        if tag in {"h1", "h2", "a", "p", "li"}:
            self._open.append((tag, []))

    def handle_endtag(self, tag):
        for index in range(len(self._open) - 1, -1, -1):
            if self._open[index][0] == tag:
                name, chunks = self._open.pop(index)
                value = " ".join("".join(chunks).split())
                self.texts.setdefault(name, []).append(value)
                if name == "a" and self.links and "text" not in self.links[-1]:
                    self.links[-1]["text"] = value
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


def links(fragment: str) -> list[dict]:
    """Each `<a href>`: its `href`, `classes` and `text` (links do not nest)."""

    return collect(fragment).links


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


# --- sidebar ----------------------------------------------------------------------------------

GROUPS = ["Moderation", "Entities", "Diagnostics", "Access"]


def changelists() -> dict[str, object]:
    """Every registered model's changelist URL, mapped to its model."""

    return {
        reverse(f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist"): model
        for model in admin.site._registry
    }


def navigation_items() -> list[dict]:
    return [item for group in settings.UNFOLD["SIDEBAR"]["navigation"] for item in group["items"]]


def coverage_failures(linked: list[str]) -> str:
    expected = changelists()
    missing = sorted(set(expected) - set(linked))
    unexpected = sorted(set(linked) - set(expected))
    duplicates = sorted({link for link in linked if linked.count(link) > 1})
    if not (missing or unexpected or duplicates):
        return ""
    return (
        f"missing: {missing}; unexpected: {unexpected}; duplicated: {duplicates}. "
        'Add {"title", "icon", "link": reverse_lazy("admin:<app>_<model>_changelist"), '
        '"description"} to a group in config/settings.py UNFOLD["SIDEBAR"]["navigation"], '
        "and link each registered model once."
    )


def test_the_sidebar_links_every_registered_model_once(console, root_client):
    html = root_client.get(REVIEWS).content.decode()

    linked = hrefs(element(html, id=SIDEBAR_APPS_ID))
    assert not coverage_failures(linked), coverage_failures(linked)


def test_every_navigation_item_is_complete_and_named_after_its_model(console):
    models = changelists()
    for item in navigation_items():
        for key in ("title", "icon", "link", "description"):
            assert str(item.get(key) or "").strip(), (item.get("title"), key)
        model = models[str(item["link"])]
        assert item["title"].lower() == str(model._meta.verbose_name_plural).lower()


def test_the_settings_dotted_paths_import():
    path = settings.UNFOLD["COMMAND"]["search_callback"]
    try:
        import_string(path)
    except ImportError as exc:  # Unfold would keep the string and fail silently
        pytest.fail(f"{path} does not import: {exc}")


def test_the_sidebar_shows_four_fixed_groups_and_the_search_box(console, root_client):
    html = root_client.get(REVIEWS).content.decode()
    sidebar = element(html, id=SIDEBAR_NAV_ID)

    assert texts(element(sidebar, id=SIDEBAR_APPS_ID), "h2") == GROUPS
    assert SEARCH_BOX in sidebar
    assert ALL_APPLICATIONS not in html
    assert COLLAPSIBLE_STATE not in sidebar  # no group can be closed out of keyboard reach
    for item in navigation_items():
        assert item["description"] not in sidebar


def active_titles(html: str) -> list[str]:
    """The titles of the active sidebar links (each link's text starts with its icon's name)."""

    return [
        link["text"].split(" ", 1)[-1]
        for link in links(element(html, id=SIDEBAR_APPS_ID))
        if ACTIVE_CLASS in link["classes"]
    ]


@pytest.mark.parametrize(
    ("path", "active"),
    [
        (REVIEWS, "Reviews"),
        ("/admin/reviews/reviewrevision/", "Review revisions"),
        ("/admin/service_auth/serviceclientgrant/", "Service client grants"),
    ],
)
def test_one_sidebar_link_is_active(console, root_client, path, active):
    html = root_client.get(path).content.decode()

    marked = active_titles(html)
    assert marked == [active]


def test_a_review_change_page_keeps_reviews_active(console, root_client):
    review = make_review()
    html = root_client.get(f"{REVIEWS}{review.id}/change/").content.decode()

    marked = active_titles(html)
    assert marked == ["Reviews"]


def test_review_revisions_use_the_pending_edit_icon(console, root_client):
    sidebar = element(root_client.get(REVIEWS).content.decode(), id=SIDEBAR_APPS_ID)

    revisions = sidebar[: sidebar.index("Review revisions")]
    assert revisions[revisions.rindex("<a ") :].count("edit_note") == 1


def test_the_brand_symbol_is_reviews_not_a_gear(console, root_client):
    sidebar = element(root_client.get(REVIEWS).content.decode(), id=SIDEBAR_NAV_ID)

    start = sidebar.index(BRAND_LINK_CLASS)
    assert BRAND_SYMBOL in sidebar[start : sidebar.index("</a>", start)]
    assert DEFAULT_SYMBOL not in sidebar


# --- home page --------------------------------------------------------------------------------


def home(client) -> tuple[str, str]:
    html = client.get("/admin/").content.decode()
    return html, element(html, "nav", aria_label="Console pages")


def test_the_home_page_mirrors_the_sidebar(console, root_client):
    html, pages = home(root_client)

    assert texts(pages, "h2") == GROUPS
    linked = hrefs(pages)
    assert len(linked) == 11
    assert not coverage_failures(linked), coverage_failures(linked)
    assert not any(link.endswith("/add/") for link in linked)
    assert "/admin/auth/" not in linked  # no app-index captions: the groups are not apps
    for item in navigation_items():
        assert item["description"] in pages, item["title"]
        assert f">{item['icon']}</span>" in pages, item["title"]


def test_the_home_page_is_accessible_by_structure(console, root_client):
    html, pages = home(root_client)

    icons = pages.count('class="material-symbols-outlined md-18')
    assert icons == 11
    assert pages.count('aria-hidden="true">') == icons
    for number in range(1, 5):
        assert f'aria-labelledby="console-group-{number}"' in pages
        assert f'id="console-group-{number}"' in pages


def test_the_home_page_ends_its_list_with_the_key_hint(console, root_client):
    html, pages = home(root_client)

    assert pages.rstrip().endswith("</p>")
    hint = texts(pages, "p")[-1]
    assert hint.startswith("Outside a form field")
    assert hint.index("Ctrl+K") < hint.index("[") < hint.index("Shift+?")


def test_the_home_page_is_titled_and_drops_the_vendor_panels(console, root_client):
    with api_docs(True):
        html, pages = home(root_client)

    assert text(element(html, "h1")) == "Operator console"
    assert "Site administration" not in html
    assert "Recent actions" not in html
    assert html.index('aria-label="Console pages"') < html.index('aria-labelledby="api-reference"')


# --- command palette --------------------------------------------------------------------------


def palette(client, term: str) -> list[dict]:
    cache.clear()  # Unfold caches results per user and term
    return links(client.get("/admin/search/", {"s": term}).content.decode())


def test_the_palette_finds_both_queues(console, root_client):
    found = {link["href"]: link["text"] for link in palette(root_client, "await")}

    assert "Reviews awaiting moderation" in found[f"{REVIEWS}?status__exact=pending"]
    queue = f"{MEDIA}?status__exact=ready&moderation_status__exact=pending"
    assert "Review media awaiting moderation" in found[queue]


def test_the_palette_finds_the_home_page(console, root_client):
    found = {link["href"]: link["text"] for link in palette(root_client, "CONSOLE")}

    assert "Operator console" in found["/admin/"]


def test_the_palette_pages_run_no_query(console, rf, django_assert_num_queries):
    with django_assert_num_queries(0):
        assert [page.title for page in search_pages(rf.get("/"), "moderation")] == [
            "Reviews awaiting moderation",
            "Review media awaiting moderation",
        ]


# --- queue tabs -------------------------------------------------------------------------------

REVIEW_TAB = f"{REVIEWS}?status__exact=pending"
MEDIA_TAB = f"{MEDIA}?status__exact=ready&moderation_status__exact=pending"


def get(client, path: str, **query: str) -> str:
    """The page at `path` with `query` added to its own query string (the test client would
    replace it)."""

    base, _, own = path.partition("?")
    merged = {key: value for key, (value,) in parse_qs(own).items()}
    return client.get(base, {**merged, **query}).content.decode()


def tab_titles(html: str, *, active: bool | None = None) -> list[str]:
    found = links(element(html, "nav", id=TABS_ID))
    return [link["text"] for link in found if active is None or (ACTIVE_CLASS in link["classes"])]


@pytest.mark.parametrize(
    ("path", "tab", "sidebar"),
    [
        (REVIEWS, "All reviews", "Reviews"),
        (REVIEW_TAB, "Awaiting moderation", "Reviews"),
        (MEDIA, "All media", "Review media"),
        (MEDIA_TAB, "Awaiting moderation", "Review media"),
    ],
)
def test_one_tab_is_active(console, root_client, path, tab, sidebar):
    html = root_client.get(path).content.decode()

    assert tab_titles(html, active=True) == [tab]
    assert active_titles(html) == [sidebar]


def test_the_tabs_are_links(console, root_client):
    found = {
        link["text"]: link["href"]
        for link in links(element(root_client.get(MEDIA).content.decode(), "nav", id=TABS_ID))
    }

    assert found == {"All media": MEDIA, "Awaiting moderation": MEDIA_TAB}


# A repeated key filters on any of its values, so it lists more than the queue.
@pytest.mark.parametrize("status", ["published", ["rejected", "pending"]])
def test_a_status_matching_neither_tab_marks_neither(console, root_client, status):
    make_review(status=ReviewStatus.REJECTED)
    html = root_client.get(REVIEWS, {"status__exact": status}).content.decode()

    assert tab_titles(html) == ["All reviews", "Awaiting moderation"]
    assert tab_titles(html, active=True) == []
    assert "unless you sort by a column" not in html
    assert "Nothing is waiting." not in html


@pytest.mark.parametrize(
    ("query", "review_queue", "all_reviews"),
    [
        ({}, False, True),
        ({"status__exact": "pending"}, True, False),
        ({"status__exact": "pending", "q": "late", "p": "2", "o": "3"}, True, False),
        ({"status__exact": "published"}, False, False),
        ({"status__exact": ["rejected", "pending"]}, False, False),
        ({"status__exact": ["pending", "pending"]}, False, False),
        ({"status__exact": ["pending", ""]}, False, False),
    ],
)
def test_the_review_tab_predicates(rf, query, review_queue, all_reviews):
    request = rf.get(REVIEWS, query)

    assert navigation.review_queue_requested(request.GET) is review_queue
    assert navigation.review_queue_active(request) is review_queue
    assert navigation.all_reviews_active(request) is all_reviews


@pytest.mark.parametrize(
    ("query", "media_queue", "all_media"),
    [
        ({}, False, True),
        ({"status__exact": "ready", "moderation_status__exact": "pending"}, True, False),
        (
            {"status__exact": "ready", "moderation_status__exact": "pending", "q": "x", "p": "2"},
            True,
            False,
        ),
        ({"moderation_status__exact": "pending"}, False, False),
        ({"status__exact": "deleted"}, False, False),
        (
            {"status__exact": ["deleted", "ready"], "moderation_status__exact": "pending"},
            False,
            False,
        ),
        ({"status__exact": "ready", "moderation_status__exact": ["pending", ""]}, False, False),
    ],
)
def test_the_media_tab_predicates(rf, query, media_queue, all_media):
    request = rf.get(MEDIA, query)

    assert navigation.media_queue_requested(request.GET) is media_queue
    assert navigation.media_queue_active(request) is media_queue
    assert navigation.all_media_active(request) is all_media


@pytest.mark.parametrize(
    ("path", "query"),
    [
        (REVIEWS, {"status__exact": ["pending", ""]}),
        (MEDIA, {"status__exact": "ready", "moderation_status__exact": ["pending", ""]}),
    ],
)
def test_a_queue_key_repeated_blank_marks_no_tab(console, root_client, path, query):
    # Unfold's own tab match drops blank values; the tab must agree with the queue view.
    html = root_client.get(path, query).content.decode()

    assert tab_titles(html, active=True) == []
    assert "unless you sort by a column" not in html


def test_the_queue_predicate_reads_a_changelists_filter_params():
    # QueueChangeList passes `filter_params`, a plain dict of value lists, not a QueryDict.
    assert navigation.review_queue_requested({"status__exact": ["pending"], "q": ["late"]})
    assert not navigation.review_queue_requested({"status__exact": ["rejected", "pending"]})
    assert not navigation.review_queue_requested({})


def test_each_filtered_tab_link_matches_its_queue(console):
    queues = {
        "reviews.review": navigation.REVIEW_QUEUE,
        "media.reviewmedia": navigation.MEDIA_QUEUE,
    }
    for tab in settings.UNFOLD["TABS"]:
        filtered = [str(item["link"]) for item in tab["items"] if "?" in str(item["link"])]
        assert len(filtered) == 1
        query = {key: value for key, (value,) in parse_qs(urlparse(filtered[0]).query).items()}
        assert query == queues[tab["models"][0]]


def test_every_active_path_imports():
    for tab in settings.UNFOLD["TABS"]:
        for item in tab["items"]:
            if isinstance(item.get("active"), str):
                try:
                    import_string(item["active"])
                except ImportError as exc:  # Unfold would keep the string: always active
                    pytest.fail(f"{item['active']} does not import: {exc}")


# --- queue views ------------------------------------------------------------------------------


def row_order(html: str, *names: str) -> list[str]:
    table = element(html, "table", id="result_list")
    return sorted(names, key=table.index)


def test_the_review_queue_lists_the_oldest_first(console, root_client):
    now = timezone.now()
    make_review(title="Older", rating=5, created_at=now - timedelta(hours=1))
    make_review(title="Newer", rating=1, author_id="u2", created_at=now)
    make_review(title="Live", author_id="u3", status=ReviewStatus.PUBLISHED, created_at=now)

    queue = root_client.get(REVIEW_TAB).content.decode()
    assert row_order(queue, "Older", "Newer") == ["Older", "Newer"]
    assert "Live" not in element(queue, "table", id="result_list")

    by_rating = get(root_client, REVIEW_TAB, o="2")  # index 0 is the action checkbox
    assert row_order(by_rating, "Older", "Newer") == ["Newer", "Older"]

    plain = root_client.get(REVIEWS).content.decode()
    assert row_order(plain, "Older", "Newer", "Live")[-1] == "Older"


def test_the_media_queue_lists_the_oldest_first(console, root_client):
    now = timezone.now()
    make_media(make_review(title="Older"), created_at=now - timedelta(hours=1))
    make_media(make_review(title="Newer", author_id="u2"), created_at=now)

    queue = root_client.get(MEDIA_TAB).content.decode()
    assert row_order(queue, "Older", "Newer") == ["Older", "Newer"]
    plain = root_client.get(MEDIA).content.decode()
    assert row_order(plain, "Older", "Newer") == ["Newer", "Older"]


@pytest.mark.parametrize(("tab", "created_at"), [(REVIEW_TAB, 8), (MEDIA_TAB, 7)])
def test_the_queue_header_shows_the_oldest_first_arrow(console, root_client, tab, created_at):
    make_media(make_review())
    head = element(root_client.get(tab).content.decode(), "thead")

    column = next(part for part in head.split("<th ") if "Created at" in " ".join(part.split()))
    assert "toggle ascending" in column
    assert f"o=-{created_at}" in hrefs(column)[0]  # the first click sorts newest first


def test_the_queue_lists_skip_the_whole_table_count():
    assert admin.site._registry[Review].show_full_result_count is False
    assert admin.site._registry[ReviewMedia].show_full_result_count is False


def test_the_review_queue_note(console, root_client):
    make_review()
    note = element(root_client.get(REVIEW_TAB).content.decode(), "p", class_=NOTE_CLASS)

    assert "oldest first unless you sort by a column" in text(note)
    assert "pre-moderation" in text(note)
    assert hrefs(note) == ["/admin/entities/applicationsettings/", "/admin/reviews/reviewrevision/"]
    assert "unless you sort by a column" not in root_client.get(REVIEWS).content.decode()


def test_the_media_queue_note(console, root_client):
    note = element(root_client.get(MEDIA_TAB).content.decode(), "p", class_=NOTE_CLASS)

    assert text(note).startswith("Media waiting for approval, oldest first")
    assert "go public with that review" in text(note)
    assert "unless you sort by a column" not in root_client.get(MEDIA).content.decode()


@pytest.mark.parametrize("tab", [REVIEW_TAB, MEDIA_TAB])
# Display controls hide no waiting item, and a search of only spaces matches every row.
@pytest.mark.parametrize(
    "display",
    [
        {},
        {"all": ""},
        {"_facets": "True"},
        {"o": "-3"},
        {"p": "1"},
        {"q": "   "},
        {"q": '""'},
        {"q": "\x00"},  # Django's search form refuses it, so nothing is searched
    ],
)
def test_an_empty_queue_says_nothing_is_waiting(console, root_client, tab, display):
    html = get(root_client, tab, **display)

    assert "Nothing is waiting." in html
    assert "No waiting item matches" not in html
    for vendor in ("No results found", "Create a new item", "Reset filters"):
        assert vendor not in html, vendor


@pytest.mark.parametrize(
    "narrowing",
    [{"q": "nomatch"}, {"q": "'' nomatch"}, {"q": '"no match"'}, {"rating__exact": "1"}],
)
def test_a_narrowed_queue_offers_the_whole_queue(console, root_client, narrowing):
    make_review(rating=4)

    html = get(root_client, REVIEW_TAB, **narrowing)

    assert "No waiting item matches the search or filters." in html
    assert "Nothing is waiting." not in html
    assert "Reset filters" not in html
    shown = [link for link in links(html) if link.get("text") == "Show the whole queue"]
    assert [link["href"] for link in shown] == [REVIEW_TAB]


@pytest.mark.parametrize("path", [REVIEWS, REVIEW_TAB, MEDIA, MEDIA_TAB])
def test_the_header_offers_no_show_all_that_leaves_the_list(console, root_client, path):
    # Without the whole-table count, Unfold's header would link "Show all" to the bare list.
    media = make_media(make_review(status=ReviewStatus.PUBLISHED))
    ReviewMedia.objects.filter(pk=media.pk).update(status="ready", moderation_status="pending")
    make_review(author_id="u2")

    html = root_client.get(path).content.decode()

    assert '(<a href="?">Show all</a>)' not in html
    assert " result" not in text(element(html, "h1"))


def test_a_queue_with_rows_renders_them(console, root_client):
    make_review(title="Waiting")

    html = root_client.get(REVIEW_TAB).content.decode()

    assert "Waiting" in element(html, "table", id="result_list")
    assert "Nothing is waiting." not in html


def test_an_empty_plain_list_keeps_the_vendor_block(console, root_client):
    html = root_client.get(REVIEWS).content.decode()

    assert "No results found" in html
    assert "Nothing is waiting." not in html


# --- review revisions, columns ----------------------------------------------------------------

REVISIONS = "/admin/reviews/reviewrevision/"


def test_the_revisions_note_says_how_to_decide_through_the_api(console, root_client):
    with api_docs(True):
        note = element(root_client.get(REVISIONS).content.decode(), "p", class_=NOTE_CLASS)
    with api_docs(False):
        docs_off = element(root_client.get(REVISIONS).content.decode(), "p", class_=NOTE_CLASS)

    for needed in (
        "GET /api/v1/reviews/{review_id}",
        "POST /api/v1/reviews/{review_id}/revision/approve",
        "the row's Revision id as revision_id",
        "Namespace type and Namespace id",
        "/revision/reject",
        "reviews:read",
        "reviews:moderate",
        "X-Tenant-ID",
        "X-Namespace-Type",
        "X-Namespace-ID",
        "application_id",
        "expected_media_version",
        "Deciding a review revision",
    ):
        assert needed in text(note), needed
    # The calls send the revision on screen; fetching the current one could approve a newer
    # edit nobody checked.
    assert "/revision returns" not in text(note)
    assert hrefs(note) == ["/api/docs/redoc/"]
    assert hrefs(docs_off) == []
    assert text(docs_off).startswith("Each row is a pending edit")


def test_the_revisions_list_shows_what_the_api_calls_need(console, root_client):
    global_review = make_review(tenant_id="tenant-g", application_id="app-g")
    scoped = make_review(
        author_id="u2", namespace_type="merchant", namespace_id="m-9", external_id="sku-2"
    )
    revisions = [
        ReviewRevision.objects.create(review=review, rating=3, title="Edit", base_version=1)
        for review in (global_review, scoped)
    ]

    page = root_client.get(REVISIONS).content.decode()
    table = element(page, "table", id="result_list")

    for value in (
        str(global_review.id),
        str(scoped.id),
        *(str(revision.id) for revision in revisions),
        "tenant-g",
        "app-g",
        "global",
        "merchant",
        "m-9",
    ):
        assert value in table, value
    for header in ("Review id", "Revision id", "Namespace type", "Namespace id"):
        assert header in element(page, "thead"), header
    call_command("check")  # related lookups pass admin.E108


def test_the_revisions_list_keeps_namespace_parts_apart():
    # Either part may contain "/", so "a/b" + "c" and "a" + "b/c" must not read alike.
    revisions_admin = admin.site._registry[ReviewRevision]
    first = ReviewRevision(review=Review(namespace_type="a/b", namespace_id="c"))
    second = ReviewRevision(review=Review(namespace_type="a", namespace_id="b/c"))

    assert [revisions_admin.namespace_type(first), revisions_admin.namespace_id(first)] == [
        verbatim_cell("a/b"),
        verbatim_cell("c"),
    ]
    assert [revisions_admin.namespace_type(second), revisions_admin.namespace_id(second)] == [
        verbatim_cell("a"),
        verbatim_cell("b/c"),
    ]


def verbatim_cell(value: str) -> str:
    return f'<span style="white-space: pre-wrap">{value}</span>'


def test_the_revisions_list_shows_namespace_parts_as_sent():
    # The API keeps a namespace as sent, spaces included; the operator copies it into a header.
    revisions_admin = admin.site._registry[ReviewRevision]
    spaced = ReviewRevision(review=Review(namespace_type="shop  eu", namespace_id="<b>m 9</b>"))
    unscoped = ReviewRevision(review=Review(namespace_type=None, namespace_id=None))

    assert revisions_admin.namespace_type(spaced) == verbatim_cell("shop  eu")
    assert revisions_admin.namespace_id(spaced) == verbatim_cell("&lt;b&gt;m 9&lt;/b&gt;")
    assert revisions_admin.namespace_type(unscoped) == verbatim_cell("global")
    assert revisions_admin.namespace_id(unscoped) is None


def test_appended_columns_keep_the_released_sort_indexes():
    media_admin = admin.site._registry[ReviewMedia]
    revisions_admin = admin.site._registry[ReviewRevision]

    assert media_admin.list_display[:7] == (
        "review",
        "kind",
        "status",
        "moderation_status",
        "content_type",
        "size_bytes",
        "created_at",
    )
    assert media_admin.list_display[7:] == ("tenant_id", "application_id")
    assert revisions_admin.list_display[:5] == (
        "review",
        "rating",
        "title",
        "base_version",
        "created_at",
    )


def test_application_settings_show_the_mode_in_effect(console, root_client):
    ApplicationSettings.objects.create(tenant_id="t", application_id="app-null")
    ApplicationSettings.objects.create(
        tenant_id="t", application_id="app-pre", moderation_mode="pre_moderation"
    )
    path = "/admin/entities/applicationsettings/"

    table = element(root_client.get(path).content.decode(), "table", id="result_list")
    assert "auto_publish" in table  # an inherited null reads as the mode that applies

    ascending = root_client.get(path, {"o": "2"}).content.decode()
    descending = root_client.get(path, {"o": "-2"}).content.decode()
    assert row_order(ascending, "app-null", "app-pre") != row_order(
        descending, "app-null", "app-pre"
    )


def test_the_moderation_mode_sorts_by_the_mode_in_effect(console, root_client):
    # Null and empty read as auto_publish, so they sort with it, on PostgreSQL (nulls last) too.
    for application, mode in (
        ("app-null", None),
        ("app-empty", ""),
        ("app-pre", "pre_moderation"),
        ("app-auto", "auto_publish"),
    ):
        ApplicationSettings.objects.create(
            tenant_id="t", application_id=application, moderation_mode=mode
        )
    path = "/admin/entities/applicationsettings/"
    names = ("app-null", "app-empty", "app-pre", "app-auto")

    ascending = row_order(root_client.get(path, {"o": "2"}).content.decode(), *names)
    descending = row_order(root_client.get(path, {"o": "-2"}).content.decode(), *names)

    assert ascending[-1] == "app-pre"
    assert descending[0] == "app-pre"
