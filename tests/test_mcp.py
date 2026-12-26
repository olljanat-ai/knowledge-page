import asyncio
import json
import os
import sys

import pytest
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

from knowledge_page import handover, knowledge, store
from knowledge_page.config import Config
from knowledge_page.mcp_server import PAGE, create_server
from knowledge_page.store import Doc


class NoEmbedding:
    embedding_model = "fake"
    max_distance = 0.7

    def embed(self, texts):
        raise ConnectionError


@pytest.fixture
def call(db, tmp_path):
    with db:
        for space, text in (("work", "Apollo budget " + "x " * PAGE), ("private", "Apollo diary")):
            doc = Doc("m", "email", f"In {space}", text, people=[("Ann Lee", "ann@x.com"), ("Bob Ray", "bob@x.com")])
            knowledge.ingest(db, space, doc)

    def run(tool, spaces=("work",), **arguments):
        server = create_server(Config(data=tmp_path / "data"), (lambda _: list(spaces)) if spaces else store.spaces, NoEmbedding())

        async def go():
            async with Client(server) as client:
                return await client.call_tool(tool, arguments)

        return asyncio.run(go())

    return run


def data(result):
    assert not result.is_error, result.content
    return result.structured_content.get("result", result.structured_content)


def test_search_and_read_in_parts(call):
    [hit] = data(call("search", query="budget"))
    assert hit["title"] == "In work" and "Apollo budget" in hit["passage"]
    first = data(call("read_document", id=hit["id"]))
    rest = data(call("read_document", id=hit["id"], offset=first["next_offset"]))
    last = data(call("read_document", id=hit["id"], offset=rest["next_offset"]))
    assert len(first["text"]) == PAGE and "next_offset" not in last
    assert first["text"] + rest["text"] + last["text"] == "Apollo budget " + "x " * PAGE


def test_each_document_is_found_once(call):
    assert len(data(call("search", query="x"))) == 1


def test_database_refuses_writes(call, monkeypatch):
    def write(db, *args):
        with db:
            db.execute("DELETE FROM document")

    monkeypatch.setattr("knowledge_page.assistant.find", write)
    assert call("search", query="x").is_error
    monkeypatch.undo()
    assert len(data(call("search", query="Apollo", spaces=None))) == 2


def test_only_the_given_spaces_are_visible(call):
    assert [hit["title"] for hit in data(call("search", query="Apollo"))] == ["In work"]
    assert len(data(call("search", query="Apollo", spaces=None))) == 2
    assert call("read_document", id=2).is_error
    assert [found["space"] for found in data(call("read_entity", name="ann@x.com"))] == ["work"]


def test_entity(call):
    [ann] = data(call("read_entity", name="ann lee"))
    assert (ann["name"], ann["related"]) == ("Ann Lee", ["Bob Ray"])
    assert [doc["title"] for doc in ann["documents"]] == ["In work"]
    assert call("read_entity", name="nobody").is_error


def test_kp_mcp_speaks_over_stdio(tmp_path):
    config = tmp_path / "knowledge.toml"
    config.write_text(f"data = {json.dumps(str(tmp_path / 'data'))}\n")
    command = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from knowledge_page.cli import app; app()", "mcp"],
        env={**os.environ, "KP_CONFIG": str(config)},
    )

    async def go():
        async with Client(stdio_client(command)) as client:
            return (await client.list_tools()).tools

    tools = asyncio.run(go())
    assert {tool.name for tool in tools} == {"search", "read_document", "read_entity"}
    assert all(tool.annotations.read_only_hint for tool in tools)


def test_entity_tells_where_it_is_documented_and_that_it_is_deprecated(call, db):
    [entity] = data(call("read_entity", name="Bob Ray"))
    assert entity["deprecated"] is None and entity["documented_in"] == []
    row = db.execute("SELECT * FROM entity WHERE name = 'Bob Ray' AND space = 'work'").fetchone()
    handover.refer(db, row, "https://wiki.example.com", "All of it")
    handover.deprecate(db, row["id"], "")
    [entity] = data(call("read_entity", name="Bob Ray"))
    assert entity["deprecated"] == "yes"
    assert entity["documented_in"] == [{"location": "https://wiki.example.com", "note": "All of it"}]
