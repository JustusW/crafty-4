"""Cover the panel's factorio.com credentials form and its API route.

The file is written atomically and is 0600 from the moment it exists; only a
superuser may read the status, save or clear; and the token never comes back
in a response, a page, an audit entry or a log line. The handlers
authenticate a real token against real ``Users`` rows in an in-memory
database, like test_user_credentials.
"""

import json
import logging
import os
import shutil
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock as Mock

import pytest
import tornado.template
import tornado.web
from peewee import SqliteDatabase

from app.classes.models.roles import Roles
from app.classes.models.users import ApiKeys, HelperUsers, UserRoles, Users
from app.classes.servers import factorio_secrets
from app.classes.servers.factorio_secrets import (
    CREDENTIALS_ENV,
    CredentialsError,
    clear_credentials,
    credentials_summary,
    load_credentials,
    save_credentials,
)
from app.classes.shared.authentication import Authentication
from app.classes.shared.translation import Translation
from app.classes.web.routes.api.crafty.config.factorio_credentials import (
    ApiCraftyFactorioCredentialsHandler,
)

ROOT_DIR = Path(__file__).resolve().parents[4]
TEMPLATES = ROOT_DIR / "app" / "frontend" / "templates"
MODELS = [Users, ApiKeys, UserRoles, Roles]
SECRET = "test-secret"
# Placeholders, never real credentials.
FAKE_USER = "example"
FAKE_TOKEN = "dummy-token-0000"
NEW_TOKEN = "dummy-token-0000-replacement"

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")


class Response:
    """Record the status and body the handler finishes with."""

    def __init__(self):
        self.status = None
        self.body = None

    def __call__(self, status, body):
        self.status = status
        self.body = body

    @property
    def refused(self) -> bool:
        return self.status == 403 and self.body["error"] == "NOT_AUTHORIZED"


def add_user(username, superuser=False) -> int:
    return Users.insert(
        {
            Users.username: username,
            Users.superuser: superuser,
            Users.password: "hash",
            Users.valid_tokens_from: datetime.now(timezone.utc) - timedelta(days=1),
        }
    ).execute()


@pytest.fixture(name="users")
def fixture_users():
    """A superuser and a plain user in a fresh in-memory database."""
    database = SqliteDatabase(":memory:")
    with database.bind_ctx(MODELS, bind_refs=False, bind_backrefs=False):
        database.connect()
        database.create_tables(MODELS)
        yield {"admin": add_user("admin", True), "plain": add_user("plain")}
        database.close()


@pytest.fixture(name="creds_file")
def fixture_creds_file(tmp_path, monkeypatch):
    """Point Crafty at a credentials file in a temporary directory."""
    path = tmp_path / "config" / "factorio-credentials.json"
    monkeypatch.setenv(CREDENTIALS_ENV, str(path))
    return path


def build_handler(user_id, body=None):
    authentication = Authentication.__new__(Authentication)
    authentication.secret = SECRET
    token = authentication.generate(user_id, {})

    handler = ApiCraftyFactorioCredentialsHandler.__new__(
        ApiCraftyFactorioCredentialsHandler
    )
    handler.api_key = None
    handler.request = Mock()
    handler.request.path = "/api/v2/crafty/config/factorio_credentials/"
    handler.request.body = json.dumps(body if body is not None else {}).encode()
    handler.request.headers = {"Authorization": f"Bearer {token}"}
    handler.get_query_argument = Mock(return_value=None)
    handler.get_remote_ip = Mock(return_value="127.0.0.1")
    handler.controller = Mock()
    handler.controller.users = Mock(wraps=HelperUsers)
    handler.controller.authentication = authentication
    handler.controller.roles.get_role.return_value = {"role_name": "r"}
    handler.controller.servers.get_authorized_servers.return_value = []
    handler.helper = Mock()
    handler.helper.root_dir = ROOT_DIR
    handler.helper.get_setting.return_value = False  # No forced MFA.
    handler.helper.translation = Translation(handler.helper)
    response = Response()
    handler.finish_json = response
    return handler, response


@pytest.fixture(name="raw_logs")
def fixture_raw_logs(caplog, monkeypatch):
    """Capture every log record at DEBUG with the redaction filter off.

    The filter is a safety net; these tests prove the token is never logged
    in the first place.
    """
    # pylint: disable-next=protected-access
    monkeypatch.setattr(factorio_secrets._FILTER, "filter", lambda record: True)
    caplog.set_level(logging.DEBUG)
    return caplog


def everything_said(handler, response, caplog) -> str:
    """Every text the request produced: response, audit log entries, logs."""
    audit = [
        repr(call) for call in handler.controller.management.add_to_audit_log.mock_calls
    ]
    logs = [record.getMessage() for record in caplog.records]
    logs += [record.exc_text or "" for record in caplog.records]
    return "\n".join([json.dumps(response.body)] + audit + logs + [caplog.text])


