"""Factorio mod handling: fake mod portal, zip uploads and the drop folder."""

import json
import zipfile

import pytest

from app.classes.installers.factorio_mods import (
    ModManager,
    ModPortal,
    ModSpec,
    ModZipError,
    check_local_mods,
    is_compatible,
    pick_release,
    process_incoming,
    validate_mod_zip,
    write_mod_list,
)
from app.classes.servers.factorio_secrets import FactorioCredentials
from factorio_fakes import (
    FAKE_TOKEN,
    FAKE_USER,
    FakeResponse,
    FakeSession,
    mod_zip,
    portal_release,
)

PORTAL = "https://mods.test"
HIVE = "Hive_Mind_Reworked"


def make_portal(mods: dict[str, list[tuple[str, str, list | None]]]):
    """mods: name -> [(version, factorio_version, dependencies)]"""
    routes = {}
    for name, releases in mods.items():
        entries = []
        for version, factorio_version, deps in releases:
            data = mod_zip(name, version, factorio_version, deps)
            release = portal_release(name, version, factorio_version, data, deps)
            entries.append(release)
            routes[f"{PORTAL}{release['download_url']}"] = FakeResponse(body=data)
        routes[f"{PORTAL}/api/mods/{name}/full"] = FakeResponse(
            json_data={"name": name, "releases": entries}
        )
    return FakeSession(routes)


def creds():
    return FactorioCredentials(FAKE_USER, FAKE_TOKEN)


def mod_list(mods_dir):
    data = json.loads((mods_dir / "mod-list.json").read_text())
    return {m["name"]: m["enabled"] for m in data["mods"]}


def test_compatibility_is_major_minor():
    assert is_compatible("2.0", "2.0.77")
    assert not is_compatible("2.0", "2.1.25")
    assert not is_compatible("1.1", "2.0.77")


def test_mod_made_for_2_0_is_reported_on_2_1():
    """The case measured on the server: 0.12.1 (factorio_version 2.0) on 2.1.25."""
    mod = {
        "name": HIVE,
        "releases": [
            {"version": "0.12.0", "info_json": {"factorio_version": "2.0"}},
            {"version": "0.12.1", "info_json": {"factorio_version": "2.0"}},
        ],
    }
    release, reason = pick_release(mod, "2.1.25", None)
    assert release is None
    assert "no release for Factorio 2.1" in reason
    assert "0.12.1" in reason
    release, _ = pick_release(mod, "2.0.77", None)
    assert release["version"] == "0.12.1"


def test_sync_downloads_newest_compatible_release_and_dependencies(tmp_path):
    session = make_portal(
        {
            HIVE: [
                ("0.12.0", "2.0", ["base >= 2.0.0", "helper-lib >= 1.0.0"]),
                ("0.13.0", "2.1", ["base >= 2.1.0"]),
            ],
            "helper-lib": [("1.0.0", "2.0", None), ("1.1.0", "2.0", None)],
        }
    )
    manager = ModManager(ModPortal(session, PORTAL))
    mods_dir = tmp_path / "mods"

    report = manager.sync(mods_dir, [ModSpec(HIVE)], "2.0.77", creds())

    assert report.ok, report.problems
    assert sorted(report.downloaded) == [f"{HIVE} 0.12.0", "helper-lib 1.1.0"]
    assert (mods_dir / f"{HIVE}_0.12.0.zip").is_file()
    assert mod_list(mods_dir)[HIVE] is True
    assert mod_list(mods_dir)["helper-lib"] is True
    assert check_local_mods(mods_dir, "2.0.77") == []


def test_pinned_version_is_respected_and_old_versions_replaced(tmp_path):
    session = make_portal({HIVE: [("0.11.2", "2.0", None), ("0.12.1", "2.0", None)]})
    manager = ModManager(ModPortal(session, PORTAL))
    mods_dir = tmp_path / "mods"

    manager.sync(mods_dir, [ModSpec(HIVE, "0.11.2")], "2.0.77", creds())
    assert (mods_dir / f"{HIVE}_0.11.2.zip").is_file()

    manager.sync(mods_dir, [ModSpec(HIVE)], "2.0.77", creds())
    assert (mods_dir / f"{HIVE}_0.12.1.zip").is_file()
    assert not (mods_dir / f"{HIVE}_0.11.2.zip").exists()


