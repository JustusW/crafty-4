"""Set, show and clear the admin's factorio.com credentials from the panel.

GET    /api/v2/crafty/config/factorio_credentials/  the username and whether a
                                                     token is set (never the token)
PATCH  /api/v2/crafty/config/factorio_credentials/  {"username": ..., "token": ...}
                                                     an empty token keeps the stored one
DELETE /api/v2/crafty/config/factorio_credentials/  removes the credentials file

Superusers only. Other API routes skip Tornado's XSRF check; these do not
when the request authenticates with the session cookie, so a page on another
site cannot replace or clear the credentials through a logged-in browser.

The token is a secret: once validated it is registered with the log
redaction filter, and no response, audit entry or error message carries it.
Validation errors use fixed texts instead of the validator's message, which
would quote the rejected value.
"""

import logging

import orjson
import tornado.web

from app.classes.servers.factorio_secrets import (
    CredentialsError,
    clear_credentials,
    credentials_path,
    credentials_summary,
    save_credentials,
)
from app.classes.web.base_api_handler import BaseApiHandler

logger = logging.getLogger(__name__)

ALLOWED_KEYS = {"username", "token"}


class ApiCraftyFactorioCredentialsHandler(BaseApiHandler):
    def check_xsrf_cookie(self) -> None:
        """Require the XSRF token whenever the session cookie authenticates.

        A bearer token in the Authorization header (or the ``token`` query
        argument) is not sent by a browser on its own, so those requests
        cannot be forged cross-site and keep working for API clients.
        """
        if self.request.headers.get("Authorization"):
            return
        if self.get_query_argument("token", None) is not None:
            return
        tornado.web.RequestHandler.check_xsrf_cookie(self)

    def _path(self):
        return credentials_path(self.helper)

    def _error(self, status: int, error: str, message: str):
        self.finish_json(
            status, {"status": "error", "error": error, "error_data": message}
        )

    def _authorized(self):
        auth_data = self.authenticate_user()
        if not auth_data:
            return None
        if not self.require_superuser(auth_data):
            return None
        return auth_data

    def get(self):
        if not self._authorized():
            return
        self.finish_json(
            200, {"status": "ok", "data": credentials_summary(self._path())}
        )

    def patch(self):
        auth_data = self._authorized()
        if not auth_data:
            return
        _, _, _, _, user, _, _ = auth_data

        # Nothing below logs the body; save_credentials registers the token
        # with the log filter once it is validated. Unauthenticated bodies are
        # never registered, so nobody outside can make the filter mask
        # arbitrary words in the logs.
        try:
            data = orjson.loads(self.request.body)
        except orjson.JSONDecodeError:
            data = None

        if not isinstance(data, dict):
            return self._error(400, "INVALID_JSON", "The body must be a JSON object.")
        unknown = set(data) - ALLOWED_KEYS
        if unknown:
            return self._error(
                400,
                "INVALID_JSON_SCHEMA",
                "Only 'username' and 'token' may be sent.",
            )
        token = data.get("token")
        if token is not None and not isinstance(token, str):
            return self._error(400, "INVALID_JSON_SCHEMA", "The token must be text.")

        path = self._path()
        try:
            credentials = save_credentials(path, data.get("username"), token)
        except CredentialsError as why:
            # CredentialsError messages never contain the token.
            return self._error(400, "INVALID_CREDENTIALS", str(why))
        except OSError as why:
            logger.error(
                "could not write the factorio.com credentials file %s (%s)",
                path,
                type(why).__name__,
            )
            return self._error(
                500,
                "WRITE_FAILED",
                f"Could not write {path} ({type(why).__name__}).",
            )

        replaced = "with a new token" if token and token.strip() else "same token"
        self.controller.management.add_to_audit_log(
            user["user_id"],
            f"set the factorio.com credentials (username "
            f"{credentials.username}, {replaced})",
            server_id=None,
            source_ip=self.get_remote_ip(),
        )
        self.finish_json(200, {"status": "ok", "data": credentials_summary(path)})

    def delete(self):
        auth_data = self._authorized()
        if not auth_data:
            return
        _, _, _, _, user, _, _ = auth_data
        path = self._path()
        try:
            removed = clear_credentials(path)
        except OSError as why:
            return self._error(
                500,
                "DELETE_FAILED",
                f"Could not remove {path} ({type(why).__name__}).",
            )
        if removed:
            self.controller.management.add_to_audit_log(
                user["user_id"],
                "cleared the factorio.com credentials",
                server_id=None,
                source_ip=self.get_remote_ip(),
            )
        self.finish_json(200, {"status": "ok", "data": credentials_summary(path)})
