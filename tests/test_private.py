import io
import struct
from pathlib import Path

import pytest

from knowledge_page import knowledge, pipeline, sources, store
from knowledge_page.config import Source

MAIL = "Subject: {0}\nFrom: Ann Lee <ann@x.com>\nMessage-ID: <{0}@x>\n{1}\nbody of {0}\n"


@pytest.fixture
def msg(monkeypatch):
    """Makes .msg files out of a sensitivity value, which olefile cannot write."""

    class Ole:
        def __init__(self, data):
            self.value = data.read()[0]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def exists(self, name):
            return False

        def listdir(self):
            return []

        def openstream(self, name):
            assert name == "__properties_version1.0"
            rows = [(0x00170003, 6, 2, 0), (0x00360003, 6, self.value, 0)]
            return io.BytesIO(bytes(32) + b"".join(struct.pack("<IIII", *row) for row in rows))

    monkeypatch.setattr(sources.olefile, "OleFileIO", Ole)
    return lambda sensitivity: bytes([sensitivity])


def titles(db):
    return [row["title"] for row in db.execute("SELECT title FROM document ORDER BY title")]


def test_private_mail_is_left_out(db, tmp_path):
    for name, mark in (
        ("open", ""),
        ("normal", "Sensitivity: Normal\n"),
        ("company", "Sensitivity: Company-Confidential\n"),
        ("private", "Sensitivity: Private\n"),
        ("personal", "sensitivity:  PERSONAL\n"),
    ):
        (tmp_path / f"{name}.eml").write_text(MAIL.format(name, mark))
    assert pipeline.ingest_source(db, Source(type="email", path=tmp_path)) == 2
    assert titles(db) == ["normal", "open"]


def test_private_mail_stored_earlier_is_removed_with_its_traces(db, tmp_path):
    path = tmp_path / "a.eml"
    path.write_text(MAIL.format("a", ""))
    (tmp_path / "b.eml").write_text(MAIL.format("b", "Cc: Bob Ray <bob@x.com>\n"))
    source = Source(type="email", path=tmp_path)
    pipeline.ingest_source(db, source)
    with db:
        secret = knowledge.create(db, "personal", "topic", "Secret plan")
        knowledge.link(db, 1, secret, by_llm=True)
        db.execute("UPDATE entity SET page = 'written from a'")
    path.write_text(MAIL.format("a", "Sensitivity: Private\n"))
    pipeline.ingest_source(db, source)
    assert titles(db) == ["b"]
    assert store.search(db, ["personal"], "Secret body of a")[0]["title"] == "b"
    assert knowledge.find(db, "personal", "Secret plan") is None
    ann = db.execute("SELECT * FROM entity WHERE name = 'Ann Lee'").fetchone()
    assert ann["page"] == ""  # it may quote the private mail


def test_msg_files(tmp_path, msg, monkeypatch):
    monkeypatch.setattr(sources, "to_text", lambda data, suffix: "text")
    for value in range(4):
        (tmp_path / f"{value}.msg").write_bytes(msg(value))
    for kind in ("email", "documents"):
        docs = [doc for _, _, read in sources.units(Source(type=kind, path=tmp_path)) for doc in read(None)]
        assert [doc.excluded for doc in docs] == [False, True, True, True]
        assert [doc.text for doc in docs] == ["text", "", "", ""]


def test_pst_uses_the_mark_that_the_eml_files_lack(tmp_path, msg, monkeypatch):
    def readpst(command, **options):
        assert "-m" in command
        folder = Path(command[command.index("-o") + 1])
        for value in (0, 2):
            (folder / f"{value}.eml").write_text(MAIL.format(value, ""))
            (folder / f"{value}.msg").write_bytes(msg(value))
        (folder / "9.eml").write_text(MAIL.format(9, ""))

    monkeypatch.setattr(sources.subprocess, "run", readpst)
    (tmp_path / "old.pst").touch()
    [(_, _, read)] = sources.units(Source(type="email", path=tmp_path))
    docs = read(None)
    assert [next(docs).excluded, next(docs).excluded] == [False, True]
    with pytest.raises(FileNotFoundError):  # no mark to read: stop, do not guess
        next(docs)


@pytest.mark.parametrize("kind", ["email", "documents"])
def test_msg_indexed_by_an_older_version_is_removed(db, tmp_path, msg, monkeypatch, kind):
    path = tmp_path / "3.msg"
    path.write_bytes(msg(3))
    monkeypatch.setattr(sources, "msg_is_private", lambda data: False)
    monkeypatch.setattr(sources, "to_text", lambda data, suffix: "secret")
    monkeypatch.setattr(sources, "MAIL_VERSION", "v2")
    source = Source(type=kind, path=tmp_path)
    assert pipeline.ingest_source(db, source) == 1
    monkeypatch.undo()
    monkeypatch.setattr(sources, "msg_is_private", lambda data: True)
    pipeline.ingest_source(db, source)
    assert titles(db) == []
