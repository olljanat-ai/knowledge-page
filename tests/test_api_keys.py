from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from knowledge_page import api_keys, knowledge
from knowledge_page.cli import app
from knowledge_page.config import Config
from knowledge_page.store import Doc


@pytest.fixture
def client(db, tmp_path):
    with db:
        for space in ("demo", "private"):
            knowledge.ingest(db, space, Doc("m", "email", f"In {space}", "budget"))
    llm = SimpleNamespace(embedding_model="fake", max_distance=0.7, embed=lambda texts: [][0])
    # Any host name, as with a tunnel.
    with TestClient(api_keys.create_app(Config(data=tmp_path / "data"), llm), base_url="https://x.devtunnels.ms") as c:
        yield c


def search(client, headers):
    call = {"name": "search", "arguments": {"query": "budget"}}
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
        headers={"Accept": "application/json, text/event-stream", **headers},
    )


def titles(reply):
    return [hit["title"] for hit in reply.json()["result"]["structuredContent"]["result"]]


def test_key_opens_only_its_spaces_in_either_header(client, db):
    key = api_keys.add(db, "copilot", ["demo"])
    assert titles(search(client, {"X-API-Key": key})) == ["In demo"]
    assert titles(search(client, {"Authorization": f"Bearer {key}"})) == ["In demo"]


def test_wrong_replaced_and_removed_keys_are_refused(client, db):
    old = api_keys.add(db, "copilot", ["demo"])
    new = api_keys.add(db, "copilot", ["demo"])
    stored = db.execute("SELECT digest FROM api_key").fetchone()["digest"]
    for headers in ({}, {"X-API-Key": ""}, {"X-API-Key": "kp_x"}, {"X-API-Key": old}, {"X-API-Key": stored}):
        assert search(client, headers).status_code == 401
    assert search(client, {"X-API-Key": new}).status_code == 200
    api_keys.remove(db, "copilot")
    assert search(client, {"X-API-Key": new}).status_code == 401


def test_the_web_page_is_not_served(client):
    for path in ("/", "/search", "/doc/1", "/questions"):
        assert client.get(path).status_code == 404


def test_cli(tmp_path, monkeypatch):
    path = tmp_path / "knowledge.toml"
    path.write_text(f'data = "{tmp_path}/data"\n')
    monkeypatch.setenv("KP_CONFIG", str(path))
    run = CliRunner().invoke
    assert run(app, ["key", "add", "copilot"]).exit_code != 0  # a key without a space
    assert run(app, ["key", "add", "copilot", "--space", "demo"]).output.startswith("kp_")
    assert run(app, ["key", "remove", "copilot"]).exit_code == 0
    assert run(app, ["key", "remove", "copilot"]).exit_code == 1
    guid = "10000000-0000-0000-0000-000000000000"
    path.write_text(
        f'[microsoft]\ntenant = "{guid}"\nclient_id = "{guid}"\n'
        'client_secret_file = "s"\npublic_url = "https://k.example.com"\n'
    )
    assert "Microsoft sign-in" in run(app, ["mcp-http"]).output
