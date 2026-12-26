from email.message import EmailMessage

import httpx
import pytest
from fastapi.testclient import TestClient

from knowledge_page import knowledge, pipeline, teams
from knowledge_page.config import Config, Source
from knowledge_page.web import create_app


def mail(id, sender, title, *files):
    result = EmailMessage()
    result["Message-ID"], result["From"], result["Subject"] = f"<{id}@x>", sender, title
    result["Date"] = f"Mon, 0{id} Jun 2025 10:00:00 +0000"
    result.set_content("See the file")
    for name, data in files:
        kind = ("image", "png") if name.endswith(".png") else ("application", "octet-stream")
        result.add_attachment(data, maintype=kind[0], subtype=kind[1], filename=name)
    return result


@pytest.fixture
def client(db, tmp_path):
    inner = mail(8, "Cid Doe <cid@z.com>", "Inner mail", ("inner.txt", b"deepword"))
    private = mail(9, "Cid Doe <cid@z.com>", "Private mail", ("p.txt", b"privateword"))
    private["Sensitivity"] = "Private"
    first = mail(1, "Bob Ray <bob@y.com>", "Numbers", ("costs.csv", b"Item,Cost\nHosting,42"), ("photo.png", b"\x89PNG"))
    first.add_attachment(inner)
    first.add_attachment(private)
    first.add_attachment(b"logo", maintype="image", subtype="png", filename="logo.png", disposition="inline")
    second = mail(2, "Ann Lee <ann@x.com>", "Forwarded", ("copy.csv", b"Item,Cost\nHosting,42"), ("odd.zip", b"zip"))
    folder = tmp_path / "mail"
    folder.mkdir()
    for name, each in (("a", first), ("b", second)):
        (folder / f"{name}.eml").write_bytes(bytes(each))
    pipeline.ingest_source(db, Source(type="email", path=folder), strip_for=["Ann Lee"])
    return TestClient(create_app(Config(data=tmp_path / "data", allowed_hosts=["testserver"])))


def titles(db):
    return {row["title"] for row in db.execute("SELECT title FROM document JOIN attachment ON doc_id = id")}


def test_every_file_is_stored_once_with_its_messages(client, db):
    assert titles(db) == {"costs.csv", "photo.png", "Inner mail", "inner.txt", "odd.zip"}
    everything = " ".join(row["text"] for row in db.execute("SELECT text FROM document"))
    assert "privateword" not in everything and "Cid" not in everything
    costs = db.execute("SELECT * FROM document WHERE title = 'costs.csv'").fetchone()
    assert [row["title"] for row in knowledge.attached_to(db, costs["id"])] == ["Forwarded", "Numbers"]
    # Nothing to analyse in a file without text.
    assert db.execute("SELECT analyzed FROM document WHERE title = 'odd.zip'").fetchone()[0] == 1


def test_page_lists_and_filters(client, db):
    def shown(query=""):
        page = client.get(f"/attachments{query}").text
        return {title for title in titles(db) if f">{title}</a>" in page}

    assert shown() == titles(db)
    assert shown("?type=Spreadsheets") == {"costs.csv"}
    assert shown("?type=Other") == {"odd.zip"}
    assert shown("?q=hosting") == shown("?q=cost") == {"costs.csv"}
    assert shown("?written=me") == {"costs.csv", "odd.zip"}
    assert shown('?q="x*') == shown("?page=2") == set()
    assert client.get("/attachments?page=0").status_code == 422
    costs = db.execute("SELECT id FROM document WHERE title = 'costs.csv'").fetchone()[0]
    assert "Attached to" in client.get(f"/doc/{costs}").text


def test_a_file_goes_with_its_last_message(client, db):
    from knowledge_page import store

    for title, left in (("Numbers", {"costs.csv", "odd.zip"}), ("Forwarded", set())):
        with db:
            store.delete(db, [db.execute("SELECT id FROM document WHERE title = ?", (title,)).fetchone()[0]])
        assert titles(db) == left


def test_teams_files_are_read_through_graph(monkeypatch):
    calls = []

    def get(url, params, headers, timeout, follow_redirects):
        calls.append((url, headers["Authorization"]))
        request = httpx.Request("GET", url)
        if "gone" in url or len(calls) > 2:
            return httpx.Response(404, request=request)
        if url.endswith("/content"):
            return httpx.Response(200, content=b"plan text", request=request)
        return httpx.Response(200, json={"size": 9}, request=request)

    monkeypatch.setattr(teams.httpx, "get", get)
    item = {"name": "plan.txt", "contentUrl": "https://evil.example/plan.txt"}
    message = {"createdDateTime": "2025-05-06T09:00:00Z", "attachments": [item, {**item, "name": "gone.txt"}, {"id": "card"}]}
    plan, gone = teams.read_files(lambda: "files", message)
    assert (plan.title, plan.text, plan.size) == ("plan.txt", "plan text", 9)
    assert (gone.title, gone.text) == ("gone.txt", "")
    assert all(url.startswith(teams.GRAPH) and token == "Bearer files" for url, token in calls)
    calls.clear()
    assert [doc.text for doc in teams.read_files(None, message)] == ["", ""] and not calls


def test_msg_attachments(tmp_path, monkeypatch):
    from knowledge_page import sources

    utf16 = lambda text: text.encode("utf-16-le")  # noqa: E731
    first, second = "__attach_version1.0_#00000000", "__attach_version1.0_#00000001"
    streams = {
        f"{first}/__substg1.0_3707001F": utf16("Long name.txt"), f"{first}/__substg1.0_37010102": b"file text",
        f"{second}/__substg1.0_3707001F": utf16("logo.png"), f"{second}/__substg1.0_37010102": b"x",
        f"{second}/__substg1.0_3712001F": utf16("cid"),
    }  # fmt: skip

    class Ole:
        def __init__(self, data): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def exists(self, name): return name in streams
        def listdir(self): return [name.split("/") for name in streams]
        def openstream(self, name): return sources.io.BytesIO(streams[name])  # fmt: skip

    monkeypatch.setattr(sources.olefile, "OleFileIO", Ole)
    assert list(sources.msg_attachments(b"")) == [("Long name.txt", b"file text")]
