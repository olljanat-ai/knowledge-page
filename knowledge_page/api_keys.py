"""An MCP server with API keys, to try cloud agents such as Copilot without an Entra app.

It serves nothing but MCP, so that a tunnel to it does not open the web page.
"""

import asyncio
import hashlib
import json
import secrets
import sqlite3
from contextlib import closing

from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.types import ASGIApp, Receive, Scope, Send

from . import mcp_server, store
from .config import Config
from .llm import Client


def digest(key: str) -> str:
    # A plain hash is enough: the keys are random, so they cannot be guessed from it.
    return hashlib.sha256(key.encode()).hexdigest()


def add(db: sqlite3.Connection, name: str, spaces: list[str]) -> str:
    """Create a key, or replace the one with this name. Only its hash is stored."""
    key = f"kp_{secrets.token_urlsafe(32)}"
    with db:
        db.execute("INSERT OR REPLACE INTO api_key VALUES (?, ?, ?)", (name, digest(key), json.dumps(spaces)))
    return key


def remove(db: sqlite3.Connection, name: str) -> bool:
    with db:
        return db.execute("DELETE FROM api_key WHERE name = ?", (name,)).rowcount > 0


class Verifier(TokenVerifier):
    def __init__(self, config: Config):
        self.config = config

    def verify(self, key: str) -> AccessToken | None:
        with closing(store.connect(self.config.data / "knowledge.db")) as db:
            row = db.execute("SELECT * FROM api_key WHERE digest = ?", (digest(key),)).fetchone()
        if row is None:
            return None
        claims = {"roles": json.loads(row["spaces"])}
        return AccessToken(token=key, client_id=row["name"], scopes=[], claims=claims)

    async def verify_token(self, token: str) -> AccessToken | None:
        return await asyncio.to_thread(self.verify, token)


class KeyHeader:
    """Accepts the key in X-API-Key too, for clients that cannot send a Bearer token."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = [
                (b"authorization", b"Bearer " + value) if name == b"x-api-key" else (name, value)
                for name, value in scope["headers"]
            ]
            scope = {**scope, "headers": headers}
        await self.app(scope, receive, send)


def create_app(config: Config, llm: Client | None = None) -> Starlette:
    server = mcp_server.create_server(
        config,
        mcp_server.caller_spaces,
        llm,
        # The SDK needs an issuer, but tells it to nobody when there is no resource URL.
        auth=AuthSettings(issuer_url="http://localhost", resource_server_url=None),
        token_verifier=Verifier(config),
    )
    app = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        # Any host name will do: a request without a key gets nothing, and browsers do not add keys.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    app.add_middleware(KeyHeader)
    return app
