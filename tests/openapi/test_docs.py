"""The schema and docs routes (docs/spec.md section 5.4) and the route 404 (section 11)."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.checks import run_checks
from django.http import Http404
from django.test import Client, RequestFactory, override_settings
from drf_spectacular.views import SpectacularRedocView

from octoreview.core.errors import DomainError, NotFoundError, handler404
from octoreview.openapi.views import DOCS_CSP
from tests.openapi.conftest import api_docs

pytestmark = pytest.mark.django_db

OPENAPI = Path(settings.BASE_DIR) / "docs" / "openapi.yaml"
PAGES = ("/api/docs/swagger/", "/api/docs/redoc/")
ROUTES = ("/api/schema/", "/api/docs/", *PAGES)
SIDECAR = "/api/static/drf_spectacular_sidecar/"
REFERENCE = re.compile(r'(?:src|href)="([^"]+)"')
TOKEN = "AbCdEfGhIjK.eyJtIjoiMDEyMzQ1Njc4OSJ9.c2lnbmF0dXJlLXNpZ25hdHVyZS1zaWduYXR1cmUtc2ln"
READ_ONLY_BANNER = "Read-only reference. Most calls need a service key"
TRY_IT_OUT_BANNER = "Try it out sends live requests to this server."
HIDE_AUTH = ".swagger-ui .auth-wrapper, .swagger-ui .authorization__btn { display: none; }"
FALLBACK = "Loading the API reference."


@pytest.fixture
def csrf_client():
    """Django's test client skips CSRF unless asked; the docs routes must not depend on that."""

    return Client(enforce_csrf_checks=True)


def page(client, path, **extra):
    response = client.get(path, **extra)
    assert response.status_code == 200, response.content[:300]
    return response.content.decode()


def assert_envelope(response, status, code):
    assert response.status_code == status
    assert response["Content-Type"] == "application/json"
    body = response.json()["error"]
    assert body["code"] == code
    return body["message"]


# --- /api/schema/ ---------------------------------------------------------------------------


def test_the_schema_is_the_contract_byte_for_byte(client):
    response = client.get("/api/schema/")

    assert response.status_code == 200
    assert response["Content-Type"] == "application/yaml; charset=utf-8"
    assert response.content == OPENAPI.read_bytes()
    assert client.head("/api/schema/").status_code == 200


@pytest.mark.parametrize("method", ["post", "put", "delete"])
def test_the_schema_refuses_other_methods_with_the_json_405(csrf_client, method):
    response = getattr(csrf_client, method)("/api/schema/")

    message = assert_envelope(response, 405, "method_not_allowed")
    assert response["Allow"] == "GET, HEAD"
    assert method.upper() in message
    assert "/api/schema/" in message
    assert "send GET" in message


def test_the_csp_stays_off_the_schema_and_the_api(client):
    assert "Content-Security-Policy" not in client.get("/api/schema/")
    assert "Content-Security-Policy" not in client.get("/api/v1/health/live")


# --- the pages --------------------------------------------------------------------------------


@pytest.mark.parametrize("path", PAGES)
def test_a_page_loads_every_asset_from_this_deployment(client, path):
    response = client.get(path)
    html = response.content.decode()

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/html")
    assert response["Content-Security-Policy"] == DOCS_CSP
    references = REFERENCE.findall(html)
    assert any(ref.startswith(SIDECAR) for ref in references)
    for ref in references:
        assert ref.startswith("/") and not ref.startswith("//"), ref
        if ref.startswith(settings.STATIC_URL):
            assert finders.find(ref.removeprefix(settings.STATIC_URL)), ref
        else:
            assert ref == "/api/schema/", ref
    assert not re.search(r"https?://", html)


def test_swagger_loads_the_contract_with_the_pinned_settings(client):
    html = page(client, "/api/docs/swagger/")

    assert 'url: "/api/schema/"' in html
    assert '"validatorUrl": null' in html
    assert '"persistAuthorization": false' in html
    assert '"queryConfigEnabled": false' in html
    assert "<title>Octoreview API reference (Swagger UI)</title>" in html


def test_redoc_loads_the_contract_without_google_fonts(client):
    html = page(client, "/api/docs/redoc/")

    assert 'Redoc.init("/api/schema/"' in html
    assert "fonts.googleapis.com" not in html
    icon = f'<link rel="icon" href="{SIDECAR}swagger-ui-dist/favicon-32x32.png">'
    assert icon in html
    assert '"downloadFileName": "openapi.yaml"' in html
    assert '<div id="redoc-container"></div>' in html
    assert "<title>Octoreview API reference (Redoc)</title>" in html


