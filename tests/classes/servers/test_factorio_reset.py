"""Factorio start preparation and the map reset, with a fake process."""

import datetime
import json

import pytest

from app.classes.installers.factorio_mods import ModManager, ModPortal
from app.classes.servers import factorio
from app.classes.servers.factorio import FactorioError, FactorioRuntime
from factorio_fakes import FakePopen, FakeSession, install_fake_game, mod_zip

HIVE = "Hive_Mind_Reworked"


class Clock:
    def __init__(self):
        self.value = datetime.datetime(2026, 12, 7, 6, 0, 0)

    def __call__(self):
        self.value += datetime.timedelta(minutes=1)
        return self.value


class FakeServer:
    """Crafty's start/stop as seen by the reset."""

    def __init__(self, running=True, stops=True):
        self.running = running
        self.stops = stops
        self.events = []

    def is_running(self):
        return self.running

    def stop(self):
        self.events.append("stop")
        if self.stops:
            self.running = False

    def start(self):
        self.events.append("start")
        self.running = True


@pytest.fixture
def server(tmp_path):
    path = tmp_path / "server"
    factorio.write_initial_files(path, name="Test", factorio_version="2.0")
    install_fake_game(path, "2.0.77")
    return path


def runtime(server, tmp_path, popen=None, messages=None):
    return FactorioRuntime(
        server,
        "srv-1",
        tmp_path / "crafty-config",
        tmp_path / "no-credentials.json",
        notify=(messages if messages is not None else []).append,
        mod_manager=ModManager(ModPortal(FakeSession({}), "https://mods.test")),
        popen=popen or FakePopen(),
        now=Clock(),
    )


def command(tmp_path):
    return factorio.build_launch_command(
        factorio.runtime_settings_path(tmp_path / "crafty-config", "srv-1"), 34197
    )


def test_first_start_creates_a_map_and_settings(server, tmp_path):
    popen = FakePopen()
    rt = runtime(server, tmp_path, popen)

    assert rt.prepare_start(command(tmp_path)) is True

    assert len(rt.saves()) == 1
    create = popen.calls[0]
    assert "--create" in create
    assert "--map-gen-seed" in create
    ini = (server / "config" / "config.ini").read_text()
    assert f"write-data={server.resolve().as_posix()}" in ini
    settings = factorio.runtime_settings_path(tmp_path / "crafty-config", "srv-1")
    assert json.loads(settings.read_text())["name"] == "Test"


def test_second_start_keeps_the_map(server, tmp_path):
    popen = FakePopen()
    rt = runtime(server, tmp_path, popen)
    rt.prepare_start(command(tmp_path))
    rt.prepare_start(command(tmp_path))
    assert len(popen.calls) == 1


def test_reset_archives_creates_new_map_and_restarts(server, tmp_path):
    rt = runtime(server, tmp_path)
    rt.prepare_start(command(tmp_path))
    first_map = rt.saves()[0].name
    (server / "saves" / "_autosave1.zip").write_bytes(b"auto")
    srv = FakeServer(running=True)

    rt.map_reset(srv.is_running, srv.stop, srv.start)

    assert srv.events == ["stop", "start"]
    archives = list((server / "map-archive").iterdir())
    assert len(archives) == 1
    assert sorted(p.name for p in archives[0].iterdir()) == [
        "_autosave1.zip",
        first_map,
    ]
    assert len(rt.saves()) == 1 and rt.saves()[0].name != first_map


def test_archives_are_kept_across_resets(server, tmp_path):
    rt = runtime(server, tmp_path)
    rt.prepare_start(command(tmp_path))
    for _ in range(3):
        srv = FakeServer(running=False)
        rt.map_reset(srv.is_running, srv.stop, srv.start)
        assert srv.events == []  # a stopped server stays stopped
    assert len(list((server / "map-archive").iterdir())) == 3


def test_reset_aborts_if_server_does_not_stop(server, tmp_path):
    rt = runtime(server, tmp_path)
    rt.prepare_start(command(tmp_path))
    srv = FakeServer(running=True, stops=False)

    with pytest.raises(FactorioError, match="did not stop"):
        rt.map_reset(srv.is_running, srv.stop, srv.start)

    assert len(rt.saves()) == 1
    assert not list((server / "map-archive").iterdir())


def test_failed_map_creation_is_reported(server, tmp_path):
    messages = []
    rt = runtime(server, tmp_path, FakePopen(fail=True), messages)
    assert rt.prepare_start(command(tmp_path)) is False
    assert any("Map creation failed" in m for m in messages)
    assert any("something broke" in m for m in messages)


