import mailbox
import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from knowledge_page import pipeline, sources
from knowledge_page.config import Source

MAILS = {
    "a": ("Ann Lee <ann@example.com>", "Apollo plan"),
    "b": ("News <noreply@shop.example>", "Big sale"),
    "c": ("Bob Ray <bob@example.com>", "RE: Salary 2025"),
    "d": ("=?utf-8?q?P=C3=A4ivi?= <p@example.com>", "=?utf-8?q?Lis=C3=A4tieto?="),
}


@pytest.fixture
def titles(db, tmp_path):
    folder = tmp_path / "mail"
    folder.mkdir()
    box = mailbox.mbox(folder / "Inbox")
    for name, (sender, title) in MAILS.items():
        box.add(f"From: {sender}\nSubject: {title}\nMessage-ID: <{name}@x>\n\nHi")
    box.close()

    def run(**filters):
        pipeline.ingest_source(db, Source(type="email", path=folder, **filters))
        return [row["title"] for row in db.execute("SELECT title FROM document ORDER BY uri")]

    return run


@pytest.mark.parametrize(
    "filters, left",
    [
        ({"exclude_sender": [r"@shop\."]}, ["Apollo plan", "RE: Salary 2025", "Lisätieto"]),
        ({"exclude_sender": ["^ann lee", "päivi"]}, ["Big sale", "RE: Salary 2025"]),
        ({"exclude_title": ["salary|LISÄ"]}, ["Apollo plan", "Big sale"]),
        ({"exclude_title": ["^salary"]}, ["Apollo plan", "Big sale", "RE: Salary 2025", "Lisätieto"]),
        ({"exclude_sender": ["bob"], "exclude_title": ["sale$"]}, ["Apollo plan", "Lisätieto"]),
    ],
)
def test_matching_mail_is_left_out(titles, filters, left):
    assert titles(**filters) == left


def test_changed_filters_reach_stored_mail(titles):
    assert len(titles()) == 4
    assert "Big sale" not in titles(exclude_title=["sale$"])
    assert len(titles()) == 4


def test_msg_files_are_filtered_too(tmp_path, monkeypatch):
    texts = {"0037001F": "Salary".encode("utf-16-le"), "0C1A001E": b"Bob Ray", "5D01001F": "bob@x.com".encode("utf-16-le")}

    class Ole:
        def __init__(self, data):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def exists(self, name):
            return name.removeprefix("__substg1.0_") in texts

        def listdir(self):
            return []

        def openstream(self, name):
            return sources.io.BytesIO(texts[name.removeprefix("__substg1.0_")])

    monkeypatch.setattr(sources.olefile, "OleFileIO", Ole)
    monkeypatch.setattr(sources, "msg_is_private", lambda data: False)
    monkeypatch.setattr(sources, "to_text", lambda data, suffix: "text")
    (tmp_path / "x.msg").touch()
    for filters, excluded in (
        ({}, False),
        ({"exclude_title": ["^salary$"]}, True),
        ({"exclude_sender": ["bob ray"]}, True),
        ({"exclude_sender": ["^Bob Ray <bob@x.com>"]}, True),
        ({"exclude_sender": ["ann"]}, False),
    ):
        [(_, _, read)] = sources.units(Source(type="email", path=tmp_path, **filters))
        [doc] = read(None)
        assert (doc.title, doc.excluded) == ("Salary", excluded)


def test_example_filters_are_valid():
    for path, start in (("README.md", "exclude_"), ("knowledge.example.toml", "# exclude_")):
        lines = [line.lstrip("# ") for line in Path(path).read_text().splitlines() if line.startswith(start)]
        source = Source(type="email", path=".", **tomllib.loads("\n".join(lines)))
        assert source.exclude_sender[0].search("News <a@newsletter.example.com>")
        assert len(source.exclude_title) == 2


def test_bad_settings_are_refused(tmp_path):
    with pytest.raises(ValidationError, match="exclude_title"):
        Source(type="email", path=tmp_path, exclude_title=["("])
    with pytest.raises(ValidationError, match="only for a source of type email"):
        Source(type="documents", path=tmp_path, exclude_title=["x"])
