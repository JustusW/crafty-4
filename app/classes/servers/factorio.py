"""Factorio-specific server logic for Crafty.

Server directory layout (``<server>`` is Crafty's server directory)::

    <server>/factorio/                 headless build, replaced on update
    <server>/config/config.ini         Factorio paths (write-data = <server>)
    <server>/config/server-settings.json   name, description, visibility, ...
    <server>/config/map-gen-settings.json  optional map generation for new maps
    <server>/config/map-settings.json      optional map settings for new maps
    <server>/config/examples/          the installed version's examples (refreshed
                                       on every install; copy one to customise)
    <server>/crafty-factorio.json      module settings: version pin, mods, reset
    <server>/saves/                    the current map (+ autosaves)
    <server>/mods/                     mods and mod-list.json (upload zips here)
    <server>/mods-incoming/            drop folder: zips are validated, then
                                       moved to mods/ (rejected/, replaced/)
    <server>/map-archive/<timestamp>/  every map a reset replaced (kept forever)
    <server>/factorio-current.log      Factorio's log (Crafty's log file)

The admin's factorio.com token is never written into ``<server>``: the
server-settings file Factorio actually reads is rendered at start-up into a
private file outside the server directory (default
``app/config/factorio/<server id>/server-settings.json``, mode 600), and only
its path is on the command line.
"""

import os
import json
import shlex
import random
import shutil
import logging
import datetime
import subprocess
from pathlib import Path

from app.classes.installers.factorio import FACTORIO_EXECUTABLE, FactorioInstaller
from app.classes.installers.factorio_mods import (
    INCOMING_DIR,
    ModManager,
    ModSpec,
    check_local_mods,
    process_incoming,
    write_mod_list,
)
from app.classes.servers.factorio_secrets import (
    credentials_status,
    redact,
)

logger = logging.getLogger(__name__)

MODULE_CONFIG = "crafty-factorio.json"
CONFIG_DIR = "config"
SAVES_DIR = "saves"
MODS_DIR = "mods"
ARCHIVE_DIR = "map-archive"
LOG_FILE = "./factorio-current.log"
STOP_COMMAND = "/quit"
DEFAULT_PORT = 34197
DEFAULT_RESET_CRON = "0 6 * * 1"  # Mondays 06:00 (Crafty's timezone)
MOD_UPDATE_POLICIES = ("on_reset", "on_start", "manual")

DEFAULT_MODULE_CONFIG = {
    # stable | experimental | "2.0" (newest 2.0.x) | "2.0.77" (exact)
    "factorio_version": "stable",
    # [{"name": "Hive_Mind_Reworked", "version": null, "enabled": true}]
    "mods": [],
    # on_reset: mods update at each map reset (and on demand);
    # on_start: also at every start; manual: only on demand.
    "mod_update_policy": "on_reset",
    # space-age, quality, elevated-rails
    "expansion_enabled": True,
    "reset": {
        # a fresh random seed for every new map (else map-gen-settings' seed)
        "new_seed": True,
    },
}

DEFAULT_SERVER_SETTINGS = {
    "name": "Factorio server",
    "description": "",
    "tags": [],
    "max_players": 0,
    "visibility": {"public": True, "lan": True},
    "require_user_verification": True,
    "max_upload_in_kilobytes_per_second": 0,
    "max_upload_slots": 5,
    "minimum_latency_in_ticks": 0,
    "max_heartbeats_per_second": 60,
    "ignore_player_limit_for_returning_players": False,
    "allow_commands": "admins-only",
    "autosave_interval": 10,
    "autosave_slots": 5,
    "afk_autokick_interval": 0,
    "auto_pause": True,
    "auto_pause_when_players_connect": False,
    "only_admins_can_pause_the_game": True,
    "autosave_only_on_server": True,
    "non_blocking_saving": False,
    "game_password": "",
}

# Keys that must never come from the editable server-settings.json.
_SECRET_KEYS = ("username", "password", "token")


class FactorioError(Exception):
    """Admin-readable failure of a Factorio operation."""


# ---------------------------------------------------------------- config files
def _read_json(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as file:
            return json.load(file)
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data, mode: int | None = None):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    if mode is not None:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2)
        os.chmod(tmp, mode)
    else:
        with open(tmp, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2)
    tmp.replace(path)


def load_module_config(server_path) -> dict:
    data = _read_json(Path(server_path, MODULE_CONFIG), {})
    config = json.loads(json.dumps(DEFAULT_MODULE_CONFIG))
    if isinstance(data, dict):
        reset = data.pop("reset", {})
        config.update(data)
        if isinstance(reset, dict):
            config["reset"].update(reset)
    if config["mod_update_policy"] not in MOD_UPDATE_POLICIES:
        config["mod_update_policy"] = "on_reset"
    return config


