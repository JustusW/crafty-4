"""Fakes shared by the Factorio module tests: an HTTP session, a headless
archive, mod zips and a Factorio process that only creates save files."""

import io
import json
import tarfile
import zipfile
import hashlib
from pathlib import Path

import requests

# A placeholder, never a real credential.
FAKE_TOKEN = "fake-token-0123456789abcdef"
FAKE_USER = "example-user"


class FakeResponse:
    def __init__(self, status_code=200, body=b"", json_data=None):
        self.status_code = status_code
        self._body = body
        self._json = json_data

    @property
    def text(self):
        return self._body.decode("utf-8")

    def json(self):
        if self._json is not None:
            return self._json
        return json.loads(self._body)

    def iter_content(self, chunk_size=1):
        for start in range(0, len(self._body), chunk_size):
            yield self._body[start : start + chunk_size]

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeSession:
    """Maps URL -> FakeResponse (or an exception to raise). Records calls."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, params=None, stream=False, timeout=None):
        self.calls.append({"url": url, "params": params})
        route = self.routes.get(url)
        if route is None:
            return FakeResponse(404, b"not found")
        if isinstance(route, Exception):
            raise route
        if callable(route):
            return route(url, params)
        return route


def headless_archive(version: str, extra_members=None) -> bytes:
    """A tar.xz shaped like factorio-headless_linux_<version>.tar.xz."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:xz") as tar:
        files = {
            "factorio/bin/x64/factorio": b"#!/bin/sh\necho fake factorio\n",
            "factorio/data/base/info.json": json.dumps(
                {"name": "base", "version": version}
            ).encode(),
            "factorio/data/map-gen-settings.example.json": b'{"seed": null}',
            "factorio/data/map-settings.example.json": b"{}",
        }
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
        for info, data in extra_members or []:
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return buffer.getvalue()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def mod_zip(name, version, factorio_version="2.0", dependencies=None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            f"{name}_{version}/info.json",
            json.dumps(
                {
                    "name": name,
                    "version": version,
                    "factorio_version": factorio_version,
                    "dependencies": dependencies or ["base >= 2.0.0"],
                }
            ),
        )
    return buffer.getvalue()


def portal_release(name, version, factorio_version, data, dependencies=None):
    return {
        "version": version,
        "file_name": f"{name}_{version}.zip",
        "download_url": f"/download/{name}/{version.replace('.', '')}",
        "sha1": sha1(data),
        "info_json": {
            "factorio_version": factorio_version,
            "dependencies": dependencies or ["base >= 2.0.0"],
        },
    }


def install_fake_game(server_path: Path, version: str):
    """Lay out an installed Factorio without the installer."""
    base = server_path / "factorio" / "data" / "base"
    base.mkdir(parents=True, exist_ok=True)
    (base / "info.json").write_text(json.dumps({"name": "base", "version": version}))
    exe = server_path / "factorio" / "bin" / "x64" / "factorio"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_text("#!/bin/sh\n")


class FakeProcess:
    def __init__(self, lines, code):
        self.stdout = iter(lines)
        self._code = code

    def wait(self):
        return self._code


class FakePopen:
    """Stands in for subprocess.Popen when Factorio is asked to --create."""

    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def __call__(self, args, cwd=None, **kwargs):
        self.calls.append(list(args))
        if self.fail:
            return FakeProcess(["Error: something broke"], 1)
        save = Path(cwd, args[args.index("--create") + 1])
        save.parent.mkdir(parents=True, exist_ok=True)
        save.write_bytes(b"fake save")
        return FakeProcess(["Creating map", "Map saved"], 0)
