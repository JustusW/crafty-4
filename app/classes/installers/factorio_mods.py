"""Factorio mod handling: portal sync, mod-list.json, compatibility check.

* ``sync`` fetches the configured mods (by name, optionally pinned to a
  version) from the mod portal, plus their required dependencies, picking the
  newest release built for the installed Factorio version.
* ``write_mod_list`` keeps ``mods/mod-list.json`` in line with the config.
* ``check_local_mods`` reads the ``info.json`` of every enabled mod in the
  mods directory (portal-downloaded or placed by hand) and reports mods made
  for another Factorio version, or missing dependencies, before the server is
  started. Factorio would otherwise refuse to load and Crafty would restart it
  in a loop.

Mod downloads need a factorio.com username and token (see factorio_secrets).
They go into the request as query parameters, as the portal requires; the
token is registered for log redaction and request errors are re-raised
without the URL.
"""

import re
import json
import hashlib
import logging
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import requests

from app.classes.servers.factorio_secrets import FactorioCredentials, redact

logger = logging.getLogger(__name__)

MOD_PORTAL_URL = "https://mods.factorio.com"
# Shipped with the game; never downloaded.
BUILTIN_MODS = {"base", "core"}
EXPANSION_MODS = ("space-age", "quality", "elevated-rails")
_ZIP_NAME = re.compile(r"^(?P<name>.+)_(?P<version>\d+\.\d+\.\d+)\.zip$")
_DEP = re.compile(
    r"^\s*(?P<prefix>\(\?\)|\?|!|~)?\s*(?P<name>[^<>=]+?)\s*"
    r"(?:(?P<op><=|>=|<|>|=)\s*(?P<version>\d+(?:\.\d+){1,2}))?\s*$"
)


class ModPortalError(Exception):
    """Portal access failed; the message is safe to log and show."""


@dataclass
class ModSpec:
    name: str
    version: str | None = None
    enabled: bool = True

    @classmethod
    def parse(cls, value) -> "ModSpec":
        """Accepts {"name":..., "version":...} or "name" / "name==1.2.3"."""
        if isinstance(value, dict):
            return cls(
                str(value["name"]).strip(),
                (
                    (str(value["version"]).strip() or None)
                    if value.get("version")
                    else None
                ),
                bool(value.get("enabled", True)),
            )
        text = str(value).strip()
        if "==" in text:
            name, version = text.split("==", 1)
            return cls(name.strip(), version.strip() or None)
        return cls(text)


@dataclass
class Dependency:
    name: str
    required: bool
    incompatible: bool = False
    op: str | None = None
    version: str | None = None


@dataclass
class LocalMod:
    name: str
    version: str
    factorio_version: str
    dependencies: list[Dependency]
    path: Path


@dataclass
class SyncReport:
    downloaded: list[str] = field(default_factory=list)
    up_to_date: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def series(version: str) -> str:
    """'2.0.77' -> '2.0'"""
    return ".".join(version.split(".")[:2])


def is_compatible(mod_factorio_version: str, game_version: str) -> bool:
    """A mod loads only on the Factorio major.minor it was made for."""
    return series(mod_factorio_version) == series(game_version)


def parse_dependency(text: str) -> Dependency | None:
    match = _DEP.match(text)
    if not match:
        return None
    prefix = match.group("prefix")
    return Dependency(
        name=match.group("name").strip(),
        required=prefix in (None, "~"),
        incompatible=prefix == "!",
        op=match.group("op"),
        version=match.group("version"),
    )


def _version_satisfies(have: str, op: str | None, want: str | None) -> bool:
    if not op or not want:
        return True
    have_key, want_key = version_key(have), version_key(want)
    return {
        "<": have_key < want_key,
        "<=": have_key <= want_key,
        "=": have_key == want_key,
        ">=": have_key >= want_key,
        ">": have_key > want_key,
    }[op]


