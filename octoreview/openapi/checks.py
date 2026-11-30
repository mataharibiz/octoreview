"""System checks for the schema and docs routes (docs/spec.md sections 5.4 and 15)."""

from __future__ import annotations

from pathlib import Path

from django.conf import settings
from django.core.checks import Error, Tags, Warning, register


@register()
def openapi_document_present(app_configs=None, **kwargs):
    """The docs routes serve docs/openapi.yaml, so a boot without it fails with the fix.

    An Error, not deploy-tagged: the image's entrypoint runs `manage.py check` before every
    command, so a missing file stops the boot (and the migrate Job and the CronJobs) instead of
    answering 500 on every /api/schema/ request while a rolling update keeps the old pods serving.
    """

    if not settings.API_DOCS_ENABLED:
        return []
    path = Path(settings.BASE_DIR) / "docs" / "openapi.yaml"
    if path.is_file():
        return []
    return [
        Error(
            f"docs/openapi.yaml not found at {path}; the API docs routes serve it.",
            hint="Ship docs/ in the image, or set OCTOREVIEW_API_DOCS_ENABLED=false.",
            id="octoreview.E001",
        )
    ]


@register(Tags.security, deploy=True)
def try_it_out_in_production(app_configs=None, **kwargs):
    """Try it out on a production server invites pasting a service key into a browser.

    Deploy-tagged and gated on `not DEBUG`, like W001: it shows under `manage.py check --deploy`
    and never in development or compose. SILENCED_SYSTEM_CHECKS is fixed in code, so the hint
    does not offer it.
    """

    if settings.DEBUG or not (settings.API_DOCS_ENABLED and settings.API_DOCS_TRY_IT_OUT):
        return []
    return [
        Warning(
            "OCTOREVIEW_API_DOCS_TRY_IT_OUT is true with DEBUG off: Swagger can send live "
            "requests with a pasted service key.",
            hint="Set it false in production (spec section 22); on a staging server that wants "
            "Try it out, this warning is expected.",
            id="octoreview.W002",
        )
    ]
