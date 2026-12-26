import json
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from pydantic import ValidationError

from knowledge_page import config, knowledge, microsoft
from knowledge_page.store import Doc
from knowledge_page.web import create_app

TENANT, APP, OTHER = (f"{n}0000000-0000-0000-0000-000000000000" for n in "123")
URL = "https://knowledge.example.com"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
SCOPE = f"{URL}/mcp/knowledge.read"


def settings(tmp_path, **values):
    secret = tmp_path / "secret"
    secret.write_text("s\n")
    return config.Microsoft(
        **{"tenant": TENANT, "client_id": APP, "client_secret_file": secret, "public_url": URL, **values}
    )


@pytest.fixture
def client(db, tmp_path, monkeypatch):
    with db:
        for space in ("ann", "team"):
            knowledge.ingest(db, space, Doc("m", "email", f"In {space}", "budget", people=[("Bo", "b@x.com")]))

    class Msal:
        """Stands in for Entra. The query of the callback names the roles."""

        def __init__(self, client_id, authority, client_credential):
            assert (client_id, client_credential) == (APP, "s")
            assert authority == f"https://login.microsoftonline.com/{TENANT}"

        def initiate_auth_code_flow(self, scopes, redirect_uri):
            assert redirect_uri == f"{URL}/auth/callback"
            return {"state": "s1", "auth_uri": "https://login.microsoftonline.com/x"}

        def acquire_token_by_auth_code_flow(self, flow, query):
            if flow.get("state") != query["state"]:
                raise ValueError("state mismatch")
            if "error" in query:
                return {"error_description": "cancelled"}
            roles = {"roles": query["roles"].split()} if query["roles"] else {}
            return {"id_token_claims": {"oid": "1", "preferred_username": "ann@example.com", **roles}}

    monkeypatch.setattr(microsoft.msal, "ConfidentialClientApplication", Msal)
    monkeypatch.setattr(
        microsoft.jwt.PyJWKClient, "get_signing_key_from_jwt", lambda self, token: SimpleNamespace(key=KEY.public_key())
    )
    cfg = config.Config(data=tmp_path / "data", categories=["Work"], microsoft=settings(tmp_path))
    llm = SimpleNamespace(embedding_model="fake", max_distance=0.7, embed=lambda texts: [][0])
    with TestClient(create_app(cfg, llm), base_url=URL, follow_redirects=False) as client:
        yield client


def sign_in(client, roles="team"):
    client.get("/auth/login")
    return client.get("/auth/callback", params={"state": "s1", "roles": roles})


def test_browser_is_sent_to_microsoft_and_back(client):
    reply = client.get("/doc/2")
    assert (reply.status_code, reply.headers["location"]) == (303, "/auth/login")
    assert client.get("/auth/login").headers["location"].startswith("https://login.microsoftonline.com/")
    reply = client.get("/auth/callback", params={"state": "s1", "roles": "team"})
    assert reply.headers["location"] == "/doc/2"
    cookie = reply.headers["set-cookie"].lower()
    assert cookie.startswith("__host-session=") and "secure" in cookie and "httponly" in cookie
    page = client.get("/doc/2").text
    assert "In team" in page and "ann@example.com" in page


def test_roles_are_the_spaces(client):
    sign_in(client)
    assert "In team" in client.get("/search").text and "In ann" not in client.get("/search").text
    assert client.get("/doc/1").status_code == 404


def test_refused_sign_ins(client):
    assert client.get("/auth/callback", params={"state": "s1", "roles": "team"}).status_code == 403  # not started
    client.get("/auth/login")
    assert client.get("/auth/callback", params={"state": "s1", "error": "x"}).status_code == 403
    assert "no space" in sign_in(client, roles="").text
    assert client.get("/").status_code == 303
    assert client.get("/", headers={"Cookie": "__Host-session=forged"}).status_code == 303
    assert client.get("/", auth=("ann", "password")).status_code == 303  # no way around


def test_return_address_stays_on_this_site(client):
    client.get(f"{URL}//evil.example/x")
    assert sign_in(client).headers["location"].startswith("/") and "//" not in sign_in(client).headers["location"]


def test_session_ends(client, monkeypatch):
    sign_in(client)
    assert client.get("/").status_code == 200
    now = time.time()
    monkeypatch.setattr("knowledge_page.web.time.time", lambda: now + microsoft.SESSION_SECONDS + 1)
    assert client.get("/").status_code == 303
    assert client.post("/ask", data={"q": "x"}).status_code == 401
    monkeypatch.undo()


def test_sign_out(client):
    sign_in(client)
    client.post("/auth/logout")
    assert client.get("/").status_code == 303


def token(key=KEY, **claims):
    values = {
        "aud": APP, "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "exp": time.time() + 60,
        "oid": "1", "scp": "knowledge.read", "roles": ["team"], **claims,
    }  # fmt: skip
    return jwt.encode({name: value for name, value in values.items() if value is not None}, key, "RS256")


def rpc(client, bearer, method="tools/call", **params):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers={"Authorization": f"Bearer {bearer}", "Accept": "application/json, text/event-stream"},
    )


def found(client, bearer):
    reply = rpc(client, bearer, name="search", arguments={"query": "budget"})
    assert reply.status_code == 200, reply.text
    result = reply.json()["result"]
    assert not result.get("isError"), result
    return sorted(hit["title"] for hit in result["structuredContent"]["result"])


def test_mcp_shows_each_caller_its_own_spaces(client):
    assert found(client, token()) == ["In team"]
    assert found(client, token(roles=["ann", "team"])) == ["In ann", "In team"]
    assert found(client, token(roles=None)) == []


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": OTHER},
        {"iss": f"https://login.microsoftonline.com/{OTHER}/v2.0"},
        {"exp": time.time() - 600},
        {"exp": None},
        {"scp": None},  # an ID token, or an app without a user
        {"scp": "other"},
        {"key": rsa.generate_private_key(public_exponent=65537, key_size=2048)},
    ],
)
def test_mcp_refuses_other_tokens(client, claims):
    assert rpc(client, token(**claims), "tools/list").status_code == 401


def test_mcp_tells_clients_where_to_sign_in(client):
    reply = client.post("/mcp", json={})
    assert reply.status_code == 401
    address = f"{URL}/.well-known/oauth-protected-resource/mcp"
    assert address in reply.headers["www-authenticate"]
    metadata = client.get(address).json()
    assert metadata["resource"] == f"{URL}/mcp"
    assert metadata["scopes_supported"] == [SCOPE]
    assert metadata["authorization_servers"] == [f"https://login.microsoftonline.com/{TENANT}/v2.0"]


def test_a_session_cookie_is_not_enough_for_mcp(client):
    sign_in(client)
    assert client.post("/mcp", json={}).status_code == 401


def test_settings_refuse_open_tenants_and_http(tmp_path):
    for bad in ({"tenant": "common"}, {"public_url": "http://knowledge.example.com"}, {"public_url": URL + "/x"}):
        with pytest.raises(ValidationError):
            settings(tmp_path, **bad)


def test_without_microsoft_there_is_no_mcp_endpoint(db, tmp_path):
    cfg = config.Config(data=tmp_path / "data", allowed_hosts=["testserver"])
    client = TestClient(create_app(cfg, SimpleNamespace()))
    assert client.post("/mcp", content=json.dumps({})).status_code == 404