# ---------------------------------------------------------------------- local
def read_mod_info(path: Path) -> dict | None:
    """info.json of a mod zip or directory."""
    try:
        if path.is_dir():
            with open(path / "info.json", "r", encoding="utf-8") as file:
                return json.load(file)
        with zipfile.ZipFile(path) as archive:
            for member in archive.namelist():
                parts = member.split("/")
                if len(parts) == 2 and parts[1] == "info.json":
                    return json.loads(archive.read(member).decode("utf-8"))
    except (OSError, ValueError, zipfile.BadZipFile, KeyError):
        return None
    return None


def scan_mods(mods_dir: Path) -> dict[str, list[LocalMod]]:
    """All mods in the mods directory, newest version first per name."""
    found: dict[str, list[LocalMod]] = {}
    if not mods_dir.is_dir():
        return found
    for path in mods_dir.iterdir():
        if path.name.startswith(".") or not (path.suffix == ".zip" or path.is_dir()):
            continue
        info = read_mod_info(path)
        if not info or "name" not in info or "version" not in info:
            continue
        deps = [parse_dependency(d) for d in info.get("dependencies", ["base"])]
        found.setdefault(info["name"], []).append(
            LocalMod(
                name=info["name"],
                version=info["version"],
                factorio_version=str(info.get("factorio_version", "0.0")),
                dependencies=[d for d in deps if d],
                path=path,
            )
        )
    for mods in found.values():
        mods.sort(key=lambda mod: version_key(mod.version), reverse=True)
    return found


def read_mod_list(mods_dir: Path) -> dict[str, bool]:
    try:
        with open(mods_dir / "mod-list.json", "r", encoding="utf-8") as file:
            mods = json.load(file)["mods"]
        return {mod["name"]: bool(mod.get("enabled", True)) for mod in mods}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def write_mod_list(mods_dir: Path, specs: list[ModSpec], expansion_enabled: bool):
    """Update mod-list.json: configured mods as configured, base always on,
    the expansion mods as configured, any other mod keeps its state."""
    mods_dir.mkdir(parents=True, exist_ok=True)
    current = read_mod_list(mods_dir)
    current["base"] = True
    for name in EXPANSION_MODS:
        current[name] = expansion_enabled
    for spec in specs:
        current[spec.name] = spec.enabled
    ordered = ["base", *EXPANSION_MODS]
    ordered += sorted(name for name in current if name not in ordered)
    data = {"mods": [{"name": name, "enabled": current[name]} for name in ordered]}
    tmp = mods_dir / "mod-list.json.tmp"
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(mods_dir / "mod-list.json")


def check_local_mods(mods_dir: Path, game_version: str) -> list[str]:
    """Problems that would stop Factorio from loading the enabled mods."""
    problems = []
    enabled = {name for name, on in read_mod_list(mods_dir).items() if on}
    local = scan_mods(mods_dir)
    present = {name: mods[0] for name, mods in local.items()}
    for name in sorted(enabled):
        if name in BUILTIN_MODS or name in EXPANSION_MODS:
            continue
        mod = present.get(name)
        if mod is None:
            problems.append(f"Mod {name} is enabled but not in the mods folder.")
            continue
        if not is_compatible(mod.factorio_version, game_version):
            problems.append(
                f"Mod {name} {mod.version} is made for Factorio "
                f"{mod.factorio_version}, but the server runs {game_version}. "
                f"Pin Factorio to {series(mod.factorio_version)} or update the mod."
            )
        for dep in mod.dependencies:
            if dep.name in BUILTIN_MODS:
                continue
            dep_on = dep.name in enabled
            if dep.incompatible and dep_on:
                problems.append(f"Mod {name} cannot run together with {dep.name}.")
            elif dep.required and not dep_on:
                problems.append(f"Mod {name} needs {dep.name}, which is not enabled.")
            elif (
                dep.required
                and dep.name in present
                and not _version_satisfies(
                    present[dep.name].version, dep.op, dep.version
                )
            ):
                problems.append(
                    f"Mod {name} needs {dep.name} {dep.op} {dep.version}, "
                    f"found {present[dep.name].version}."
                )
    return problems