def mod_specs(config: dict) -> list[ModSpec]:
    specs = []
    for item in config.get("mods", []):
        try:
            spec = ModSpec.parse(item)
        except (KeyError, TypeError, AttributeError):
            continue
        if spec.name:
            specs.append(spec)
    return specs


def write_initial_files(
    server_path,
    *,
    name: str,
    description: str = "",
    max_players: int = 0,
    public: bool = True,
    game_password: str = "",
    factorio_version: str = "stable",
    mods=None,
    expansion_enabled: bool = True,
    new_seed: bool = True,
):
    """Write the module config and server-settings.json for a new server.
    Existing files are kept (an import or re-run must not clobber them)."""
    server_path = Path(server_path)
    for folder in (CONFIG_DIR, SAVES_DIR, MODS_DIR, ARCHIVE_DIR, INCOMING_DIR):
        (server_path / folder).mkdir(parents=True, exist_ok=True)
    module_path = server_path / MODULE_CONFIG
    if not module_path.exists():
        config = json.loads(json.dumps(DEFAULT_MODULE_CONFIG))
        config["factorio_version"] = factorio_version or "stable"
        config["mods"] = [
            {"name": s.name, "version": s.version, "enabled": s.enabled}
            for s in (ModSpec.parse(m) for m in (mods or []))
            if s.name
        ]
        config["expansion_enabled"] = bool(expansion_enabled)
        config["reset"]["new_seed"] = bool(new_seed)
        _write_json(module_path, config)
    settings_path = server_path / CONFIG_DIR / "server-settings.json"
    if not settings_path.exists():
        settings = json.loads(json.dumps(DEFAULT_SERVER_SETTINGS))
        settings["name"] = name
        settings["description"] = description
        settings["max_players"] = int(max_players or 0)
        settings["visibility"]["public"] = bool(public)
        settings["game_password"] = game_password or ""
        _write_json(settings_path, settings)
    config = load_module_config(server_path)
    write_mod_list(
        server_path / MODS_DIR, mod_specs(config), config["expansion_enabled"]
    )


def write_config_ini(server_path):
    """Point Factorio's write-data at the server directory (rewritten on every
    start so a moved server directory keeps working)."""
    server_path = Path(server_path).resolve()
    ini = (
        "; generated by Crafty on every start - edits are overwritten\n"
        "[path]\n"
        "read-data=__PATH__executable__/../../data\n"
        f"write-data={server_path.as_posix()}\n"
    )
    target = server_path / CONFIG_DIR / "config.ini"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(ini, encoding="utf-8")


def runtime_settings_path(config_dir, server_id) -> Path:
    return Path(config_dir, "factorio", str(server_id), "server-settings.json")


def build_launch_command(runtime_settings: Path, port: int, bind: str = "") -> str:
    """The command Crafty stores and runs. No secret is ever part of it."""
    parts = [
        f"./{FACTORIO_EXECUTABLE}",
        "-c",
        f"./{CONFIG_DIR}/config.ini",
        "--start-server-load-latest",
        "--server-settings",
        str(Path(runtime_settings).as_posix()),
        "--port",
        str(int(port)),
    ]
    if bind:
        parts += ["--bind", bind]
    return shlex.join(parts)


def settings_path_from_command(command: str) -> Path | None:
    try:
        args = shlex.split(command)
    except ValueError:
        return None
    for index, arg in enumerate(args[:-1]):
        if arg == "--server-settings":
            return Path(args[index + 1])
    return None


def render_runtime_settings(
    server_path,
    target: Path,
    credentials,
    credentials_problem: str | None = None,
) -> list[str]:
    """Write the settings Factorio reads: the editable server-settings.json plus
    the admin's credentials (only if the target is outside the server
    directory). Returns warnings for the console.

    Args:
        credentials_problem: why there are no credentials (see
            factorio_secrets.credentials_status), used in the warnings
    """
    server_path = Path(server_path).resolve()
    warnings = []
    settings = _read_json(server_path / CONFIG_DIR / "server-settings.json", None)
    if not isinstance(settings, dict):
        settings = json.loads(json.dumps(DEFAULT_SERVER_SETTINGS))
        warnings.append(
            "config/server-settings.json is missing or invalid; using defaults."
        )
    for key in _SECRET_KEYS:
        if key in settings:
            settings.pop(key)
            warnings.append(
                f"config/server-settings.json contains '{key}'; ignored. "
                "Credentials belong in the admin's credentials file."
            )
    target = Path(target)
    inside = target.resolve().is_relative_to(server_path)
    public = bool(settings.get("visibility", {}).get("public", False))
    if credentials is not None and not inside:
        settings["username"] = credentials.username
        settings["token"] = credentials.token
    elif public:
        settings.setdefault("visibility", {})["public"] = False
        reason = (
            "the server-settings path in the start command is inside the "
            "server directory, where the token must not be written"
            if inside and credentials is not None
            else credentials_problem or "no factorio.com credentials are available"
        )
        warnings.append(
            f"Public listing is off: {reason}. The server still accepts "
            f"direct connections."
        )

    if inside:
        _write_json(target, settings)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(target.parent, 0o700)
        _write_json(target, settings, mode=0o600)
    return warnings


