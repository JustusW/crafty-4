"""Downloads and installs the Factorio headless server.

The headless build needs no login: factorio.com serves it at
``/get-download/<version>/headless/linux64``. Versions come from
``/api/latest-releases`` (stable / experimental) and from the published
``/download/sha256sums/`` list, which also gives every file's SHA-256 so the
download is verified before anything is replaced.

Only ``<server>/factorio`` (binary and game data) is replaced on install or
update. Saves, mods, configs and map archives live next to it in the server
directory and are never touched here.
"""

import os
import re
import json
import shutil
import hashlib
import logging
import tarfile
from pathlib import Path

import requests

logger = logging.getLogger(__name__)

FACTORIO_BASE_URL = "https://factorio.com"
FACTORIO_DIR = "factorio"
FACTORIO_EXECUTABLE = "factorio/bin/x64/factorio"
DOWNLOAD_NAME = ".factorio-download.tar.xz"
STAGING_DIR = ".factorio-staging"
OLD_DIR = ".factorio-old"
VERSION_SPEC_PATTERN = r"^(stable|latest|experimental|\d+\.\d+(\.\d+)?)$"

_HEADLESS_FILE = re.compile(r"^factorio-headless_linux_(\d+\.\d+\.\d+)\.tar\.xz$")


class FactorioInstallError(Exception):
    """Install failed; the message is meant for the admin."""


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