def test_incompatible_mod_is_a_clear_problem_not_a_download(tmp_path):
    session = make_portal({HIVE: [("0.12.1", "2.0", None)]})
    manager = ModManager(ModPortal(session, PORTAL))

    report = manager.sync(tmp_path / "mods", [ModSpec(HIVE)], "2.1.25", creds())

    assert not report.ok
    assert "no release for Factorio 2.1" in report.problems[0]
    assert not list((tmp_path / "mods").glob("*.zip"))


def test_checksum_mismatch_is_discarded(tmp_path):
    session = make_portal({HIVE: [("0.12.1", "2.0", None)]})
    url = f"{PORTAL}/download/{HIVE}/0121"
    session.routes[url] = FakeResponse(body=b"tampered")
    manager = ModManager(ModPortal(session, PORTAL))

    report = manager.sync(tmp_path / "mods", [ModSpec(HIVE)], "2.0.77", creds())

    assert "Checksum mismatch" in report.problems[0]
    assert not list((tmp_path / "mods").glob("*.zip"))
    assert not list((tmp_path / "mods").glob(".*.part"))


def test_without_credentials_missing_mods_are_reported(tmp_path):
    manager = ModManager(ModPortal(FakeSession({}), PORTAL))
    report = manager.sync(tmp_path / "mods", [ModSpec(HIVE)], "2.0.77", None)
    assert "no factorio.com credentials" in report.problems[0]


def test_manually_placed_mod_is_used_without_portal(tmp_path):
    mods_dir = tmp_path / "mods"
    mods_dir.mkdir()
    (mods_dir / f"{HIVE}_0.12.1.zip").write_bytes(mod_zip(HIVE, "0.12.1", "2.0"))
    session = FakeSession({})
    manager = ModManager(ModPortal(session, PORTAL))

    report = manager.sync(mods_dir, [ModSpec(HIVE)], "2.0.77", None, update=False)

    assert report.ok
    assert session.calls == []
    assert check_local_mods(mods_dir, "2.0.77") == []
    # ...and the same mod on 2.1 is refused before Factorio would be started
    problems = check_local_mods(mods_dir, "2.1.25")
    assert len(problems) == 1
    assert "made for Factorio 2.0" in problems[0]
    assert "Pin Factorio to 2.0" in problems[0]


def test_missing_dependency_is_reported(tmp_path):
    mods_dir = tmp_path / "mods"
    mods_dir.mkdir()
    (mods_dir / "a_1.0.0.zip").write_bytes(
        mod_zip("a", "1.0.0", "2.0", ["base", "needed-lib >= 1.0.0", "? optional"])
    )
    write_mod_list(mods_dir, [ModSpec("a")], True)

    problems = check_local_mods(mods_dir, "2.0.77")

    assert problems == ["Mod a needs needed-lib, which is not enabled."]


def test_mod_list_keeps_unmanaged_mods_and_sets_expansion(tmp_path):
    mods_dir = tmp_path / "mods"
    mods_dir.mkdir()
    (mods_dir / "mod-list.json").write_text(
        json.dumps(
            {
                "mods": [
                    {"name": "base", "enabled": True},
                    {"name": "x", "enabled": False},
                ]
            }
        )
    )

    write_mod_list(mods_dir, [ModSpec(HIVE)], expansion_enabled=False)

    mods = mod_list(mods_dir)
    assert mods["x"] is False
    assert mods[HIVE] is True
    assert mods["space-age"] is False
    assert mods["base"] is True


def test_modspec_parsing():
    assert ModSpec.parse("name==1.2.3") == ModSpec("name", "1.2.3")
    assert ModSpec.parse(" name ") == ModSpec("name")
    assert ModSpec.parse({"name": "n", "version": None, "enabled": False}) == ModSpec(
        "n", None, False
    )


# ------------------------------------------------------------- zip uploads
def raw_zip(path, files: dict):
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return path


def info(name="m", version="1.0.0", factorio_version="2.0"):
    return json.dumps(
        {"name": name, "version": version, "factorio_version": factorio_version}
    )


