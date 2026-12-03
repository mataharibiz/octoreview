"""The root compose.yaml and .env.example: the console's development controls.

See docs/operations.md "Admin console".
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def octoreview_environment() -> dict[str, str]:
    return yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]["octoreview"][
        "environment"
    ]


def test_compose_turns_the_development_controls_on_unless_the_shell_says_otherwise():
    environment = octoreview_environment()
    # Interpolated, like the docs flags: `OCTOREVIEW_ADMIN_DEV_CRUD=false make up` turns them off.
    assert environment["OCTOREVIEW_ADMIN_DEV_CRUD"] == "${OCTOREVIEW_ADMIN_DEV_CRUD:-true}"
    # The controls need both of these as well.
    assert environment["OCTOREVIEW_ADMIN_ENABLED"] == "true"
    assert environment["DJANGO_DEBUG"] == "true"


def test_env_example_documents_the_flag_without_setting_it():
    lines = (ROOT / ".env.example").read_text().splitlines()
    # Compose reads a .env copied from this file for interpolation, so a live line would decide
    # the stack's value; the commented one changes nothing.
    assert "# OCTOREVIEW_ADMIN_DEV_CRUD=false" in lines
    assert not any(re.match(r"\s*OCTOREVIEW_ADMIN_DEV_CRUD\s*=", line) for line in lines)
