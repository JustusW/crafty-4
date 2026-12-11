"""The factorio.com token never reaches a log, a command line or the server
directory."""

import json
import logging
import os
import stat

import pytest
import requests

from app.classes.installers.factorio_mods import ModManager, ModPortal, ModSpec
from app.classes.servers import factorio
from app.classes.servers.factorio_secrets import (
    CredentialsError,
    FactorioCredentials,
    load_credentials,
    redact,
)
from factorio_fakes import (
    FAKE_TOKEN,
    FAKE_USER,
    FakePopen,
    FakeResponse,
    FakeSession,
    install_fake_game,
)

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")


def write_credentials(path, mode=0o600):
    path.write_text(json.dumps({"username": FAKE_USER, "token": FAKE_TOKEN}))
    os.chmod(path, mode)
    return path


def test_repr_hides_token():
    creds = FactorioCredentials(FAKE_USER, FAKE_TOKEN)
    assert FAKE_TOKEN not in repr(creds)
    assert FAKE_TOKEN not in f"{creds}"


def test_launch_command_has_no_secret(tmp_path):
    FactorioCredentials(FAKE_USER, FAKE_TOKEN)
    command = factorio.build_launch_command(
        factorio.runtime_settings_path(tmp_path, "srv"), 34197
    )
    assert FAKE_TOKEN not in command
    assert FAKE_USER not in command


@posix_only
def test_token_goes_only_to_private_file_outside_server_dir(tmp_path):
    server = tmp_path / "server"
    factorio.write_initial_files(server, name="Open server", public=True)
    creds = load_credentials(write_credentials(tmp_path / "creds.json"))
    target = factorio.runtime_settings_path(tmp_path / "config", "srv")

    warnings = factorio.render_runtime_settings(server, target, creds)

    assert warnings == []
    data = json.loads(target.read_text())
    assert data["token"] == FAKE_TOKEN
    assert data["visibility"]["public"] is True
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    for path in server.rglob("*"):
        if path.is_file():
            assert FAKE_TOKEN not in path.read_text(errors="ignore"), path


def test_settings_path_inside_server_dir_never_gets_token(tmp_path):
    server = tmp_path / "server"
    factorio.write_initial_files(server, name="x", public=True)
    creds = FactorioCredentials(FAKE_USER, FAKE_TOKEN)
    target = server / "config" / "runtime.json"

    warnings = factorio.render_runtime_settings(server, target, creds)

    assert FAKE_TOKEN not in target.read_text()
    assert json.loads(target.read_text())["visibility"]["public"] is False
    assert "inside the server directory" in warnings[0]


def test_without_credentials_server_runs_unlisted(tmp_path):
    server = tmp_path / "server"
    factorio.write_initial_files(server, name="x", public=True)
    target = tmp_path / "config" / "s.json"
    warnings = factorio.render_runtime_settings(server, target, None)
    assert json.loads(target.read_text())["visibility"]["public"] is False
    assert "no factorio.com credentials" in warnings[0]


def test_token_in_editable_settings_is_dropped(tmp_path):
    server = tmp_path / "server"
    factorio.write_initial_files(server, name="x")
    path = server / "config" / "server-settings.json"
    data = json.loads(path.read_text())
    data["token"] = "someone-elses-token"
    path.write_text(json.dumps(data))
    target = tmp_path / "config" / "s.json"
    factorio.render_runtime_settings(server, target, None)
    assert "someone-elses-token" not in target.read_text()


@posix_only
def test_group_readable_credentials_are_refused(tmp_path):
    path = write_credentials(tmp_path / "creds.json", 0o644)
    with pytest.raises(CredentialsError, match="chmod 600") as err:
        load_credentials(path)
    assert FAKE_TOKEN not in str(err.value)


def test_malformed_credentials_do_not_echo_content(tmp_path):
    path = tmp_path / "creds.json"
    path.write_text(f'{{"username": "u", "token": "{FAKE_TOKEN}"')  # broken JSON
    os.chmod(path, 0o600)
    with pytest.raises(CredentialsError) as err:
        load_credentials(path)
    assert FAKE_TOKEN not in str(err.value)


def test_missing_credentials_file_is_not_an_error(tmp_path):
    assert load_credentials(tmp_path / "absent.json") is None
    assert load_credentials("") is None


def test_logs_are_redacted(caplog):
    FactorioCredentials(FAKE_USER, FAKE_TOKEN)
    handler = logging.StreamHandler()
    logging.getLogger().addHandler(handler)
    try:
        # re-register so the new handler gets the filter, as Crafty's handlers do
        FactorioCredentials(FAKE_USER, FAKE_TOKEN)
        caplog.set_level(logging.DEBUG)
        logging.getLogger("urllib3.connectionpool").debug(
            '"GET /download/x?username=%s&token=%s HTTP/1.1" 302', FAKE_USER, FAKE_TOKEN
        )
        logging.getLogger("anything").info("token is " + FAKE_TOKEN)
    finally:
        logging.getLogger().removeHandler(handler)
    assert FAKE_TOKEN not in caplog.text
    assert "***" in caplog.text
    assert redact(f"x{FAKE_TOKEN}x") == "x***x"


def test_download_errors_do_not_carry_the_url(tmp_path, caplog):
    url = "https://mods.test/download/m/1"
    leaky = requests.ConnectionError(
        f"Max retries exceeded with url: {url}?username={FAKE_USER}&token={FAKE_TOKEN}"
    )
    session = FakeSession(
        {
            "https://mods.test/api/mods/m/full": FakeResponse(
                json_data={
                    "name": "m",
                    "releases": [
                        {
                            "version": "1.0.0",
                            "file_name": "m_1.0.0.zip",
                            "download_url": "/download/m/1",
                            "sha1": "0",
                            "info_json": {"factorio_version": "2.0"},
                        }
                    ],
                }
            ),
            url: leaky,
        }
    )
    manager = ModManager(ModPortal(session, "https://mods.test"))
    caplog.set_level(logging.DEBUG)

    report = manager.sync(
        tmp_path / "mods",
        [ModSpec("m")],
        "2.0.77",
        FactorioCredentials(FAKE_USER, FAKE_TOKEN),
    )

    assert "ConnectionError" in report.problems[0]
    assert FAKE_TOKEN not in " ".join(report.problems)
    assert FAKE_TOKEN not in caplog.text
    # the token travels only as a request parameter, never in the URL string
    download = [c for c in session.calls if c["url"] == url][0]
    assert FAKE_TOKEN not in download["url"]
    assert download["params"]["token"] == FAKE_TOKEN


@posix_only
def test_prepare_start_never_writes_token_into_server_dir(tmp_path):
    server = tmp_path / "server"
    factorio.write_initial_files(server, name="x", public=True)
    install_fake_game(server, "2.0.77")
    creds_file = write_credentials(tmp_path / "creds.json")

    rt = factorio.FactorioRuntime(
        server,
        "srv",
        tmp_path / "config",
        creds_file,
        popen=FakePopen(),
        mod_manager=ModManager(ModPortal(FakeSession({}), "https://mods.test")),
    )
    command = factorio.build_launch_command(
        factorio.runtime_settings_path(tmp_path / "config", "srv"), 34197
    )
    assert rt.prepare_start(command)
    for path in server.rglob("*"):
        if path.is_file():
            assert FAKE_TOKEN not in path.read_bytes().decode(errors="ignore"), path
    assert FAKE_TOKEN not in command