def status_info(server_path) -> dict:
    """What Crafty's server header shows instead of a ping result: the
    installed Factorio version and the name/description from
    config/server-settings.json."""
    version = FactorioInstaller.installed_version(server_path)
    settings = _read_json(Path(server_path, CONFIG_DIR, "server-settings.json"), {})
    if not isinstance(settings, dict):
        settings = {}
    name = str(settings.get("name") or "").strip()
    description = str(settings.get("description") or "").strip()
    text = " - ".join(part for part in (name, description) if part)
    return {
        "server_version": f"Factorio {version}" if version else False,
        "server_description": text or False,
    }


# ---------------------------------------------------------------- the runtime
class FactorioRuntime:
    """Start preparation, mod updates and map resets for one server.

    Everything that touches Crafty's process handling is passed in, so this
    class can be tested with fakes.
    """

    def __init__(
        self,
        server_path,
        server_id,
        config_dir,
        credentials_file,
        notify=None,
        installer: FactorioInstaller | None = None,
        mod_manager: ModManager | None = None,
        popen=subprocess.Popen,
        now=None,
    ):
        self.server_path = Path(server_path)
        self.server_id = server_id
        self.config_dir = config_dir
        self.credentials_file = credentials_file
        self.notify = notify or (lambda message: None)
        self.installer = installer or FactorioInstaller(notify=self._say)
        self.mod_manager = mod_manager or ModManager(notify=self._say)
        self.popen = popen
        self.now = now or datetime.datetime.now

    def _say(self, message: str):
        message = redact(message)
        logger.info("Factorio %s: %s", self.server_id, message)
        self.notify(message)

    def _warn(self, message: str):
        """Something the admin must act on: WARNING in the log and the terminal."""
        message = redact(message)
        logger.warning("Factorio %s: %s", self.server_id, message)
        self.notify(f"WARNING: {message}")

    # ---------------------------------------------------------------- helpers
    def credentials_status(self):
        """See factorio_secrets.CredentialsStatus; notes go to the terminal."""
        status = credentials_status(self.credentials_file)
        for note in status.notes:
            self._warn(note)
        return status

    def credentials(self):
        return self.credentials_status().credentials

    def game_version(self) -> str:
        version = FactorioInstaller.installed_version(self.server_path)
        if not version:
            raise FactorioError(
                "Factorio is not installed in this server directory. "
                "Use 'Update executable' to download it."
            )
        return version

    def config(self) -> dict:
        return load_module_config(self.server_path)

    # ------------------------------------------------------------------- mods
    def update_mods(self, update: bool = True) -> bool:
        config = self.config()
        version = self.game_version()
        specs = mod_specs(config)
        credentials, problem, _, _ = self.credentials_status()
        report = self.mod_manager.sync(
            self.server_path / MODS_DIR,
            specs,
            version,
            credentials,
            update=update,
            expansion_enabled=config["expansion_enabled"],
            credentials_problem=problem,
        )
        for item in report.downloaded:
            self._say(f"Mod installed: {item}")
        if report.up_to_date and update:
            self._say("Mods up to date: " + ", ".join(report.up_to_date))
        for problem in report.problems:
            self._say(f"Mod problem: {problem}")
        return report.ok

    def check_mods(self) -> list[str]:
        """Take in dropped zips, refresh mod-list.json, then return everything
        that would stop Factorio from loading the enabled mods."""
        version = self.game_version()
        for problem in process_incoming(self.server_path, self._say):
            self._say(problem)
        config = self.config()
        write_mod_list(
            self.server_path / MODS_DIR, mod_specs(config), config["expansion_enabled"]
        )
        return check_local_mods(self.server_path / MODS_DIR, version)

    # ------------------------------------------------------------------- maps
    def saves(self) -> list[Path]:
        folder = self.server_path / SAVES_DIR
        if not folder.is_dir():
            return []
        return sorted(p for p in folder.iterdir() if p.suffix == ".zip")

    def create_map(self) -> Path:
        """Create a new map with the configured map settings."""
        config = self.config()
        write_config_ini(self.server_path)
        stamp = self.now().strftime("%Y-%m-%d_%H-%M-%S")
        save = self.server_path / SAVES_DIR / f"map_{stamp}.zip"
        save.parent.mkdir(parents=True, exist_ok=True)
        args = [
            f"./{FACTORIO_EXECUTABLE}",
            "-c",
            f"./{CONFIG_DIR}/config.ini",
            "--create",
            f"./{SAVES_DIR}/{save.name}",
        ]
        for flag, name in (
            ("--map-gen-settings", "map-gen-settings.json"),
            ("--map-settings", "map-settings.json"),
        ):
            if (self.server_path / CONFIG_DIR / name).is_file():
                args += [flag, f"./{CONFIG_DIR}/{name}"]
        if config["reset"].get("new_seed", True):
            args += ["--map-gen-seed", str(random.randint(0, 2**32 - 1))]
        self._say(f"Creating a new map: {save.name}")
        process = self.popen(
            args,
            cwd=self.server_path,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        tail = []
        for line in process.stdout:
            line = line.rstrip()
            if line:
                tail = (tail + [line])[-15:]
        code = process.wait()
        if code != 0 or not save.is_file():
            for line in tail:
                self._say(line)
            raise FactorioError(f"Map creation failed (exit code {code}).")
        self._say(f"New map {save.name} created.")
        return save

    def archive_saves(self) -> Path | None:
        """Move every save (the map and its autosaves) into a timestamped
        archive folder. Archives are never deleted by Crafty."""
        saves = self.saves()
        if not saves:
            return None
        stamp = self.now().strftime("%Y-%m-%d_%H-%M-%S")
        target = self.server_path / ARCHIVE_DIR / stamp
        suffix = 1
        while target.exists():
            suffix += 1
            target = self.server_path / ARCHIVE_DIR / f"{stamp}_{suffix}"
        target.mkdir(parents=True)
        for save in saves:
            shutil.move(str(save), str(target / save.name))
        self._say(f"Archived {len(saves)} save file(s) to {ARCHIVE_DIR}/{target.name}")
        return target

    # ------------------------------------------------------------------ start
    def prepare_start(self, launch_command: str) -> bool:
        """Everything that must be true before Factorio starts. Returns False
        (with the reasons shown) instead of letting Factorio crash in a loop."""
        try:
            version = self.game_version()
            config = self.config()
            write_config_ini(self.server_path)
            if config["mod_update_policy"] == "on_start":
                self.update_mods(update=True)
            elif mod_specs(config):
                # Fetch configured mods that are missing; never update mid-map.
                self.update_mods(update=False)
            else:
                write_mod_list(
                    self.server_path / MODS_DIR, [], config["expansion_enabled"]
                )
            problems = self.check_mods()
            if problems:
                for problem in problems:
                    self._warn(f"Cannot start: {problem}")
                return False
            if not self.saves():
                self.create_map()
            target = settings_path_from_command(launch_command)
            if target is None:
                self._say(
                    "The start command has no --server-settings; Factorio will use "
                    "its defaults (no public listing)."
                )
            else:
                if not target.is_absolute():
                    target = self.server_path / target
                credentials, problem, rejected, _ = self.credentials_status()
                warnings = render_runtime_settings(
                    self.server_path, target, credentials, problem
                )
                if rejected and not any(problem in w for w in warnings):
                    # The listing is off anyway, but a rejected file still
                    # matters (mod downloads), so it is never silent.
                    warnings.append(f"Credentials not used: {problem}.")
                for warning in warnings:
                    self._warn(warning)
            self._say(f"Starting Factorio {version}.")
            return True
        except FactorioError as why:
            self._warn(f"Cannot start: {why}")
            return False

    # ------------------------------------------------------------------ reset
    def map_reset(self, is_running, stop, start, update_mods: bool | None = None):
        """Stop, archive the map, (update mods,) create a new map, restart.

        Args:
            is_running: callable() -> bool
            stop: callable() that stops the server and waits for it
            start: callable() that starts the server
            update_mods: override the policy (None = follow the config)
        """
        config = self.config()
        was_running = is_running()
        self._say("Map reset: starting.")
        if was_running:
            self._say("Stopping the server (it saves on /quit).")
            stop()
            if is_running():
                raise FactorioError("The server did not stop; map reset aborted.")
        self.archive_saves()
        if update_mods is None:
            update_mods = config["mod_update_policy"] in ("on_reset", "on_start")
        if update_mods and mod_specs(config):
            self.update_mods(update=True)
        problems = self.check_mods()
        if problems:
            for problem in problems:
                self._say(f"Mod problem: {problem}")
            raise FactorioError(
                "The map was archived, but no new map was created because of the "
                "mod problems above. Fix them, then start the server (it creates "
                "a new map) or run the reset again."
            )
        self.create_map()
        if was_running:
            self._say("Map reset done; starting the server.")
            start()
        else:
            self._say("Map reset done; the server was stopped and stays stopped.")
