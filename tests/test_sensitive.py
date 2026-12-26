import asyncio

import pytest
from fastapi.testclient import TestClient
from mcp.client import Client as McpClient

from knowledge_page import knowledge, privacy, store, users
from knowledge_page.config import Config
from knowledge_page.mcp_server import create_server
from knowledge_page.store import Doc
from knowledge_page.web import create_app

MANAGER, BOB = ("ann", "ann's password"), ("bob", "bob's password")
SECRET = "Falcon"


class FakeLLM:
    embedding_model = "fake"
    max_distance = 0.7
    prompts: list[str] = []

    def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]

    def chat(self, system, user):
        self.prompts.append(user)
        return "Written from: " + user


@pytest.fixture
def ids(db):
    """A sensitive project, known from a link, from a text, from a summary, from an answer and from an attachment."""
    with db:
        linked = knowledge.ingest(db, "s", Doc("1", "email", "Code name", "linked secretword", people=[("Cid Doe", "")],
            attachments=[Doc("att:1", "attachment", "budget.txt", "attached secretword", type="txt", size=5)]))  # fmt: skip
        knowledge.ingest(db, "s", Doc("2", "document", "Notes", "FALCON's secretword is here, not analysed yet"))
        summed = knowledge.ingest(db, "s", Doc("3", "document", "Plan", "the bird, secretword"))
        db.execute("UPDATE document SET summary = 'About falcon' WHERE id = ?", (summed,))
        ids = {"public": knowledge.ingest(db, "s", Doc("4", "document", "Lunch", "open publicword"))}
        for name, docs in ((SECRET, [linked]), ("Shared", [linked, ids["public"]]), ("Only there", [linked])):
            ids[name] = knowledge.create(db, "s", "project", name)
            for doc_id in docs:
                knowledge.link(db, doc_id, ids[name], by_llm=True)
        db.execute("INSERT INTO question (space, subject, text, doc_id) VALUES ('s', 'XY', 'What is XY?', ?)", (linked,))
        db.execute("INSERT INTO question (space, subject, text, doc_id) VALUES ('s', 'ZZ', 'What is ZZ secretword?', ?)", (linked,))
        db.execute("UPDATE entity SET page = 'old secretword'")
    knowledge.answer(db, db.execute("SELECT * FROM question WHERE subject = 'XY'").fetchone(), "the secretword merger")
    privacy.mark_sensitive(db, ids[SECRET])
    return ids


@pytest.fixture
def client(db, ids, tmp_path):
    users.save(db, *MANAGER, ["s", "manager"])
    users.save(db, *BOB, ["s"])
    FakeLLM.prompts.clear()
    return TestClient(create_app(Config(data=tmp_path / "data", me=["Cid Doe"], allowed_hosts=["testserver"]), FakeLLM()))


def test_nothing_shows_it_to_others(client, db, ids):
    paths = ["/", "/search", "/search?q=secretword", "/search?q=falcon", "/entities", "/handover", "/questions",
             "/attachments", "/attachments?q=secretword", f"/entity/{ids['Shared']}"]  # fmt: skip
    for path in paths:
        page = client.get(path, auth=BOB)
        assert page.status_code == 200
        body = page.text.casefold().replace("<title>secretword", "").replace("q=secretword", "").replace('value="secretword"', "").replace("“secretword”", "")
        assert "secretword" not in body and "only there" not in body and "cid doe" not in body, path
        assert "falcon" not in body.replace('value="falcon"', "").replace("“falcon”", "").replace("<title>falcon", ""), path
    assert "Lunch" in client.get("/search", auth=BOB).text
    for row in db.execute("SELECT id FROM document WHERE id != ?", (ids["public"],)).fetchall():
        assert client.get(f"/doc/{row['id']}", auth=BOB).status_code == 404
        assert client.get(f"/doc/{row['id']}", auth=MANAGER).status_code == 200
    for name in (SECRET, "Only there"):
        assert client.get(f"/entity/{ids[name]}", auth=BOB).status_code == 404
        assert client.get(f"/entity/{ids[name]}", auth=MANAGER).status_code == 200
    client.post("/ask", data={"q": "secretword publicword"}, auth=BOB)
    [prompt] = FakeLLM.prompts
    assert "secretword" not in prompt.partition("Question:")[0] and "publicword" in prompt


def test_managers_see_it(client):
    page = client.get("/search?q=secretword", auth=MANAGER).text
    assert "Code name" in page and "budget.txt" in page
    assert SECRET in client.get("/privacy", auth=MANAGER).text


def test_only_managers_decide(client, ids):
    shared = ids["Shared"]
    assert client.get("/privacy", auth=BOB).status_code == 403
    for action in ("sensitive", "not-sensitive", "remove"):
        assert client.post(f"/entity/{shared}/{action}", auth=BOB).status_code == 403
        assert client.post(f"/entity/{ids[SECRET]}/{action}", auth=BOB).status_code == 404


def test_others_can_still_edit_the_rest(client, db, ids):
    assert client.post(f"/doc/{ids['public']}/category", data={"category": "Work"}, auth=BOB).status_code == 200
    assert client.post(f"/entity/{ids['Shared']}/deprecate", data={"reason": "old"}, auth=BOB).status_code == 200
    assert client.post(f"/entity/{ids['Shared']}/reference", data={"location": "wiki"}, auth=BOB).status_code == 200
    assert db.execute("SELECT category FROM document WHERE id = ?", (ids["public"],)).fetchone()[0] == "Work"


def test_a_page_written_by_a_manager_has_nothing_sensitive(client, ids):
    assert client.post(f"/entity/{ids['Shared']}/page", auth=MANAGER).status_code == 200
    page = client.get(f"/entity/{ids['Shared']}", auth=BOB).text
    assert "publicword" in page and "secretword" not in page
    assert client.post(f"/entity/{ids['Only there']}/page", auth=MANAGER).status_code == 409
    client.post(f"/entity/{ids[SECRET]}/page", auth=MANAGER)
    assert "secretword" in client.get(f"/entity/{ids[SECRET]}", auth=MANAGER).text


def test_mcp_needs_the_role_too(ids, tmp_path):
    def search(roles):
        async def go():
            async with McpClient(create_server(Config(data=tmp_path / "data"), roles, FakeLLM())) as mcp:
                result = await mcp.call_tool("search", {"query": "secretword"})
                entity = await mcp.call_tool("read_entity", {"name": SECRET})
                return str(result.structured_content), entity.is_error

        return asyncio.run(go())

    for roles in (store.spaces, lambda _: ["s"]):
        found, missing = search(roles)
        assert "secretword" not in found and missing
    found, missing = search(lambda _: ["s", "manager"])
    assert "secretword" in found and not missing


def test_unmarking_opens_it_again(client, ids):
    client.post(f"/entity/{ids[SECRET]}/not-sensitive", auth=MANAGER)
    assert "Code name" in client.get("/search?q=secretword", auth=BOB).text


def test_later_analysis_clears_pages_and_hides(client, db, ids):
    from knowledge_page.pipeline import Analysis, save_analysis

    with db:
        db.execute("UPDATE entity SET page = 'x' WHERE id = ?", (ids["Shared"],))
    doc = db.execute("SELECT * FROM document WHERE id = ?", (ids["public"],)).fetchone()
    save_analysis(db, doc, Analysis(summary="Lunch of Falcon", entities=["Shared"]), [])
    assert db.execute("SELECT page FROM entity WHERE id = ?", (ids["Shared"],)).fetchone()[0] == ""
    assert client.get(f"/doc/{ids['public']}", auth=BOB).status_code == 404