# --- the write function ------------------------------------------------------


@posix_only
def test_save_creates_file_0600_even_with_open_umask(tmp_path):
    path = tmp_path / "creds.json"
    old = os.umask(0)
    try:
        save_credentials(path, FAKE_USER, FAKE_TOKEN)
    finally:
        os.umask(old)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "username": FAKE_USER,
        "token": FAKE_TOKEN,
    }


@posix_only
def test_save_never_exposes_a_readable_file(tmp_path, monkeypatch):
    """The data is in a 0600 file before it takes the real name."""
    path = tmp_path / "creds.json"
    path.write_text("{}", encoding="utf-8")
    os.chmod(path, 0o644)
    seen = []
    real_replace = os.replace

    def checking_replace(src, dst):
        seen.append(stat.S_IMODE(os.stat(src).st_mode))
        assert FAKE_TOKEN in Path(src).read_text(encoding="utf-8")
        real_replace(src, dst)

    monkeypatch.setattr(factorio_secrets.os, "replace", checking_replace)
    old = os.umask(0)
    try:
        save_credentials(path, FAKE_USER, FAKE_TOKEN)
    finally:
        os.umask(old)
    assert seen == [0o600]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_save_is_atomic_and_leaves_no_temp_file(tmp_path, monkeypatch):
    path = tmp_path / "creds.json"
    save_credentials(path, FAKE_USER, FAKE_TOKEN)

    def failing_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(factorio_secrets.os, "replace", failing_replace)
    with pytest.raises(OSError):
        save_credentials(path, "someone-else", NEW_TOKEN)
    assert load_credentials(path).username == FAKE_USER
    assert sorted(item.name for item in tmp_path.iterdir()) == ["creds.json"]


def test_empty_token_keeps_the_stored_token(tmp_path):
    path = tmp_path / "creds.json"
    save_credentials(path, FAKE_USER, FAKE_TOKEN)
    save_credentials(path, "renamed-user", "")
    stored = load_credentials(path)
    assert (stored.username, stored.token) == ("renamed-user", FAKE_TOKEN)
    save_credentials(path, "renamed-again", None)
    assert load_credentials(path).token == FAKE_TOKEN


def test_empty_token_without_a_stored_one_is_refused(tmp_path):
    path = tmp_path / "creds.json"
    with pytest.raises(CredentialsError, match="no token is stored"):
        save_credentials(path, FAKE_USER, "")
    assert not path.exists()


@pytest.mark.parametrize(
    "token", ["has space-0000", "short", "x" * 201, "tab\tinside-0000"]
)
def test_bad_token_is_refused_without_quoting_it(tmp_path, token):
    with pytest.raises(CredentialsError) as caught:
        save_credentials(tmp_path / "creds.json", FAKE_USER, token)
    assert token not in str(caught.value)
    assert token.strip() not in str(caught.value)


def test_clear_removes_the_file(tmp_path):
    path = tmp_path / "creds.json"
    save_credentials(path, FAKE_USER, FAKE_TOKEN)
    assert clear_credentials(path) is True
    assert not path.exists()
    assert clear_credentials(path) is False


def test_summary_never_contains_the_token(tmp_path):
    path = tmp_path / "creds.json"
    save_credentials(path, FAKE_USER, FAKE_TOKEN)
    summary = credentials_summary(path)
    assert summary["username"] == FAKE_USER
    assert summary["token_set"] is True
    assert FAKE_TOKEN not in json.dumps(summary)


# --- the API handler ---------------------------------------------------------


@pytest.mark.parametrize("method", ["get", "patch", "delete"])
def test_non_superuser_is_refused(users, creds_file, method):
    save_credentials(creds_file, FAKE_USER, FAKE_TOKEN)
    handler, response = build_handler(
        users["plain"], {"username": "attacker", "token": NEW_TOKEN}
    )

    getattr(handler, method)()

    assert response.refused
    assert FAKE_TOKEN not in json.dumps(response.body)
    stored = load_credentials(creds_file)
    assert (stored.username, stored.token) == (FAKE_USER, FAKE_TOKEN)
    handler.controller.management.add_to_audit_log.assert_not_called()


def test_superuser_saves_and_token_is_never_said(users, creds_file, raw_logs):
    handler, response = build_handler(
        users["admin"], {"username": FAKE_USER, "token": FAKE_TOKEN}
    )

    handler.patch()

    assert response.status == 200, response.body
    assert response.body["data"]["username"] == FAKE_USER
    assert response.body["data"]["token_set"] is True
    stored = load_credentials(creds_file)
    assert (stored.username, stored.token) == (FAKE_USER, FAKE_TOKEN)
    handler.controller.management.add_to_audit_log.assert_called_once()
    assert "stored the factorio.com credentials" in raw_logs.text  # captured
    assert FAKE_TOKEN not in everything_said(handler, response, raw_logs)


