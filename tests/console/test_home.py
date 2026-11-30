"""The console home links to the API docs pages while their routes exist (docs/spec.md 13)."""

from __future__ import annotations

import pytest
from django.test import override_settings

from tests.conftest import reload_urlconf
from tests.openapi.conftest import api_docs

pytestmark = pytest.mark.django_db

REDOC = '<a href="/api/docs/redoc/">Read the API reference (Redoc)</a>'
SWAGGER = '<a href="/api/docs/swagger/">Explore endpoints (Swagger UI)</a>'


def test_the_home_page_links_the_docs_while_they_are_on(console, root_client):
    with api_docs(True):
        html = root_client.get("/admin/").content.decode()

    assert 'aria-labelledby="api-reference"' in html
    assert ">API reference</h2>" in html
    assert REDOC in html
    assert SWAGGER in html
    assert 'target="_blank"' not in html
    # No site dropdown: the brand still links to the console home.
    site_name = html[html.index('id="site-name"') :]
    assert '<a href="/admin/">' in site_name[: site_name.index("</div>")]


def test_the_home_page_drops_the_section_with_the_docs_off(console, root_client):
    with api_docs(False):
        response = root_client.get("/admin/")

    assert response.status_code == 200
    assert "api-reference" not in response.content.decode()


def test_the_home_page_follows_the_routes_not_the_setting(console, root_client):
    with api_docs(False):
        with override_settings(API_DOCS_ENABLED=True):
            # The URLconf was built with the docs off; the setting now says on.
            response = root_client.get("/admin/")

    assert response.status_code == 200
    assert "api-reference" not in response.content.decode()
    reload_urlconf()