# Both states are set explicitly: a developer's shell may export .env.example, which turns the
# flag on.
@override_settings(API_DOCS_TRY_IT_OUT=False)
def test_swagger_is_read_only_by_default(client):
    html = page(client, "/api/docs/swagger/")

    assert '"supportedSubmitMethods": []' in html
    assert READ_ONLY_BANNER in html
    assert TRY_IT_OUT_BANNER not in html
    assert HIDE_AUTH in html


@override_settings(API_DOCS_TRY_IT_OUT=True)
def test_swagger_sends_requests_when_try_it_out_is_on(client):
    html = page(client, "/api/docs/swagger/")

    assert "supportedSubmitMethods" not in html
    assert TRY_IT_OUT_BANNER in html
    assert READ_ONLY_BANNER not in html
    assert HIDE_AUTH not in html


@pytest.mark.parametrize("path", PAGES)
def test_a_page_falls_back_before_its_scripts(client, path):
    html = page(client, path)

    assert FALLBACK in html
    assert 'href="/api/schema/"' in html
    assert html.index(FALLBACK) < html.index("<script src=")
    assert "body:has(#swagger-ui:not(:empty), #redoc-container:not(:empty))" in html


@pytest.mark.parametrize("path", PAGES)
def test_a_reflected_lang_parameter_stays_escaped(client, path):
    html = page(client, path + "?lang=</script><script>")

    assert "</script><script>" not in html


@pytest.mark.parametrize("path", PAGES)
@pytest.mark.parametrize("method", ["options", "post", "delete"])
def test_a_page_refuses_other_methods_with_the_json_405(csrf_client, path, method):
    response = getattr(csrf_client, method)(path)

    message = assert_envelope(response, 405, "method_not_allowed")
    assert response["Allow"] == "GET, HEAD"
    assert message == (
        f"{method.upper()} {path} is not served: docs routes accept GET and HEAD only; send GET."
    )
    assert response["Content-Security-Policy"] == DOCS_CSP
    assert response["Cross-Origin-Opener-Policy"] == "same-origin"


@pytest.mark.parametrize("path", PAGES)
def test_a_client_that_wants_json_gets_the_406_and_its_fix(client, path):
    response = client.get(path, HTTP_ACCEPT="application/json")

    message = assert_envelope(response, 406, "not_acceptable")
    assert message == (
        f"{path} is an HTML page; send Accept: text/html, or GET /api/schema/ for the OpenAPI "
        "document."
    )
    assert "Accept" in response["Vary"]
    assert response["Content-Security-Policy"] == DOCS_CSP
    assert response["Cross-Origin-Opener-Policy"] == "same-origin"
    assert client.get(path, HTTP_ACCEPT="text/html").status_code == 200


@pytest.mark.parametrize("path", PAGES)
def test_a_format_parameter_gets_the_406_and_its_fix(client, path):
    response = client.get(path + "?format=json")

    message = assert_envelope(response, 406, "not_acceptable")
    assert message == (
        f"{path} is an HTML page; remove ?format=, or GET /api/schema/ for the OpenAPI document."
    )
    assert "Accept" in response["Vary"]
    assert response["Content-Security-Policy"] == DOCS_CSP
    assert response["Cross-Origin-Opener-Policy"] == "same-origin"


def test_any_other_page_error_is_the_json_envelope_with_its_headers(client, monkeypatch):
    # A DRF error on a page renders through the HTML renderer by default; it keeps its
    # envelope and its Retry-After instead.
    def busy(self, request, *args, **kwargs):
        raise DomainError("Busy; retry later.", code="too_many_completions", retry_after=7)

    monkeypatch.setattr(SpectacularRedocView, "get", busy)
    response = client.get("/api/docs/redoc/")

    assert assert_envelope(response, 503, "too_many_completions") == "Busy; retry later."
    assert response["Retry-After"] == "7"
    assert response["Allow"] == "GET, HEAD"
    assert response["Content-Security-Policy"] == DOCS_CSP


@pytest.mark.parametrize("path", PAGES)
def test_a_page_sends_vary_coop_and_answers_head(client, path):
    response = client.get(path)

    assert "Accept" in response["Vary"]
    # Upstream's Swagger view sends unsafe-none, for an OAuth2 popup these pages never open.
    assert response["Cross-Origin-Opener-Policy"] == "same-origin"
    assert client.head(path).status_code == 200


# --- redirects -------------------------------------------------------------------------------


def test_the_docs_index_leads_to_redoc(client, csrf_client):
    for method in ("get", "head"):
        response = getattr(client, method)("/api/docs/")
        assert response.status_code == 302
        assert response["Location"] == "/api/docs/redoc/"
    assert_envelope(csrf_client.post("/api/docs/"), 405, "method_not_allowed")


@pytest.mark.parametrize("path", ROUTES)
def test_a_slashless_path_redirects_to_the_slashed_one(client, csrf_client, path):
    bare = path.rstrip("/")
    for method in ("get", "head"):
        response = getattr(client, method)(bare + "?lang=x")
        assert response.status_code == 301
        assert response["Location"] == path + "?lang=x"
    assert_envelope(csrf_client.post(bare), 405, "method_not_allowed")