# --------------------------------------------------------------------- portal
class ModPortal:
    def __init__(self, session=None, base_url: str = MOD_PORTAL_URL):
        self.session = session or requests.Session()
        self.base_url = base_url.rstrip("/")

    def get_mod(self, name: str) -> dict:
        try:
            response = self.session.get(
                f"{self.base_url}/api/mods/{name}/full", timeout=30
            )
        except requests.RequestException as why:
            raise ModPortalError(
                f"Mod portal unreachable for {name}: {type(why).__name__}"
            ) from None
        if response.status_code == 404:
            raise ModPortalError(f"Mod {name} does not exist on the mod portal.")
        if response.status_code != 200:
            raise ModPortalError(
                f"Mod portal answered {response.status_code} for {name}."
            )
        return response.json()

    def download(
        self, release: dict, credentials: FactorioCredentials, mods_dir: Path
    ) -> Path:
        """Download one release into mods_dir and verify its sha1."""
        file_name = release["file_name"]
        if "/" in file_name or "\\" in file_name or file_name.startswith("."):
            raise ModPortalError(f"Refusing odd mod file name {file_name!r}.")
        url = f"{self.base_url}{release['download_url']}"
        params = {"username": credentials.username, "token": credentials.token}
        target = mods_dir / file_name
        tmp = mods_dir / f".{file_name}.part"
        digest = hashlib.sha1()  # the portal publishes sha1 only
        try:
            with self.session.get(url, params=params, stream=True, timeout=60) as resp:
                if resp.status_code in (401, 403):
                    raise ModPortalError(
                        "The mod portal refused the factorio.com credentials "
                        f"(HTTP {resp.status_code}). Check the token file."
                    )
                if resp.status_code != 200:
                    raise ModPortalError(
                        f"Download of {file_name} failed (HTTP {resp.status_code})."
                    )
                with open(tmp, "wb") as file:
                    for chunk in resp.iter_content(chunk_size=1024 * 256):
                        if chunk:
                            file.write(chunk)
                            digest.update(chunk)
        except requests.RequestException as why:
            tmp.unlink(missing_ok=True)
            # str(why) would contain the URL including the token.
            raise ModPortalError(
                f"Download of {file_name} failed: {type(why).__name__}"
            ) from None
        except ModPortalError:
            tmp.unlink(missing_ok=True)
            raise
        if release.get("sha1") and digest.hexdigest() != release["sha1"]:
            tmp.unlink(missing_ok=True)
            raise ModPortalError(f"Checksum mismatch for {file_name}; discarded.")
        tmp.replace(target)
        return target


def pick_release(mod: dict, game_version: str, pinned: str | None):
    """The release to install, or (None, reason)."""
    releases = mod.get("releases", [])
    name = mod.get("name", "?")
    if pinned:
        for release in releases:
            if release["version"] == pinned:
                fv = release.get("info_json", {}).get("factorio_version", "0.0")
                if not is_compatible(fv, game_version):
                    return None, (
                        f"Mod {name} {pinned} (pinned) is made for Factorio {fv}, "
                        f"but the server runs {game_version}."
                    )
                return release, ""
        return None, f"Mod {name} has no release {pinned} on the portal."
    fitting = [
        r
        for r in releases
        if is_compatible(
            r.get("info_json", {}).get("factorio_version", "0.0"), game_version
        )
    ]
    if not fitting:
        made_for = sorted(
            {r.get("info_json", {}).get("factorio_version", "?") for r in releases}
        )
        newest = releases[-1]["version"] if releases else "none"
        return None, (
            f"Mod {name} has no release for Factorio {series(game_version)} "
            f"(releases are for {', '.join(made_for) or 'nothing'}; newest "
            f"{newest}). Pin Factorio to a matching version or wait for a mod update."
        )
    return max(fitting, key=lambda r: version_key(r["version"])), ""