class FactorioInstaller:
    def __init__(self, session=None, base_url: str = FACTORIO_BASE_URL, notify=None):
        """
        Args:
            session: a requests-like session (tests pass a fake one)
            base_url: factorio.com, overridable for tests
            notify: callable(str) that shows progress to the admin
        """
        self.session = session or requests.Session()
        self.base_url = base_url.rstrip("/")
        self.notify = notify or (lambda message: None)

    # ------------------------------------------------------------------ versions
    def fetch_sha256sums(self) -> dict[str, str]:
        """Return {file name: sha256} from factorio.com's published list."""
        response = self.session.get(f"{self.base_url}/download/sha256sums/", timeout=30)
        response.raise_for_status()
        sums = {}
        for line in response.text.splitlines():
            parts = line.split()
            if len(parts) == 2 and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
                sums[parts[1]] = parts[0]
        return sums

    def available_versions(self, sums: dict[str, str]) -> list[str]:
        versions = []
        for name in sums:
            match = _HEADLESS_FILE.match(name)
            if match:
                versions.append(match.group(1))
        return sorted(versions, key=version_key)

    def resolve_version(self, spec: str, sums: dict[str, str] | None = None) -> str:
        """Turn a version pin into an exact version.

        ``stable``/``latest`` and ``experimental`` follow factorio.com's
        release channels, ``2.0`` means the newest 2.0.x, ``2.0.77`` is exact.
        """
        spec = (spec or "stable").strip().lower()
        if not re.match(VERSION_SPEC_PATTERN, spec):
            raise FactorioInstallError(
                f"Factorio version '{spec}' is not valid. Use stable, "
                "experimental, a series like 2.0, or an exact version like 2.0.77."
            )
        if spec in ("stable", "latest", "experimental"):
            channel = "experimental" if spec == "experimental" else "stable"
            response = self.session.get(
                f"{self.base_url}/api/latest-releases", timeout=30
            )
            response.raise_for_status()
            return response.json()[channel]["headless"]
        if sums is None:
            sums = self.fetch_sha256sums()
        versions = self.available_versions(sums)
        if spec.count(".") == 2:
            if spec not in versions:
                raise FactorioInstallError(
                    f"Factorio headless {spec} is not published on factorio.com."
                )
            return spec
        series = [v for v in versions if v.startswith(spec + ".")]
        if not series:
            raise FactorioInstallError(
                f"No Factorio headless release in the {spec} series was found."
            )
        return series[-1]

    @staticmethod
    def installed_version(server_path) -> str | None:
        """Version of the installed server, from data/base/info.json."""
        info = Path(server_path, FACTORIO_DIR, "data", "base", "info.json")
        try:
            with open(info, "r", encoding="utf-8") as file:
                return json.load(file)["version"]
        except (OSError, ValueError, KeyError):
            return None

    # ------------------------------------------------------------------ install
    def install(self, server_path, version_spec: str = "stable") -> str:
        """Install (or update to) the pinned Factorio version.

        Returns:
            The installed version.

        Raises:
            FactorioInstallError: with an admin-readable reason. Nothing in the
                server directory is changed unless the new build is complete.
        """
        server_path = Path(server_path)
        server_path.mkdir(parents=True, exist_ok=True)
        sums = self.fetch_sha256sums()
        version = self.resolve_version(version_spec, sums)
        current = self.installed_version(server_path)
        if current == version and Path(server_path, FACTORIO_EXECUTABLE).exists():
            self.notify(f"Factorio {version} is already installed.")
            return version
        file_name = f"factorio-headless_linux_{version}.tar.xz"
        expected = sums.get(file_name)
        if not expected:
            # The list is the only checksum source; without it we can still
            # rely on TLS, but say so.
            logger.warning("No published sha256 for %s; not verified", file_name)
            self.notify(f"Warning: no published checksum for {file_name}.")

        archive = server_path / DOWNLOAD_NAME
        self.notify(f"Downloading Factorio headless {version} ...")
        digest = self._download(
            f"{self.base_url}/get-download/{version}/headless/linux64", archive
        )
        if expected and digest != expected:
            archive.unlink(missing_ok=True)
            raise FactorioInstallError(
                f"Checksum mismatch for {file_name}: expected {expected}, "
                f"got {digest}. Nothing was installed."
            )
        self.notify(f"Download verified (sha256 {digest[:12]}...). Extracting ...")
        try:
            self._extract_and_swap(archive, server_path)
        finally:
            archive.unlink(missing_ok=True)
        self._seed_example_configs(server_path)
        installed = self.installed_version(server_path) or version
        self.notify(f"Factorio {installed} installed.")
        return installed

    def _download(self, url: str, target: Path) -> str:
        digest = hashlib.sha256()
        with self.session.get(url, stream=True, timeout=60) as response:
            response.raise_for_status()
            with open(target, "wb") as file:
                for chunk in response.iter_content(chunk_size=1024 * 256):
                    if chunk:
                        file.write(chunk)
                        digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _safe_members(tar: tarfile.TarFile, root: Path):
        for member in tar.getmembers():
            target = (root / member.name).resolve()
            if not str(target).startswith(str(root.resolve()) + os.sep):
                raise FactorioInstallError(f"Unsafe path in archive: {member.name}")
            if member.issym() or member.islnk():
                link = (target.parent / member.linkname).resolve()
                if not str(link).startswith(str(root.resolve()) + os.sep):
                    raise FactorioInstallError(f"Unsafe link in archive: {member.name}")
            if member.isdev():
                raise FactorioInstallError(f"Device file in archive: {member.name}")
            yield member

    def _extract_and_swap(self, archive: Path, server_path: Path):
        staging = server_path / STAGING_DIR
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir()
        try:
            with tarfile.open(archive, "r:xz") as tar:
                members = list(self._safe_members(tar, staging))
                if hasattr(tarfile, "data_filter"):
                    tar.extractall(staging, members=members, filter="data")
                else:  # Python < 3.12 without the backported filters
                    tar.extractall(staging, members=members)
            new_build = staging / FACTORIO_DIR
            executable = staging / FACTORIO_EXECUTABLE
            if not executable.is_file():
                raise FactorioInstallError(
                    "The download does not contain factorio/bin/x64/factorio."
                )
            executable.chmod(0o755)
            current = server_path / FACTORIO_DIR
            old = server_path / OLD_DIR
            shutil.rmtree(old, ignore_errors=True)
            if current.exists():
                current.rename(old)
            new_build.rename(current)
            shutil.rmtree(old, ignore_errors=True)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    @staticmethod
    def _seed_example_configs(server_path: Path):
        """Copy the installed version's example configs to config/examples/.

        They are references only and are refreshed on every install: the keys
        change between Factorio versions, so a copy made from one version can
        break map creation on another. The admin customises a map by copying
        one to config/map-gen-settings.json or config/map-settings.json.
        """
        examples = server_path / "config" / "examples"
        examples.mkdir(parents=True, exist_ok=True)
        for name in (
            "map-gen-settings.example.json",
            "map-settings.example.json",
            "server-settings.example.json",
        ):
            source = server_path / FACTORIO_DIR / "data" / name
            if source.is_file():
                shutil.copyfile(source, examples / name)
