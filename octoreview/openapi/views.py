"""The schema and docs routes (docs/spec.md section 5.4): the contract and two pages that render it.

Adapted from octonomy `82bcd0d` (`octonomy/openapi/views.py`, docs/architecture.md). Octoreview's
`STATIC_URL` is fixed and same-origin, so octonomy's `_static_origin` and the origin branch of its
`_docs_csp` are dropped and the policy is one constant. Added here: a JSON 405 and 406 instead of
DRF's HTML answers, COOP `same-origin`, and Swagger's Try it out switch.

None of this imports `octoreview.openapi.contract`, whose validator is a dev dependency the image
never installs.
"""

from __future__ import annotations

import json
from functools import wraps
from pathlib import Path

from django.conf import settings
from django.http import (
    HttpResponse,
    HttpResponsePermanentRedirect,
    HttpResponseRedirect,
    JsonResponse,
)
from django.urls import reverse
from django.utils.cache import patch_vary_headers
from django.views.decorators.csrf import csrf_exempt
from drf_spectacular.settings import spectacular_settings
from drf_spectacular.views import SpectacularRedocView, SpectacularSwaggerView
from rest_framework.permissions import AllowAny

from octoreview.core.errors import json_error

# The egress policy of both pages. It blocks every third-party host, so a bundle cannot reach one
# even when its own JavaScript tries: Redoc asks for its cdn.redoc.ly logo, which no setting turns
# off; the bundle drops the image when the request fails. 'unsafe-inline' is there because this is
# an egress control, not an XSS one: both upstream pages inline their init scripts, and Redoc
# injects styles at runtime. worker-src and child-src allow blob: for Redoc's search worker.
# Fixed, because STATIC_URL is always same-origin. scripts/docker-smoke.sh restates it on purpose:
# if the two drift, the smoke `docs` step fails, so change both together.
DOCS_CSP = "; ".join(
    [
        "default-src 'self'",
        "base-uri 'self'",
        "form-action 'self'",
        "script-src 'self' 'unsafe-inline'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "font-src 'self' data:",
        "connect-src 'self'",
        "worker-src 'self' blob:",
        "child-src blob:",
    ]
)

ALLOW = "GET, HEAD"


def _method_not_allowed(request) -> JsonResponse:
    response = json_error(
        request,
        "method_not_allowed",
        f"{request.method} {request.path} is not served: docs routes accept GET and HEAD only; "
        "send GET.",
        405,
    )
    response["Allow"] = ALLOW
    return response


def _get_or_head(view):
    """GET and HEAD only, as the JSON envelope says for any other method.

    CSRF-exempt like the local media views (octoreview/api/media.py): no unsafe method is served,
    and without the exemption CsrfViewMiddleware answers a POST with a 403 HTML page before the
    405 envelope.
    """

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.method not in ("GET", "HEAD"):
            return _method_not_allowed(request)
        return view(request, *args, **kwargs)

    return csrf_exempt(wrapper)


@_get_or_head
def openapi_schema(request):
    """The bytes of docs/openapi.yaml, the contract the SDKs vendor (never a generated schema).

    Read per request (67 KB): `manage.py check` (octoreview.E001) refuses to boot without it.
    """

    document = Path(settings.BASE_DIR) / "docs" / "openapi.yaml"
    return HttpResponse(document.read_bytes(), content_type="application/yaml; charset=utf-8")


@_get_or_head
def docs_index(request):
    return HttpResponseRedirect(reverse("redoc"))


@_get_or_head
def docs_slash_redirect(request):
    # The API's own paths have no trailing slash, so a guessed /api/docs should not end in a 404.
    # The query string stays.
    return HttpResponsePermanentRedirect(request.get_full_path(force_append_slash=True))


class SelfContainedDocsMixin:
    """Same-origin assets, the egress CSP, and JSON errors for a docs page.

    The pages render through DRF's TemplateHTMLRenderer, which would answer OPTIONS with its
    metadata through the HTML template (a 500 on Swagger), and every error as text/html.
    """

    http_method_names = ["get", "head"]
    authentication_classes = []
    permission_classes = [AllowAny]

    def dispatch(self, request, *args, **kwargs):
        if request.method.lower() not in self.http_method_names:
            response = _method_not_allowed(request)
        else:
            response = self._json_errors(request, super().dispatch(request, *args, **kwargs))
        # Here, not in finalize_response: the JSON replacements are built after it runs and
        # would lose the headers. Assigned, not defaulted: a proxy's own CSP adds a second
        # policy, and browsers enforce both. Upstream's Swagger view sends COOP unsafe-none for
        # an OAuth2 popup these pages never open.
        response["Content-Security-Policy"] = DOCS_CSP
        response["Cross-Origin-Opener-Policy"] = "same-origin"
        patch_vary_headers(response, ("Accept",))
        return response

    @staticmethod
    def _json_errors(request, response):
        """Answer DRF's errors as the JSON envelope the API sends, not through the HTML renderer.

        A 406 (the client does not accept text/html) and a 404 (DRF's answer to an unknown
        ?format=; these views raise no other 404) become `not_acceptable` with the fix. Any other
        error keeps the envelope octoreview.core.errors.exception_handler already built.
        """

        if not getattr(response, "exception", False):
            return response
        if response.status_code in (404, 406):
            if "format" in request.GET:
                fix = "remove ?format="
            else:
                fix = "send Accept: text/html"
            replacement = json_error(
                request,
                "not_acceptable",
                f"{request.path} is an HTML page; {fix}, or GET /api/schema/ for the OpenAPI "
                "document.",
                406,
            )
        else:
            replacement = JsonResponse(response.data, status=response.status_code)
        for header, value in response.items():
            if header.lower() not in ("content-type", "content-length"):
                replacement[header] = value
        return replacement


class SelfHostedSwaggerView(SelfContainedDocsMixin, SpectacularSwaggerView):
    """Swagger UI, read-only unless OCTOREVIEW_API_DOCS_TRY_IT_OUT is true."""

    url_name = "openapi-schema"
    title = "Octoreview API reference (Swagger UI)"
    template_name = "openapi/swagger_ui.html"

    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        # Read per request, so override_settings works. Service keys stay on the backend
        # (docs/spec.md section 18): unless opted in, Swagger sends no request. Upstream builds
        # the settings value inside get(), and DRF renders it after this returns.
        try_it_out = settings.API_DOCS_TRY_IT_OUT
        if not try_it_out:
            response.data["settings"] = json.dumps(
                {**spectacular_settings.SWAGGER_UI_SETTINGS, "supportedSubmitMethods": []},
                indent=2,
            )
        response.data["try_it_out"] = try_it_out
        return response


class SelfHostedRedocView(SelfContainedDocsMixin, SpectacularRedocView):
    """Redoc with no third-party request: the template drops upstream's Google Fonts links."""

    url_name = "openapi-schema"
    title = "Octoreview API reference (Redoc)"
    template_name = "openapi/redoc.html"