def test_get_shows_status_without_token(users, creds_file, raw_logs):
    save_credentials(creds_file, FAKE_USER, FAKE_TOKEN)
    handler, response = build_handler(users["admin"])

    handler.get()

    assert response.status == 200
    assert response.body["data"]["token_set"] is True
    assert response.body["data"]["username"] == FAKE_USER
    assert FAKE_TOKEN not in everything_said(handler, response, raw_logs)


def test_patch_with_empty_token_changes_only_the_username(users, creds_file, raw_logs):
    save_credentials(creds_file, FAKE_USER, FAKE_TOKEN)
    handler, response = build_handler(
        users["admin"], {"username": "renamed-user", "token": ""}
    )

    handler.patch()

    assert response.status == 200, response.body
    stored = load_credentials(creds_file)
    assert (stored.username, stored.token) == ("renamed-user", FAKE_TOKEN)
    assert FAKE_TOKEN not in everything_said(handler, response, raw_logs)


def test_rejected_token_is_not_echoed(users, creds_file, raw_logs):
    bad = "dummy token with spaces 0000"
    handler, response = build_handler(users["admin"], {"username": "x", "token": bad})

    handler.patch()

    assert response.status == 400
    assert not creds_file.exists()
    assert bad not in everything_said(handler, response, raw_logs)


def test_unknown_keys_are_refused(users, creds_file):
    handler, response = build_handler(
        users["admin"], {"username": "x", "token": FAKE_TOKEN, "path": "/etc/x"}
    )

    handler.patch()

    assert response.status == 400
    assert FAKE_TOKEN not in json.dumps(response.body)
    assert not creds_file.exists()


def test_delete_clears_the_file(users, creds_file):
    save_credentials(creds_file, FAKE_USER, FAKE_TOKEN)
    handler, response = build_handler(users["admin"])

    handler.delete()

    assert response.status == 200
    assert response.body["data"]["token_set"] is False
    assert not creds_file.exists()
    handler.controller.management.add_to_audit_log.assert_called_once()


@pytest.mark.parametrize(
    ("headers", "query_token", "checked"),
    [
        ({}, None, True),  # session cookie: XSRF token required
        ({"Authorization": "Bearer x"}, None, False),
        ({}, "x", False),
    ],
)
def test_cookie_requests_need_the_xsrf_token(
    monkeypatch, headers, query_token, checked
):
    calls = []
    monkeypatch.setattr(
        tornado.web.RequestHandler, "check_xsrf_cookie", lambda self: calls.append(1)
    )
    handler = ApiCraftyFactorioCredentialsHandler.__new__(
        ApiCraftyFactorioCredentialsHandler
    )
    handler.request = Mock()
    handler.request.headers = headers
    handler.get_query_argument = Mock(return_value=query_token)

    handler.check_xsrf_cookie()

    assert bool(calls) is checked


# --- the panel page ----------------------------------------------------------


def render_page(tmp_path, summary) -> str:
    """Render the real page template under a minimal base.html."""
    root = tmp_path / "templates"
    (root / "panel").mkdir(parents=True)
    shutil.copy(
        TEMPLATES / "panel" / "factorio_credentials.html",
        root / "panel" / "factorio_credentials.html",
    )
    shutil.copytree(TEMPLATES / "panel" / "parts", root / "panel" / "parts")
    (root / "base.html").write_text(
        "{% block title %}{% end %}{% block meta %}{% end %}"
        "{% block content %}{% end %}{% block js %}{% end %}",
        encoding="utf-8",
    )
    loader = tornado.template.Loader(str(root))
    data = {
        "lang": "en_EN",
        "superuser": True,
        "active_link": "factorio_credentials",
        "factorio_credentials": summary,
    }
    translation = Translation(Mock(root_dir=ROOT_DIR))
    return (
        loader.load("panel/factorio_credentials.html")
        .generate(data=data, translate=translation.translate)
        .decode()
    )


def test_page_never_contains_the_token(tmp_path):
    path = tmp_path / "creds.json"
    save_credentials(path, FAKE_USER, FAKE_TOKEN)

    html = render_page(tmp_path, credentials_summary(path))

    assert FAKE_TOKEN not in html
    assert FAKE_USER in html
    assert 'type="password"' in html
    assert 'id="factorio-token" name="token" value=""' in html
    assert 'id="factorio-credentials-clear"' in html


def test_page_without_credentials_asks_for_a_token(tmp_path):
    html = render_page(tmp_path, credentials_summary(tmp_path / "none.json"))

    assert 'id="factorio-token-replace"' not in html
    assert 'id="factorio-credentials-clear"' not in html
    assert "required" in html.split('id="factorio-token"')[1].split(">")[0]
