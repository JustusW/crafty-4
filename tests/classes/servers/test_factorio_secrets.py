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
    credentials_status,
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
def test_group_readable_credentials_are_tightened_and_used(tmp_path, caplog):
    """No pseudo-security: a 0644 file is fixed, not refused."""
    path = write_credentials(tmp_path / "creds.json", 0o644)
    caplog.set_level(logging.INFO)

    creds = load_credentials(path)

    assert creds is not None and creds.username == FAKE_USER
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert f"tightened {path} to 0600" in infos
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@posix_only
def test_file_that_cannot_be_tightened_warns_and_is_still_used(
    tmp_path, caplog, monkeypatch
):
    """Owned by someone else: chmod fails, the file is used with a WARNING."""
    path = write_credentials(tmp_path / "creds.json", 0o644)
    real_chmod = os.chmod

    def refuse(target, mode, *args, **kwargs):
        if str(target) == str(path):
            raise PermissionError(1, "Operation not permitted")
        return real_chmod(target, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", refuse)
    caplog.set_level(logging.INFO)

    status = credentials_status(path)

    assert status.credentials is not None and status.problem is None
    assert len(status.notes) == 1
    note = status.notes[0]
    assert "readable by others (mode 0644)" in note
    assert "could not be tightened to 0600 (PermissionError" in note
    assert "it is used anyway" in note
    assert FAKE_TOKEN not in note
    assert any(
        r.levelno == logging.WARNING and "could not be tightened" in r.getMessage()
        for r in caplog.records
    )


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


# ---------------------------------------------- why the credentials are not used
def write_raw(path, text, mode=0o600):
    path.write_text(text)
    os.chmod(path, mode)
    return path


@posix_only
@pytest.mark.parametrize(
    "text, mode, reason",
    [
        (
            f'{{"username": "{FAKE_USER}", "token": "{FAKE_TOKEN}"',
            0o600,
            "is not valid JSON",
        ),
        ('["a list"]', 0o600, "is not a JSON object"),
        (json.dumps({"username": FAKE_USER}), 0o600, "has no 'token'"),
        (json.dumps({"token": FAKE_TOKEN}), 0o600, "has no 'username'"),
        (
            json.dumps({"username": " ", "token": FAKE_TOKEN}),
            0o600,
            "has an empty 'username'",
        ),
    ],
    ids=["invalid-json", "not-object", "no-token", "no-username", "empty"],
)
def test_rejected_file_says_exactly_why(tmp_path, text, mode, reason):
    path = write_raw(tmp_path / "creds.json", text, mode)

    credentials, problem, rejected, _ = credentials_status(path)

    assert credentials is None and rejected
    assert problem == f"the factorio.com credentials file {path} {reason}"
    assert FAKE_TOKEN not in problem


@posix_only
def test_unreadable_file_says_so(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root reads any file")
    path = write_raw(tmp_path / "creds.json", "{}", 0o000)
    _, problem, rejected, _ = credentials_status(path)
    assert rejected
    assert problem.endswith("cannot be read (PermissionError)")


def test_missing_file_is_not_a_rejection(tmp_path):
    _, problem, rejected, _ = credentials_status(tmp_path / "absent.json")
    assert not rejected
    assert problem == (
        f"there is no factorio.com credentials file at {tmp_path / 'absent.json'} "
        "(a superuser sets them in Panel Config > Factorio)"
    )
    assert credentials_status("")[1] == "no factorio.com credentials file is configured"


def make_runtime(tmp_path, creds_file, messages):
    server = tmp_path / "server"
    factorio.write_initial_files(server, name="x", public=True)
    install_fake_game(server, "2.0.77")
    rt = factorio.FactorioRuntime(
        server,
        "srv",
        tmp_path / "config",
        creds_file,
        notify=messages.append,
        popen=FakePopen(),
        mod_manager=ModManager(ModPortal(FakeSession({}), "https://mods.test")),
    )
    command = factorio.build_launch_command(
        factorio.runtime_settings_path(tmp_path / "config", "srv"), 34197
    )
    return server, rt, command


@posix_only
def test_0644_file_keeps_public_listing_on(tmp_path, caplog):
    """The owner's stance: a loose file mode must not switch the listing off.
    The module tightens the file and lists the server."""
    creds_file = write_credentials(tmp_path / "creds.json", 0o644)
    messages = []
    _, rt, command = make_runtime(tmp_path, creds_file, messages)
    caplog.set_level(logging.INFO)

    assert rt.prepare_start(command)

    settings = json.loads(
        factorio.runtime_settings_path(tmp_path / "config", "srv").read_text()
    )
    assert settings["visibility"]["public"] is True
    assert settings["token"] == FAKE_TOKEN
    assert stat.S_IMODE(creds_file.stat().st_mode) == 0o600
    assert not any("Public listing is off" in m for m in messages), messages
    assert not any(m.startswith("WARNING") for m in messages), messages
    assert any(
        f"tightened {creds_file} to 0600" in r.getMessage() for r in caplog.records
    )


@posix_only
def test_invalid_file_names_the_real_reason_in_the_listing_warning(tmp_path, caplog):
    """jim's finding: a rejected file must not be reported as 'not configured',
    and the reason must reach the terminal at WARNING."""
    creds_file = write_raw(tmp_path / "creds.json", json.dumps({"username": "u"}))
    messages = []
    _, rt, command = make_runtime(tmp_path, creds_file, messages)
    caplog.set_level(logging.INFO)

    assert rt.prepare_start(command)

    expected = (
        f"WARNING: Public listing is off: the factorio.com credentials file "
        f"{creds_file} has no 'token'."
    )
    assert any(m.startswith(expected) for m in messages), messages
    assert not any("is configured" in m for m in messages)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("has no 'token'" in r.getMessage() for r in warnings)


def test_public_listing_warning_for_missing_file(tmp_path):
    messages = []
    _, rt, command = make_runtime(tmp_path, tmp_path / "absent.json", messages)
    assert rt.prepare_start(command)
    assert any(
        m.startswith(
            "WARNING: Public listing is off: there is no factorio.com "
            "credentials file at"
        )
        for m in messages
    ), messages


@posix_only
def test_rejected_file_is_reported_even_when_listing_is_off(tmp_path):
    creds_file = write_raw(tmp_path / "creds.json", "{not json", 0o600)
    messages = []
    server, rt, command = make_runtime(tmp_path, creds_file, messages)
    path = server / "config" / "server-settings.json"
    settings = json.loads(path.read_text())
    settings["visibility"]["public"] = False
    path.write_text(json.dumps(settings))

    assert rt.prepare_start(command)

    assert (
        f"WARNING: Credentials not used: the factorio.com credentials file {creds_file} is not valid JSON."
        in messages
    )
    assert not any("Public listing is off" in m for m in messages)


@posix_only
def test_missing_mod_names_the_credentials_reason(tmp_path):
    creds_file = write_raw(tmp_path / "creds.json", "{not json")
    messages = []
    server, rt, _ = make_runtime(tmp_path, creds_file, messages)
    config = json.loads((server / "crafty-factorio.json").read_text())
    config["mods"] = ["some-mod"]
    (server / "crafty-factorio.json").write_text(json.dumps(config))

    rt.update_mods(update=False)

    assert any(
        "some-mod is missing and cannot be downloaded: the factorio.com "
        "credentials file" in m
        and "is not valid JSON" in m
        for m in messages
    ), messages
