"""With the gate closed, the console answers exactly as before the development controls (#83).

`gate_closed_snapshot.json` was recorded on `main` (gate_snapshot.capture) before any of this code
existed. The only addition is `dev_crud_note`, false, on every change form.
"""

import copy
import json
from pathlib import Path

import pytest

from tests.console.gate_snapshot import build_rows, capture

pytestmark = pytest.mark.django_db

BASELINE = json.loads((Path(__file__).parent / "gate_closed_snapshot.json").read_text())


def expected() -> dict:
    data = copy.deepcopy(BASELINE)
    for key, entry in data.items():
        if key == "autocomplete":
            continue
        entry["context_keys"] = sorted([*entry["context_keys"], "dev_crud_note"])
        entry["context_flags"] = dict(
            sorted({**entry["context_flags"], "dev_crud_note": False}.items())
        )
    return data


@pytest.mark.parametrize(
    ("debug", "dev_crud"),
    [(True, False), (False, True), (False, False)],
    ids=["flag-off", "debug-off", "both-off"],
)
def test_gate_closed_console_matches_the_recorded_baseline(
    console, root_client, superuser, make_key, settings, debug, dev_crud
):
    settings.DEBUG = debug
    settings.ADMIN_DEV_CRUD = dev_crud
    rows = build_rows(make_key)
    assert capture(root_client, superuser, rows) == expected()
