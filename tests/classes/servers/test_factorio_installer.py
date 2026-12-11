"""Factorio headless installer against a fake factorio.com."""

import tarfile

import pytest

from app.classes.installers.factorio import (
    FactorioInstallError,
    FactorioInstaller,
)
from factorio_fakes import FakeResponse, FakeSession, headless_archive, sha256

BASE = "https://factorio.test"


def make_session(archives: dict[str, bytes], bad_sum_for=None, stable="2.1.25"):
    sums = []
    routes = {
        f"{BASE}/api/latest-releases": FakeResponse(
            json_data={
                "stable": {"headless": stable},
                "experimental": {"headless": "2.1.27"},
            }
        ),
    }
    for version, data in archives.items():
        digest = "0" * 64 if version == bad_sum_for else sha256(data)
        sums.append(f"{digest}  factorio-headless_linux_{version}.tar.xz")
        routes[f"{BASE}/get-download/{version}/headless/linux64"] = FakeResponse(
            body=data
        )
    sums.append(f"{'a' * 64}  factorio-headless_linux-arm64_2.0.77.tar.xz")
    routes[f"{BASE}/download/sha256sums/"] = FakeResponse(body="\n".join(sums).encode())
    return FakeSession(routes)


@pytest.fixture
def archives():
    return {v: headless_archive(v) for v in ("2.0.76", "2.0.77", "2.1.25")}


def test_series_pin_picks_newest_patch(archives):
    installer = FactorioInstaller(make_session(archives), BASE)
    assert installer.resolve_version("2.0") == "2.0.77"
    assert installer.resolve_version("2.0.76") == "2.0.76"
    assert installer.resolve_version("stable") == "2.1.25"
    assert installer.resolve_version("experimental") == "2.1.27"


@pytest.mark.parametrize("spec", ["1.9", "2.0.99", "nightly; rm -rf /"])
def test_unknown_or_bad_pins_are_refused(archives, spec):
    installer = FactorioInstaller(make_session(archives), BASE)
    with pytest.raises(FactorioInstallError):
        installer.resolve_version(spec)


def test_install_verifies_and_extracts(tmp_path, archives):
    messages = []
    installer = FactorioInstaller(make_session(archives), BASE, messages.append)

    version = installer.install(tmp_path, "2.0")

    assert version == "2.0.77"
    assert FactorioInstaller.installed_version(tmp_path) == "2.0.77"
    exe = tmp_path / "factorio" / "bin" / "x64" / "factorio"
    assert exe.is_file()
    # example configs are references only: never active map settings
    assert (
        tmp_path / "config" / "examples" / "map-gen-settings.example.json"
    ).is_file()
    assert not (tmp_path / "config" / "map-gen-settings.json").exists()
    assert not (tmp_path / ".factorio-download.tar.xz").exists()
    assert any("verified" in m for m in messages)


def test_update_keeps_saves_mods_and_configs(tmp_path, archives):
    session = make_session(archives)
    FactorioInstaller(session, BASE).install(tmp_path, "2.0.76")
    (tmp_path / "saves").mkdir()
    (tmp_path / "saves" / "map.zip").write_bytes(b"map")
    (tmp_path / "config" / "map-gen-settings.json").write_text('{"mine": 1}')

    FactorioInstaller(session, BASE).install(tmp_path, "2.0.77")

    assert FactorioInstaller.installed_version(tmp_path) == "2.0.77"
    assert (tmp_path / "saves" / "map.zip").read_bytes() == b"map"
    assert (tmp_path / "config" / "map-gen-settings.json").read_text() == '{"mine": 1}'


def test_checksum_mismatch_leaves_current_install(tmp_path, archives):
    FactorioInstaller(make_session(archives), BASE).install(tmp_path, "2.0.76")
    bad = make_session(archives, bad_sum_for="2.0.77")

    with pytest.raises(FactorioInstallError, match="Checksum mismatch"):
        FactorioInstaller(bad, BASE).install(tmp_path, "2.0.77")

    assert FactorioInstaller.installed_version(tmp_path) == "2.0.76"
    assert not (tmp_path / ".factorio-download.tar.xz").exists()


def test_same_version_is_not_downloaded_again(tmp_path, archives):
    session = make_session(archives)
    FactorioInstaller(session, BASE).install(tmp_path, "2.0.77")
    session.calls.clear()

    FactorioInstaller(session, BASE).install(tmp_path, "2.0.77")

    assert not any("get-download" in call["url"] for call in session.calls)


def test_archive_with_path_traversal_is_refused(tmp_path):
    evil = tarfile.TarInfo("../escaped.txt")
    evil.size = 0
    data = headless_archive("2.0.77", extra_members=[(evil, b"")])
    session = make_session({"2.0.77": data})

    with pytest.raises(FactorioInstallError, match="Unsafe path"):
        FactorioInstaller(session, BASE).install(tmp_path / "srv", "2.0.77")

    assert not (tmp_path / "escaped.txt").exists()
