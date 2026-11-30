"""Fixtures for the schema and docs routes (docs/spec.md section 5.4)."""

from __future__ import annotations

import contextlib

import pytest
from django.test import override_settings

from tests.conftest import reload_urlconf


@contextlib.contextmanager
def api_docs(enabled: bool):
    """`config/urls.py` adds the docs routes at import time, so toggling the flag reloads it."""

    try:
        with override_settings(API_DOCS_ENABLED=enabled):
            reload_urlconf()
            yield
    finally:
        reload_urlconf()


@pytest.fixture(autouse=True)
def docs_on():
    """Every test here starts with the docs on, whatever the developer's shell exports."""

    with api_docs(True):
        yield
