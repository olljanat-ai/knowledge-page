"""Microsoft Entra sign-in, for the web page and for MCP clients.

The app roles of a user are the spaces that the user sees.
"""

import asyncio
import logging
import os
import sqlite3
import time
from functools import cached_property
from typing import Any

import jwt
import msal
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings

from .config import Microsoft

log = logging.getLogger(__name__)

SCOPE = "knowledge.read"
SESSION_SECONDS = 8 * 3600  # a removed role works at most this long


class SignIn:
    """The browser sign-in: authorization code flow with PKCE."""

    def __init__(self, settings: Microsoft):
        self.settings = settings
        self.redirect_uri = f"{settings.public_url}/auth/callback"

    @cached_property
    def app(self) -> msal.ConfidentialClientApplication:
        return msal.ConfidentialClientApplication(
            self.settings.client_id,
            authority=self.settings.authority,
            client_credential=self.settings.client_secret_file.read_text().strip(),
        )

    def start(self) -> dict[str, Any]:
        return self.app.initiate_auth_code_flow([], redirect_uri=self.redirect_uri)

    def finish(self, flow: dict[str, Any], query: dict[str, str]) -> dict[str, Any]:
        """Returns the user for the session. Raises ValueError when the sign-in is not valid."""
        result = self.app.acquire_token_by_auth_code_flow(flow, query)
        if "id_token_claims" not in result:
            raise ValueError(result.get("error_description", "no ID token"))
        claims = result["id_token_claims"]
        return {
            "name": claims.get("preferred_username") or claims["oid"],
            "spaces": claims.get("roles", []),
            "until": time.time() + SESSION_SECONDS,
        }


class Verifier(TokenVerifier):
    """Checks the access tokens that MCP clients send."""

    def __init__(self, settings: Microsoft):
        self.settings = settings
        self.keys = jwt.PyJWKClient(f"{settings.authority}/discovery/v2.0/keys")

    def verify(self, token: str) -> AccessToken:
        claims = jwt.decode(
            token,
            self.keys.get_signing_key_from_jwt(token).key,
            algorithms=["RS256"],
            audience=self.settings.client_id,
            issuer=self.settings.issuer,
            options={"require": ["exp", "iss", "aud", "oid"]},
        )
        # ID tokens and tokens of apps without a user have no scope.
        if SCOPE not in claims.get("scp", "").split():
            raise jwt.InvalidTokenError("the scope is missing")
        return AccessToken(
            token=token,
            client_id=claims.get("azp", ""),
            scopes=[self.settings.scope],
            expires_at=int(claims["exp"]),
            subject=claims["oid"],
            claims=claims,
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            return await asyncio.to_thread(self.verify, token)
        except jwt.PyJWTError as error:
            log.warning("Refused an MCP token: %s", error)
            return None


def mcp_auth(settings: Microsoft) -> AuthSettings:
    return AuthSettings(
        issuer_url=settings.issuer,
        resource_server_url=settings.resource,
        required_scopes=[settings.scope],
        validate_token_resource=False,  # the verifier checks the audience, which is the client id
    )


def session_key(db: sqlite3.Connection) -> str:
    """The key that signs the session cookies, made once."""
    with db:
        db.execute("INSERT OR IGNORE INTO meta VALUES ('session_key', ?)", (os.urandom(32).hex(),))
    return db.execute("SELECT value FROM meta WHERE key = 'session_key'").fetchone()["value"]