def test_incompatible_mod_blocks_start_without_crash_loop(server, tmp_path):
    """Factorio 2.1 with a 2.0 mod: refuse to start, say why, create nothing."""
    install_fake_game(server, "2.1.25")
    (server / "mods" / f"{HIVE}_0.12.1.zip").write_bytes(mod_zip(HIVE, "0.12.1", "2.0"))
    config = json.loads((server / "crafty-factorio.json").read_text())
    config["mods"] = [{"name": HIVE, "version": None}]
    (server / "crafty-factorio.json").write_text(json.dumps(config))
    messages = []
    popen = FakePopen()
    rt = runtime(server, tmp_path, popen, messages)

    assert rt.prepare_start(command(tmp_path)) is False

    assert popen.calls == []
    assert any("made for Factorio 2.0" in m for m in messages)


def test_reset_with_mod_problem_archives_but_does_not_restart(server, tmp_path):
    rt = runtime(server, tmp_path)
    rt.prepare_start(command(tmp_path))
    install_fake_game(server, "2.1.25")
    (server / "mods" / f"{HIVE}_0.12.1.zip").write_bytes(mod_zip(HIVE, "0.12.1", "2.0"))
    factorio.write_mod_list(server / "mods", [factorio.ModSpec(HIVE)], True)
    srv = FakeServer(running=True)

    with pytest.raises(FactorioError, match="mod problems"):
        rt.map_reset(srv.is_running, srv.stop, srv.start)

    assert srv.events == ["stop"]
    assert len(list((server / "map-archive").iterdir())) == 1
    assert rt.saves() == []


def test_missing_install_is_explained(tmp_path):
    path = tmp_path / "bare"
    factorio.write_initial_files(path, name="x")
    messages = []
    rt = runtime(path, tmp_path, messages=messages)
    assert rt.prepare_start(command(tmp_path)) is False
    assert any("not installed" in m for m in messages)


def test_dropped_zip_is_taken_in_at_start(server, tmp_path):
    (server / "mods-incoming" / f"{HIVE}_0.12.1.zip").write_bytes(
        mod_zip(HIVE, "0.12.1", "2.0")
    )
    rt = runtime(server, tmp_path)

    assert rt.prepare_start(command(tmp_path)) is True

    assert (server / "mods" / f"{HIVE}_0.12.1.zip").is_file()
    mods = json.loads((server / "mods" / "mod-list.json").read_text())["mods"]
    assert {"name": HIVE, "enabled": True} in mods


def test_broken_upload_blocks_start_with_reason(server, tmp_path):
    (server / "mods" / "broken_1.0.0.zip").write_bytes(b"not a zip")
    messages = []
    popen = FakePopen()
    rt = runtime(server, tmp_path, popen, messages)

    assert rt.prepare_start(command(tmp_path)) is False
    assert popen.calls == []
    assert any("not a readable zip" in m for m in messages)


def test_reset_done_is_said_before_the_restart(server, tmp_path):
    """jim's finding: the message must not land inside the new process's output."""
    timeline = []
    rt = runtime(server, tmp_path, messages=timeline)
    rt.prepare_start(command(tmp_path))
    srv = FakeServer(running=True)
    srv.start = lambda: timeline.append("<start>")

    rt.map_reset(srv.is_running, srv.stop, srv.start)

    assert timeline[-2:] == ["Map reset done; starting the server.", "<start>"]


def test_reset_of_stopped_server_says_it_stays_stopped(server, tmp_path):
    messages = []
    rt = runtime(server, tmp_path, messages=messages)
    rt.prepare_start(command(tmp_path))
    srv = FakeServer(running=False)
    rt.map_reset(srv.is_running, srv.stop, srv.start)
    assert messages[-1] == "Map reset done; the server was stopped and stays stopped."


def test_header_shows_version_and_listing_text(server):
    """Instead of 'Unable To Connect': the installed version and the
    name/description from config/server-settings.json."""
    path = server / "config" / "server-settings.json"
    settings = json.loads(path.read_text())
    settings["description"] = "Hive Mind weekly"
    path.write_text(json.dumps(settings))

    info = factorio.status_info(server)

    assert info == {
        "server_version": "Factorio 2.0.77",
        "server_description": "Test - Hive Mind weekly",
    }


def test_header_without_install_falls_back(tmp_path):
    info = factorio.status_info(tmp_path)
    assert info == {"server_version": False, "server_description": False}
