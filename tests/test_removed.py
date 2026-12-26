from fastapi.testclient import TestClient

from knowledge_page import knowledge, pipeline, privacy
from knowledge_page.config import Config, Source
from knowledge_page.web import create_app


def test_removed_topic_is_deleted_and_stays_away(db, tmp_path):
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "a.md").write_text("The apollo budget")
    (folder / "b.md").write_text("Linked only by the LLM")
    (folder / "c.md").write_text("Something else")
    source = Source(type="documents", path=folder, space="s")
    pipeline.ingest_source(db, source)
    with db:
        entity_id = knowledge.create(db, "s", "project", "Apollo")
        linked = db.execute("SELECT id FROM document WHERE title = 'b.md'").fetchone()[0]
        knowledge.link(db, linked, entity_id, by_llm=True)
    client = TestClient(create_app(Config(data=tmp_path / "data", allowed_hosts=["testserver"])))

    page = client.get(f"/entity/{entity_id}/remove").text
    assert "Delete 2 documents" in page and "a.md" in page and "c.md" not in page
    assert "Apollo" in client.post(f"/entity/{entity_id}/remove").text

    def titles():
        return [row["title"] for row in db.execute("SELECT title FROM document ORDER BY title")]

    assert titles() == ["c.md"]
    assert knowledge.find(db, "s", "Apollo") is None
    for name in ("knowledge.db", "knowledge.db-wal"):  # not left in unused space either
        assert b"apollo budget" not in (tmp_path / "data" / name).read_bytes()

    # Neither a full read nor a new document brings it back, but another space is not affected.
    with db:
        db.execute("DELETE FROM unit")
    (folder / "d.md").write_text("New about APOLLO's plan")
    pipeline.ingest_source(db, source)
    assert titles() == ["c.md"]
    pipeline.ingest_source(db, source.model_copy(update={"space": "other"}))
    assert len(titles()) == 5

    [row] = privacy.removed(db, ["s"])
    client.post(f"/removed/{row['id']}/allow")
    pipeline.ingest_source(db, source)
    assert db.execute("SELECT count(*) FROM document WHERE space = 's'").fetchone()[0] == 4


def test_removal_takes_attachments_and_filters_new_ones(db, tmp_path):
    from email.message import EmailMessage

    mail = EmailMessage()
    mail["Message-ID"], mail["Subject"] = "<1@x>", "Files"
    mail.set_content("See the files")
    mail.add_attachment("Apollo costs 5", filename="costs.txt")
    mail.add_attachment("Lunch menu", filename="menu.txt")
    (tmp_path / "a.eml").write_bytes(bytes(mail))
    source = Source(type="email", path=tmp_path, space="s")
    pipeline.ingest_source(db, source)
    with db:
        entity_id = knowledge.create(db, "s", "project", "Apollo")
        db.execute("DELETE FROM unit")
    privacy.remove_topic(db, db.execute("SELECT * FROM entity WHERE id = ?", (entity_id,)).fetchone())
    pipeline.ingest_source(db, source)
    assert {row["title"] for row in db.execute("SELECT title FROM document")} == {"Files", "menu.txt"}