class ModManager:
    def __init__(self, portal: ModPortal | None = None, notify=None):
        self.portal = portal or ModPortal()
        self.notify = notify or (lambda message: None)

    def sync(
        self,
        mods_dir: Path,
        specs: list[ModSpec],
        game_version: str,
        credentials: FactorioCredentials | None,
        update: bool = True,
        expansion_enabled: bool = True,
    ) -> SyncReport:
        """Fetch configured mods and their required dependencies.

        With ``update=False`` a mod already present in a compatible version is
        kept as is (only missing mods are fetched).
        """
        report = SyncReport()
        mods_dir.mkdir(parents=True, exist_ok=True)
        local = scan_mods(mods_dir)
        queue = [spec for spec in specs if spec.enabled]
        seen: set[str] = set()
        extra_enabled: list[ModSpec] = []
        while queue:
            spec = queue.pop(0)
            if spec.name in seen or spec.name in BUILTIN_MODS:
                continue
            seen.add(spec.name)
            if spec.name in EXPANSION_MODS:
                if not expansion_enabled:
                    report.problems.append(
                        f"A mod needs {spec.name}, but the expansion is disabled."
                    )
                continue
            have = local.get(spec.name, [None])[0]
            if (
                have
                and not update
                and (spec.version in (None, have.version))
                and is_compatible(have.factorio_version, game_version)
            ):
                report.up_to_date.append(f"{spec.name} {have.version}")
                self._queue_deps(have.dependencies, queue, extra_enabled, specs)
                continue
            if credentials is None:
                if have:
                    report.up_to_date.append(
                        f"{spec.name} {have.version} (not checked)"
                    )
                    self._queue_deps(have.dependencies, queue, extra_enabled, specs)
                else:
                    report.problems.append(
                        f"Mod {spec.name} is missing and cannot be downloaded: "
                        "no factorio.com credentials file is configured."
                    )
                continue
            try:
                info = self.portal.get_mod(spec.name)
            except ModPortalError as why:
                report.problems.append(redact(str(why)))
                continue
            release, reason = pick_release(info, game_version, spec.version)
            if release is None:
                report.problems.append(reason)
                continue
            deps = [
                d
                for d in (
                    parse_dependency(t)
                    for t in release.get("info_json", {}).get("dependencies", [])
                )
                if d
            ]
            self._queue_deps(deps, queue, extra_enabled, specs)
            if have and have.version == release["version"]:
                report.up_to_date.append(f"{spec.name} {have.version}")
                continue
            try:
                self.notify(f"Downloading mod {spec.name} {release['version']} ...")
                self.portal.download(release, credentials, mods_dir)
            except ModPortalError as why:
                report.problems.append(redact(str(why)))
                continue
            for old in local.get(spec.name, []):
                if old.path.name != release["file_name"] and old.path.is_file():
                    old.path.unlink()
            report.downloaded.append(f"{spec.name} {release['version']}")
        write_mod_list(mods_dir, specs + extra_enabled, expansion_enabled)
        return report

    @staticmethod
    def _queue_deps(deps, queue, extra_enabled, specs):
        configured = {spec.name for spec in specs}
        for dep in deps:
            if not dep.required or dep.name in BUILTIN_MODS:
                continue
            if dep.name in EXPANSION_MODS:
                queue.append(ModSpec(dep.name))
                continue
            if dep.name not in configured and all(
                spec.name != dep.name for spec in extra_enabled
            ):
                extra_enabled.append(ModSpec(dep.name))
            queue.append(ModSpec(dep.name))


__all__ = [
    "ModSpec",
    "ModManager",
    "ModPortal",
    "ModPortalError",
    "SyncReport",
    "check_local_mods",
    "write_mod_list",
    "pick_release",
    "is_compatible",
]