# --- the off switch --------------------------------------------------------------------------


def test_with_the_docs_off_every_route_is_the_json_404(client):
    with api_docs(False):
        for path in ROUTES:
            for candidate in (path, path.rstrip("/")):
                response = client.get(candidate)
                assert_envelope(response, 404, "not_found")


# --- the route 404 (section 11) ----------------------------------------------------------------


def test_a_path_that_matches_no_route_names_the_path(client):
    message = assert_envelope(client.get("/api/v1/no-such-route"), 404, "not_found")

    assert message.startswith("No route matches /api/v1/no-such-route;")
    assert "docs/spec.md section 5.4" in message


def test_a_missing_resource_keeps_the_resource_message():
    request = RequestFactory().get("/api/v1/reviews/x")
    response = handler404(request, Http404("gone"))

    assert b'"code": "not_found"' in response.content
    assert NotFoundError.message.encode() in response.content


@pytest.mark.parametrize(
    "path, secret",
    [
        ("/api/v1/keys/ocr_0123abcd_secret", "secret"),
        (f"/api/v1/media-files/{TOKEN}/x", TOKEN),
        (f"/api/v1/media-file/{TOKEN}", TOKEN),
    ],
)
def test_the_route_message_redacts_tokens_and_keys(client, path, secret):
    message = assert_envelope(client.get(path), 404, "not_found")

    assert message.startswith("No route matches ")
    assert "<redacted>" in message
    assert secret not in message


def test_the_route_message_reminds_that_ids_are_lowercase(client):
    path = "/api/v1/reviews/0F8FAD5B-D9CB-469F-A165-70867728950E"
    message = assert_envelope(client.get(path), 404, "not_found")

    assert path in message
    assert "lowercase UUIDs" in message


def test_a_missing_static_file_gets_the_static_message(client):
    message = assert_envelope(client.get("/api/static/no-such.js"), 404, "not_found")

    assert message.startswith("No static file at /api/static/no-such.js;")


def test_the_route_message_cuts_a_long_path(client):
    message = assert_envelope(client.get("/api/v1/" + "x" * 500), 404, "not_found")

    assert "x" * 200 not in message
    assert "x" * 150 in message


# --- system checks ----------------------------------------------------------------------------


def check_ids(**kwargs):
    return {message.id for message in run_checks(**kwargs)}


def test_e001_fails_the_boot_without_the_contract(settings, tmp_path):
    settings.BASE_DIR = tmp_path
    assert "octoreview.E001" in check_ids()
    settings.API_DOCS_ENABLED = False
    assert "octoreview.E001" not in check_ids()


def test_w002_warns_about_try_it_out_in_production(settings):
    settings.DEBUG = False
    settings.API_DOCS_TRY_IT_OUT = True
    assert "octoreview.W002" in check_ids(include_deployment_checks=True)
    settings.DEBUG = True
    assert "octoreview.W002" not in check_ids(include_deployment_checks=True)
    settings.DEBUG = False
    settings.API_DOCS_ENABLED = False
    assert "octoreview.W002" not in check_ids(include_deployment_checks=True)


# --- the runtime never imports the dev-only validator -----------------------------------------


GUARD = """
import importlib, sys
import django
django.setup()
import config.urls
from django.urls import resolve
importlib.import_module(resolve("/api/schema/").func.__module__)
if "openapi_spec_validator" in sys.modules:
    print("openapi_spec_validator imported at runtime (dev-only); "
          "keep its import inside contract.check_document")
    sys.exit(1)
"""


def test_the_runtime_does_not_import_the_contract_validator():
    proc = subprocess.run(
        [sys.executable, "-c", GUARD],
        cwd=settings.BASE_DIR,
        env={
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "config.settings_pytest",
            "OCTOREVIEW_API_DOCS_ENABLED": "true",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


# --- the contract's opening (docs/openapi.yaml) -------------------------------------------------

TAG_ORDER = [
    "reviews",
    "media",
    "ratings",
    "entities",
    "settings",
    "revisions",
    "privacy",
    "audit",
    "health",
]


def test_the_contract_lists_its_tags_integrator_first():
    document = yaml.safe_load(OPENAPI.read_text())

    assert [tag["name"] for tag in document["tags"]] == TAG_ORDER
    for tag in document["tags"]:
        assert tag.get("description", "").strip(), tag["name"]
        assert "\n" not in tag["description"].strip(), tag["name"]
    used = {
        name
        for item in document["paths"].values()
        for operation in item.values()
        if isinstance(operation, dict)
        for name in operation.get("tags", [])
    }
    assert used <= set(TAG_ORDER)
