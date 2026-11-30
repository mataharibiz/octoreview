"""`make run`: the no-Docker server ignores the shell's DATABASE_URL and PORT (README, Makefile)."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(shutil.which("make") is None, reason="needs make")


def dry_run(*args: str, **extra_env: str) -> str:
    # A shell that exported .env.example, or set PORT for another tool, must not redirect make run.
    env = {**os.environ, "DATABASE_URL": "postgres://nowhere", "PORT": "3000", **extra_env}
    completed = subprocess.run(
        ["make", "--no-print-directory", "-n", "run", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return completed.stdout


def test_make_run_ignores_the_shell_environment():
    out = dry_run()
    assert "env -u DATABASE_URL -u PORT" in out
    assert "127.0.0.1:8000" in out
    assert "postgres://nowhere" not in out
    assert "3000" not in out


def test_make_run_takes_overrides_from_the_command_line():
    out = dry_run("PORT=8001")
    assert "runserver 127.0.0.1:8001" in out
    assert "OCTOREVIEW_PUBLIC_BASE_URL=http://127.0.0.1:8001" in out


def test_make_run_turns_try_it_out_on_unless_the_command_line_says_otherwise():
    assert "OCTOREVIEW_API_DOCS_TRY_IT_OUT=true" in dry_run()
    # The shell's value is ignored, like every make run default (docs/release.md).
    assert "OCTOREVIEW_API_DOCS_TRY_IT_OUT=true" in dry_run(OCTOREVIEW_API_DOCS_TRY_IT_OUT="false")
    assert "OCTOREVIEW_API_DOCS_TRY_IT_OUT=false" in dry_run("OCTOREVIEW_API_DOCS_TRY_IT_OUT=false")


def banner(*args: str, docs_flag: str | None) -> str:
    """Run the banner line of `make -n run` with this interpreter instead of `uv run python`."""

    line = next(line for line in dry_run(*args).splitlines() if "make run: database" in line)
    env = {key: value for key, value in os.environ.items() if key != "OCTOREVIEW_API_DOCS_ENABLED"}
    if docs_flag is not None:
        env["OCTOREVIEW_API_DOCS_ENABLED"] = docs_flag
    completed = subprocess.run(
        line.replace("uv run python", shlex.quote(sys.executable)),
        shell=True,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return completed.stdout


@pytest.mark.parametrize("docs_flag", [None, "", "true", "on"])
def test_the_banner_names_the_docs_url_on_the_chosen_port(docs_flag):
    assert ", docs http://127.0.0.1:8001/api/docs/" in banner("PORT=8001", docs_flag=docs_flag)


@pytest.mark.parametrize("docs_flag", ["false", "0"])
def test_the_banner_leaves_the_docs_out_while_they_are_off(docs_flag):
    out = banner(docs_flag=docs_flag)
    assert "make run: database" in out
    assert "docs" not in out
