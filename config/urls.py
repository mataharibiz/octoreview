from django.conf import settings
from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("api/v1/", include("octoreview.api.urls")),
]

# The schema and the docs pages (docs/spec.md section 5.4), outside /api/v1 and the contract.
# When the flag is off the routes do not exist, so they answer the JSON 404. Each route also gets
# its slashless twin, a 301 to the slashed path, so a new docs route cannot miss its redirect.
if settings.API_DOCS_ENABLED:
    from octoreview.openapi import views as docs

    DOCS_ROUTES = [
        ("api/schema/", docs.openapi_schema, "openapi-schema"),
        ("api/docs/", docs.docs_index, "docs-index"),
        ("api/docs/swagger/", docs.SelfHostedSwaggerView.as_view(), "swagger-ui"),
        ("api/docs/redoc/", docs.SelfHostedRedocView.as_view(), "redoc"),
    ]
    for route, view, name in DOCS_ROUTES:
        urlpatterns.append(path(route, view, name=name))
        urlpatterns.append(path(route.rstrip("/"), docs.docs_slash_redirect))

# The optional operator console (docs/operations.md "Admin console"). When the flag is off the
# route does not exist, so /admin/ answers the API's JSON 404.
if settings.ADMIN_ENABLED:
    urlpatterns.insert(0, path("admin/", admin.site.urls))

handler404 = "octoreview.core.errors.handler404"
handler500 = "octoreview.core.errors.handler500"
