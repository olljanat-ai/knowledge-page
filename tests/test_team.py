import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from knowledge_page import knowledge, users
from knowledge_page.cli import app
from knowledge_page.config import Config
from knowledge_page.store import Doc
from knowledge_page.web import create_app

ANN, BOB = ("ann", "ann's password"), ("bob", "bob's password")


@pytest.fixture
def client(db, tmp_path):
    with db:
        for space in ("ann", "team"):
            doc = Doc("m1", "email", f"Mail in {space}", "budget", people=[(f"Person {space}", f"{space}@x.com")])
            knowledge.ingest(db, space, doc)
        db.execute("INSERT INTO question (space, subject, text, doc_id) VALUES ('ann', 'X', 'Private question?', 1)")
    users.save(db, *ANN, ["ann", "team"])
    users.save(db, *BOB, ["team"])
    config = Config(data=tmp_path / "data", categories=["Work"], allowed_hosts=["testserver"])
    return TestClient(create_app(config))


def test_login_is_required_and_checked(client):
    for path in ("/", "/search", "/doc/1", "/entities", "/entity/1", "/questions"):
        assert client.get(path).status_code == 401
        assert client.get(path, auth=("ann", "wrong")).status_code == 401
        assert client.get(path, auth=("nobody", "wrong")).status_code == 401
    assert client.post("/ask", data={"q": "budget"}).status_code == 401
    assert client.get("/", auth=ANN).status_code == 200


def test_spaces_are_private(client):
    assert "Mail in ann" in client.get("/search?space=ann", auth=ANN).text
    for path in ("/search", "/search?space=ann", "/entities", "/questions"):
        page = client.get(path, auth=BOB).text
        assert "Mail in ann" not in page and "Person ann" not in page and "Private question" not in page
    assert "Mail in team" in client.get("/search", auth=BOB).text
    assert client.get("/doc/1", auth=BOB).status_code == 404
    assert client.get("/entity/1", auth=BOB).status_code == 404
    assert client.post("/doc/1/category", data={"category": "Work"}, auth=BOB).status_code == 404
    assert client.post("/entity/1/page", auth=BOB).status_code == 404
    assert client.post("/questions/1", data={"answer": "x"}, auth=BOB).status_code == 404


def test_saving_a_user_again_replaces_password_and_spaces(db):
    users.save(db, *ANN, ["a", "b"])
    users.save(db, "ann", "new password", ["b"])
    assert users.login(db, *ANN) is None
    assert users.login(db, "ann", "new password") == ["b"]


@pytest.fixture
def kp(tmp_path, monkeypatch):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("hello")
    path = tmp_path / "knowledge.toml"
    dead = '{model = "openai/m", api_base = "http://127.0.0.1:9", api_key = "x", max_retries = 0}'
    path.write_text(
        f'data = "{tmp_path}/data"\n[llm]\nchat = {dead}\nembedding = {dead}\n'
        f'[[source]]\ntype = "documents"\npath = "{tmp_path}/docs"\n'
    )
    monkeypatch.setenv("KP_CONFIG", str(path))
    return lambda *args: CliRunner().invoke(app, args)


def test_cli_does_not_serve_the_network_without_login(kp):
    assert "Add a user first" in kp("serve", "--host", "0.0.0.0").output


def test_cli_users(kp):
    assert kp("user", "add", "ann", "--space", "team", "--password", "short").exit_code == 1
    assert kp("user", "add", "ann", "--space", "team", "--password", "long enough password").exit_code == 0
    assert "last user" in kp("user", "remove", "ann").output


def test_cli_sync_keeps_data_when_the_llm_is_down(kp, db):
    assert kp("sync").exit_code == 1
    assert db.execute("SELECT title FROM document").fetchone()[0] == "a.md"
    assert "Deleted 1" in kp("forget", "/").output