def test_valid_zip_passes(tmp_path):
    path = tmp_path / f"{HIVE}_0.12.1.zip"
    path.write_bytes(mod_zip(HIVE, "0.12.1", "2.0"))
    mod = validate_mod_zip(path)
    assert (mod.name, mod.version, mod.factorio_version) == (HIVE, "0.12.1", "2.0")


@pytest.mark.parametrize(
    "file_name, files, reason",
    [
        ("m_1.0.0.zip", {"m_1.0.0/readme.txt": "x"}, "no info.json"),
        ("m_2.0.0.zip", {"m_1.0.0/info.json": info()}, "must be named m_1.0.0.zip"),
        ("m_1.0.0.zip", {"m_1.0.0/info.json": "{broken"}, "not valid JSON"),
        (
            "m_1.0.0.zip",
            {"m_1.0.0/info.json": info(), "other/x.lua": ""},
            "exactly one folder",
        ),
        ("m_1.0.0.zip", {"m/../../evil.lua": "", "m/info.json": info()}, "unsafe"),
        (
            "m_1.0.0.zip",
            {"m/info.json": json.dumps({"name": "m", "version": "1.0.0"})},
            "factorio_version",
        ),
        ("m_1.0.zip", {"m/info.json": info(version="1.0")}, "valid version"),
    ],
)
def test_invalid_zips_are_refused_with_reason(tmp_path, file_name, files, reason):
    path = raw_zip(tmp_path / file_name, files)
    with pytest.raises(ModZipError, match=reason):
        validate_mod_zip(path)


def test_not_a_zip_is_refused(tmp_path):
    path = tmp_path / "m_1.0.0.zip"
    path.write_bytes(b"not a zip")
    with pytest.raises(ModZipError, match="not a readable zip"):
        validate_mod_zip(path)


def test_drop_folder_moves_valid_and_rejects_invalid(tmp_path):
    incoming = tmp_path / "mods-incoming"
    mods_dir = tmp_path / "mods"
    incoming.mkdir()
    mods_dir.mkdir()
    (mods_dir / f"{HIVE}_0.12.0.zip").write_bytes(mod_zip(HIVE, "0.12.0"))
    (incoming / f"{HIVE}_0.12.1.zip").write_bytes(mod_zip(HIVE, "0.12.1"))
    (incoming / "broken.zip").write_bytes(b"nope")
    messages = []

    problems = process_incoming(tmp_path, messages.append)

    assert (mods_dir / f"{HIVE}_0.12.1.zip").is_file()
    assert not (mods_dir / f"{HIVE}_0.12.0.zip").exists()
    # nothing is deleted: the old version and the bad file are kept aside
    assert (incoming / "replaced" / f"{HIVE}_0.12.0.zip").is_file()
    assert (incoming / "rejected" / "broken.zip").is_file()
    assert len(problems) == 1 and "broken.zip" in problems[0]
    assert any("added to mods/" in m for m in messages)


def test_uploaded_zip_is_enabled_unless_configured_off(tmp_path):
    mods_dir = tmp_path / "mods"
    mods_dir.mkdir()
    (mods_dir / "a_1.0.0.zip").write_bytes(mod_zip("a", "1.0.0"))
    (mods_dir / "b_1.0.0.zip").write_bytes(mod_zip("b", "1.0.0"))

    write_mod_list(mods_dir, [ModSpec("b", enabled=False)], True)

    assert mod_list(mods_dir)["a"] is True
    assert mod_list(mods_dir)["b"] is False


def test_invalid_zip_in_mods_folder_is_a_problem(tmp_path):
    mods_dir = tmp_path / "mods"
    mods_dir.mkdir()
    raw_zip(mods_dir / "x_1.0.0.zip", {"x_1.0.0/readme.txt": "no info"})
    problems = check_local_mods(mods_dir, "2.0.77")
    assert problems and "Invalid mod zip" in problems[0]


def test_two_versions_of_one_mod_are_a_problem(tmp_path):
    mods_dir = tmp_path / "mods"
    mods_dir.mkdir()
    (mods_dir / "a_1.0.0.zip").write_bytes(mod_zip("a", "1.0.0"))
    (mods_dir / "a_1.1.0.zip").write_bytes(mod_zip("a", "1.1.0"))
    problems = check_local_mods(mods_dir, "2.0.77")
    assert any("more than once" in p for p in problems)
