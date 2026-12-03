"""`make run` and its helpers: the no-Docker server ignores the shell's DATABASE_URL and PORT, and
mounts the console with its development controls (README, Makefile, docs/operations.md)."""

from __future__ import annotations

import os
import pty
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(shutil.which("make") is None, reason="needs make")


# Unset in a fresh shell; pytest's own DJANGO_SETTINGS_MODULE would point manage.py elsewhere.
CONSOLE_FLAGS = ("OCTOREVIEW_ADMIN_", "DJANGO_SUPERUSER_", "DJANGO_SETTINGS_MODULE")


def shell_env(**extra_env: str) -> dict[str, str]:
    # A shell that exported .env.example, or set PORT for another tool, must not redirect make run.
    env = {key: value for key, value in os.environ.items() if not key.startswith(CONSOLE_FLAGS)}
    return {**env, "DATABASE_URL": "postgres://nowhere", "PORT": "3000", **extra_env}


def dry_run(*args: str, target: str = "run", **extra_env: str) -> str:
    completed = subprocess.run(
        ["make", "--no-print-directory", "-n", target, *args],
        cwd=ROOT,
        env=shell_env(**extra_env),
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


def banner(*args: str, docs_flag: str | None = None, **extra_env: str) -> str:
    """Run the banner line of `make -n run` with this interpreter instead of `uv run python`."""

    out = dry_run(*args, **extra_env)
    line = next(line for line in out.splitlines() if "make run: database" in line)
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


def test_make_run_mounts_the_console_with_its_development_controls():
    out = dry_run()
    assert "OCTOREVIEW_ADMIN_ENABLED=true" in out
    assert "OCTOREVIEW_ADMIN_DEV_CRUD=true" in out


@pytest.mark.parametrize("flag", ["OCTOREVIEW_ADMIN_ENABLED", "OCTOREVIEW_ADMIN_DEV_CRUD"])
def test_a_console_flag_turns_off_from_the_command_line_or_the_environment(flag):
    # Unlike the other make run defaults, an exported opt-out counts, as it does for make up.
    assert f"{flag}=false" in dry_run(f"{flag}=false")
    assert f"{flag}=false" in dry_run(**{flag: "false"})
    # The command line still wins, and an empty value is no opt-out (env_bool reads it as unset).
    assert f"{flag}=true" in dry_run(f"{flag}=true", **{flag: "false"})
    assert f"{flag}=true" in dry_run(**{flag: ""})


CONSOLE_ON = (
    "Console: http://127.0.0.1:8001/admin/ (development controls on; first time: make superuser)"
)
CONTROLS_OFF = "development controls off: OCTOREVIEW_ADMIN_DEV_CRUD or DJANGO_DEBUG is false"


def test_the_banner_names_the_console_and_make_superuser():
    assert CONSOLE_ON in banner("PORT=8001")


@pytest.mark.parametrize(
    ("args", "extra_env"),
    [
        (("DJANGO_DEBUG=false",), {}),
        (("OCTOREVIEW_ADMIN_DEV_CRUD=false",), {}),
        ((), {"OCTOREVIEW_ADMIN_DEV_CRUD": "false"}),
    ],
)
def test_the_banner_says_when_the_development_controls_are_off(args, extra_env):
    line = f"Console: http://127.0.0.1:8000/admin/ ({CONTROLS_OFF}; first time: make superuser)"
    assert line in banner(*args, **extra_env)


def test_the_banner_hint_names_the_database_url_without_printing_it():
    out = banner("DATABASE_URL=postgres://reviewer:s3cret@db.internal:5432/octoreview")
    assert "first time: make superuser with the same DATABASE_URL)" in out
    assert "s3cret" not in out
    assert "reviewer" not in out


@pytest.mark.parametrize(
    ("args", "extra_env"),
    [(("OCTOREVIEW_ADMIN_ENABLED=false",), {}), ((), {"OCTOREVIEW_ADMIN_ENABLED": "false"})],
)
def test_the_banner_leaves_the_console_out_while_it_is_unmounted(args, extra_env):
    out = banner(*args, **extra_env)
    assert "make run: database" in out
    assert "Console" not in out


def test_make_superuser_writes_to_make_runs_database():
    out = dry_run(target="superuser")
    # One line per shell command: the createsuperuser branches continue over several lines.
    lines = out.replace("\\\n", " ").splitlines()
    database = next(i for i, line in enumerate(lines) if "make superuser: database" in line)
    migrate = next(i for i, line in enumerate(lines) if "manage.py migrate --noinput" in line)
    create = next(i for i, line in enumerate(lines) if "manage.py createsuperuser" in line)
    assert database < migrate < create
    for index in (database, migrate, create):
        assert "env -u DATABASE_URL -u PORT" in lines[index]
    assert "postgres://nowhere" not in out
    assert "DATABASE_URL='sqlite:///other.sqlite3'" in dry_run(
        "DATABASE_URL=sqlite:///other.sqlite3", target="superuser"
    )


def test_make_cleanup_media_runs_under_make_runs_environment():
    out = dry_run(target="cleanup-media")
    line = next(line for line in out.splitlines() if "manage.py cleanup_media" in line)
    assert line.startswith("env -u DATABASE_URL -u PORT")
    assert "OCTOREVIEW_STORAGE_LOCATION_ID=local-dev" in line
    assert "postgres://nowhere" not in out


def test_make_dev_env_names_the_console_when_the_stack_serves_it():
    out = dry_run(target="dev-env")
    assert '"$base/admin/"' in out
    assert (
        "Console: $base/admin/ (first time: docker compose exec octoreview python manage.py "
        "createsuperuser)"
    ) in out


needs_uv = pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")


def superuser(database: Path, *, stdin, **extra_env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["make", "--no-print-directory", "superuser", f"DATABASE_URL=sqlite:///{database}"],
        cwd=ROOT,
        env=shell_env(**extra_env),
        stdin=stdin,
        capture_output=True,
        text=True,
        timeout=180,
    )


@needs_uv
def test_make_superuser_without_a_terminal_or_password_refuses(tmp_path):
    database = tmp_path / "db.sqlite3"
    completed = superuser(database, stdin=subprocess.DEVNULL)
    assert completed.returncode != 0
    assert "export DJANGO_SUPERUSER_PASSWORD" in completed.stderr
    # It stops before migrate, so there is no database, let alone a user.
    assert not database.exists()


@needs_uv
def test_make_superuser_creates_a_login_from_the_environment(tmp_path):
    database = tmp_path / "db.sqlite3"
    first = superuser(
        database,
        stdin=subprocess.DEVNULL,
        DJANGO_SUPERUSER_USERNAME="console-1",
        DJANGO_SUPERUSER_EMAIL="console-1@example.com",
        DJANGO_SUPERUSER_PASSWORD="first-pass-9417",
    )
    assert first.returncode == 0, first.stderr
    assert f"make superuser: database sqlite ({database})" in first.stdout
    # With a terminal and the password set it still runs --noinput: no prompt to hang on.
    controller, terminal = pty.openpty()
    try:
        second = superuser(
            database,
            stdin=terminal,
            DJANGO_SUPERUSER_USERNAME="console-2",
            DJANGO_SUPERUSER_PASSWORD="second-pass-2731",
        )
    finally:
        os.close(terminal)
        os.close(controller)
    assert second.returncode == 0, second.stderr
    check = (
        "from django.contrib.auth import authenticate; "
        "users = [authenticate(username=n, password=p) for n, p in "
        "[('console-1', 'first-pass-9417'), ('console-2', 'second-pass-2731')]]; "
        "print([(u.username, u.email, u.is_superuser, u.is_active) for u in users])"
    )
    # Log in against the same database, under the same environment make superuser used.
    out = dry_run(f"DATABASE_URL=sqlite:///{database}", target="superuser")
    migrate = next(line for line in out.splitlines() if "migrate --noinput" in line)
    run_env = migrate.replace("uv run python manage.py migrate --noinput", "")
    result = subprocess.run(
        f"{run_env} {shlex.quote(sys.executable)} manage.py shell -c {shlex.quote(check)}",
        shell=True,
        cwd=ROOT,
        env=shell_env(),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert result.stdout.strip().splitlines()[-1] == (
        "[('console-1', 'console-1@example.com', True, True), "
        "('console-2', 'admin@example.com', True, True)]"
    )
