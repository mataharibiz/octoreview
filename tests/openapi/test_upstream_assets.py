"""A canary for Dependabot bumps of drf-spectacular and its sidecar (docs/release.md).

The docs pages depend on upstream class names and template blocks. A bump that renames one
fails here, naming what depends on it, instead of shipping a page that shows controls it should
hide or never hides its fallback. It cannot see a bundle that throws at runtime (TODOS DOC-8).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from django.contrib.staticfiles import finders
from django.template.loader import get_template

BUNDLE = "drf_spectacular_sidecar/swagger-ui-dist/swagger-ui-bundle.js"


@pytest.mark.parametrize("name", ["auth-wrapper", "authorization__btn"])
def test_the_swagger_bundle_keeps_the_classes_the_read_only_rule_hides(name):
    bundle = Path(finders.find(BUNDLE)).read_text(encoding="utf-8")

    assert name in bundle, (
        f"{BUNDLE} no longer contains {name!r}: the read-only rule in "
        "octoreview/openapi/templates/openapi/swagger_ui.html hides it; update the rule"
    )


@pytest.mark.parametrize(
    "template, needle, dependent",
    [
        (
            "drf_spectacular/swagger_ui.html",
            "{% block body %}",
            "openapi/swagger_ui.html's body block",
        ),
        (
            "drf_spectacular/swagger_ui.html",
            '<div id="swagger-ui"></div>',
            "the fallback's #swagger-ui hiding rule (openapi/_docs_style.html)",
        ),
        (
            "drf_spectacular/redoc.html",
            '<div id="redoc-container"></div>',
            "the fallback's #redoc-container hiding rule (openapi/_docs_style.html)",
        ),
    ],
)
def test_the_upstream_templates_keep_the_blocks_and_nodes_the_overrides_use(
    template, needle, dependent
):
    source = Path(get_template(template).origin.name).read_text(encoding="utf-8")

    assert needle in source, f"{template} no longer contains {needle!r}; update {dependent}"
