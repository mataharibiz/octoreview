"""The console's navigation, names and moderation queues (docs/spec.md section 13)."""

from __future__ import annotations

from html.parser import HTMLParser

import pytest
from django.conf import settings
from django.contrib import admin
from django.core.cache import cache
from django.urls import reverse
from django.utils.module_loading import import_string

from octoreview.console.navigation import search_pages
from octoreview.reviews.models import ReviewStatus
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
