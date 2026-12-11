"""Factorio account credentials: loading, and keeping them out of every log.

The factorio.com username and token unlock mod downloads from the mod portal
and the public server listing. They are a secret of the Crafty admin, so:

* they are read only from a file the admin configures (never from the
  per-server directory, which users with file permissions can edit);
* a file readable by group or others is tightened to 0600 (POSIX); if Crafty
  may not, it warns and still uses the file;
* the token never goes on a command line, and every logging handler gets a
  filter that replaces it with ``***`` should it ever reach a log record;
* exceptions that could carry a URL with the token are re-raised redacted.

File format (JSON)::

    {"username": "<factorio.com username>", "token": "<factorio.com token>"}
"""

import os
import json
import stat
import logging
import threading
from pathlib import Path
from typing import NamedTuple

logger = logging.getLogger(__name__)

# Environment variable that overrides the configured credentials file path.
CREDENTIALS_ENV = "CRAFTY_FACTORIO_CREDENTIALS"
# config.json key for the credentials file path.
CREDENTIALS_SETTING = "factorio_credentials_file"
# Default file name, inside Crafty's app/config directory.
DEFAULT_CREDENTIALS_NAME = "factorio-credentials.json"

REDACTED = "***"


class CredentialsError(Exception):
    """The credentials file exists but cannot be used safely."""


class FactorioCredentials:
    """A factorio.com username and token. Never prints the token."""

    __slots__ = ("username", "token")

    def __init__(self, username: str, token: str):
        self.username = username
        self.token = token
        register_secret(token)

    def __repr__(self):
        return f"FactorioCredentials(username={self.username!r}, token={REDACTED})"

    __str__ = __repr__


class SecretRedactingFilter(logging.Filter):
    """Replaces every registered secret in a log record with ``***``."""

    def __init__(self):
        super().__init__()
        self._secrets: set[str] = set()
        self._lock = threading.Lock()

    def add(self, secret: str):
        if secret and len(secret) >= 4:
            with self._lock:
                self._secrets.add(secret)

    def redact(self, text):
        if not isinstance(text, str):
            return text
        with self._lock:
            secrets = list(self._secrets)
        for secret in secrets:
            text = text.replace(secret, REDACTED)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        try:
            message = record.getMessage()
        except Exception:  # pylint: disable=broad-except
            return True
        redacted = self.redact(message)
        if redacted != message:
            record.msg = redacted
            record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self.redact(record.exc_text)
        return True


_FILTER = SecretRedactingFilter()


def redact(text):
    """Return text with every registered secret replaced by ``***``."""
    return _FILTER.redact(text)


def _install_filter():
    """Attach the redacting filter to every handler and logger known now."""
    loggers = [logging.getLogger()]
    loggers += [
        item
        for item in logging.Logger.manager.loggerDict.values()
        if isinstance(item, logging.Logger)
    ]
    for log in loggers:
        if _FILTER not in log.filters:
            log.addFilter(_FILTER)
        for handler in log.handlers:
            if _FILTER not in handler.filters:
                handler.addFilter(_FILTER)


def register_secret(secret: str):
    """Make sure the secret is redacted from every log from now on."""
    _FILTER.add(secret)
    _install_filter()


def credentials_path(helper=None) -> Path:
    """Where the admin keeps the credentials file.

    Order: the ``CRAFTY_FACTORIO_CREDENTIALS`` environment variable, the
    ``factorio_credentials_file`` setting in Crafty's config.json, then
    ``app/config/factorio-credentials.json``.
    """
    env_path = os.environ.get(CREDENTIALS_ENV, "").strip()
    if env_path:
        return Path(env_path)
    if helper is not None:
        try:
            with open(helper.settings_file, "r", encoding="utf-8") as settings:
                configured = json.load(settings).get(CREDENTIALS_SETTING, "")
        except (OSError, ValueError, AttributeError):
            configured = ""
        if configured:
            return Path(configured)
        return Path(helper.config_dir, DEFAULT_CREDENTIALS_NAME)
    return Path(DEFAULT_CREDENTIALS_NAME)


def _tighten(path: Path, mode: int, notes: list) -> None:
    """Make the file 0600 if the Crafty user may; otherwise warn and go on.

    The file is used either way: switching features off over a file mode
    would protect nothing (anyone who could read it already has).
    """
    try:
        os.chmod(path, 0o600)
    except OSError as why:
        owner = getattr(path.stat(), "st_uid", "?")
        message = (
            f"the factorio.com credentials file {path} is readable by others "
            f"(mode {mode:04o}) and could not be tightened to 0600 "
            f"({type(why).__name__}; owner uid {owner}, Crafty runs as uid "
            f"{os.getuid()}); it is used anyway, chmod 600 it as its owner"
        )
        logger.warning(message)
        notes.append(message)
        return
    logger.info("tightened %s to 0600", path)


def load_credentials(path, notes: list | None = None) -> FactorioCredentials | None:
    """Read the credentials file.

    Returns None when no file is configured or present (mod downloads and the
    public listing are then unavailable, everything else still works). A file
    readable by others is tightened to 0600 and used; if that is not
    possible, a warning is added to ``notes`` and the file is still used.

    Raises:
        CredentialsError: the file cannot work (unreadable, invalid JSON,
            missing username or token). The message never contains the
            file's content.
    """
    notes = notes if notes is not None else []
    if not path:
        return None
    path = Path(path)
    if not path.is_file():
        return None
    where = f"the factorio.com credentials file {path}"
    if os.name == "posix":
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            _tighten(path, mode, notes)
    try:
        with open(path, "r", encoding="utf-8") as file:
            text = file.read()
    except OSError as why:
        raise CredentialsError(
            f"{where} cannot be read ({type(why).__name__})"
        ) from None
    try:
        data = json.loads(text)
    except ValueError:
        # The exception text could quote the file's content: do not show it.
        raise CredentialsError(f"{where} is not valid JSON") from None
    if not isinstance(data, dict):
        raise CredentialsError(f"{where} is not a JSON object") from None
    values = {}
    for key in ("username", "token"):
        if key not in data:
            raise CredentialsError(f"{where} has no '{key}'")
        values[key] = str(data[key]).strip()
        if not values[key]:
            raise CredentialsError(f"{where} has an empty '{key}'")
    return FactorioCredentials(values["username"], values["token"])


class CredentialsStatus(NamedTuple):
    """credentials, or None with the reason; rejected is True when a file
    exists but cannot work; notes are warnings about a file that is used."""

    credentials: FactorioCredentials | None
    problem: str | None
    rejected: bool
    notes: list


def credentials_status(path) -> CredentialsStatus:
    if not path:
        return CredentialsStatus(
            None, "no factorio.com credentials file is configured", False, []
        )
    notes: list = []
    try:
        credentials = load_credentials(path, notes)
    except CredentialsError as why:
        return CredentialsStatus(None, str(why), True, notes)
    if credentials is None:
        return CredentialsStatus(
            None, f"there is no factorio.com credentials file at {path}", False, []
        )
    return CredentialsStatus(credentials, None, False, notes)
