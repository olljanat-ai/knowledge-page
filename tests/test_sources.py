import mailbox
import shutil
from email.message import EmailMessage

import docx
import git
import openpyxl
import pytest

from knowledge_page import config, sources
from knowledge_page.config import Source


def read(source, previous=None):
    return [doc for _, _, reader in sources.units(source) for doc in reader(previous)]


def message(subject="Hello", body="Body text", **headers):
    mail = EmailMessage()
    mail["Subject"] = subject
    mail["From"] = "Ann Lee <ann@example.com>"
    mail["To"] = "Bob <bob@example.com>"
    mail["Date"] = "Mon, 01 Jan 2024 12:00:00 +0200"
    mail["Message-ID"] = headers.get("id", "<1@example.com>")
    mail.set_content(body)
    return mail


def test_example_config_is_valid(monkeypatch):
    monkeypatch.setenv("KP_CONFIG", "knowledge.example.toml")
    assert [source.type for source in config.load().source] == ["email", "documents", "git"]


def test_documents(tmp_path):
    (tmp_path / "note.md").write_text("Äiti said hi", "utf-8")
    (tmp_path / "song.mp3").write_bytes(b"x")
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "a.txt").write_text("no")
    (tmp_path / "data.csv").write_text("name,total\nAnn,7")
    book = openpyxl.Workbook()
    book.active["A1"] = "Budget row"
    book.save(tmp_path / "sheet.xlsx")
    (tmp_path / "page.html").write_text("<h1>Heading</h1><script>x()</script>")
    word = docx.Document()
    word.add_paragraph("Quarterly plan")
    word.save(tmp_path / "plan.docx")
    docs = {doc.title: doc.text for doc in read(Source(type="documents", path=tmp_path))}
    assert docs.keys() == {"note.md", "plan.docx", "data.csv", "sheet.xlsx", "page.html"}
    assert docs["note.md"] == "Äiti said hi"
    assert "Quarterly plan" in docs["plan.docx"]
    assert "Ann" in docs["data.csv"] and "Budget row" in docs["sheet.xlsx"]
    assert docs["page.html"].strip() == "# Heading"


def test_missing_path_is_an_error(tmp_path):
    for kind in ("email", "documents", "git"):
        with pytest.raises(FileNotFoundError):
            read(Source(type=kind, path=tmp_path / "gone"))


def test_mbox_without_suffix_and_attachment(tmp_path):
    mail = message()
    mail.add_attachment("Invoice total 42", filename="invoice.txt")
    box = mailbox.mbox(tmp_path / "Inbox")
    box.add(mail)
    box.add(message("Second", id="<2@example.com>"))
    box.close()
    (tmp_path / "Inbox.msf").write_text("thunderbird index")
    first, second = read(Source(type="email", path=tmp_path))
    assert (first.uri, first.title) == ("mid:<1@example.com>", "Hello")
    assert first.date == "2024-01-01T10:00:00+00:00"
    assert first.people == [("Ann Lee", "ann@example.com"), ("Bob", "bob@example.com")]
    assert "Body text" in first.text and "Attachment: invoice.txt" in first.text
    assert [(each.title, each.text) for each in first.attachments] == [("invoice.txt", "Invoice total 42\n")]
    assert second.title == "Second"


def test_maildir_and_html_mail(tmp_path):
    mail = message()
    mail.set_content("<style>p{}</style><p>Rich <b>text</b></p>", subtype="html")
    mailbox.Maildir(tmp_path / "box").add(mail)
    [doc] = read(Source(type="email", path=tmp_path))
    assert "Rich **text**" in doc.text


def test_sender_is_kept_when_other_headers_are_missing_or_broken(tmp_path):
    for name, more in (("a", ""), ("b", "To: broken <a@b@c>, <\n")):
        (tmp_path / f"{name}.eml").write_text(f"From: Ann Lee <ann@example.com>\n{more}\nHi")
    for doc in read(Source(type="email", path=tmp_path)):
        assert ("Ann Lee", "ann@example.com") in doc.people


def test_malformed_mail_is_read(tmp_path):
    (tmp_path / "bad.eml").write_bytes(
        b"Subject: Old\nDate: nonsense\nContent-Type: text/plain; charset=no-such\n\ncaf\xe9"
    )
    [doc] = read(Source(type="email", path=tmp_path))
    assert doc.title == "Old" and doc.date is None and "café" in doc.text


@pytest.mark.skipif(not shutil.which("readpst"), reason="readpst is not installed")
def test_broken_pst_is_an_error(tmp_path):
    (tmp_path / "old.pst").write_bytes(b"not a pst")
    with pytest.raises(Exception):
        read(Source(type="email", path=tmp_path))


def commit(repo, name, author):
    path = f"{repo.working_dir}/{name}"
    open(path, "w").close()
    repo.index.add([path])
    return repo.index.commit(f"Add {name}\n\nDetails", author=author, committer=author).hexsha


def test_git_filters_author_and_reads_only_new_commits(tmp_path):
    ann, bob = git.Actor("Ann", "ann@example.com"), git.Actor("Bob", "bob@example.com")
    git.Repo.init(tmp_path / "empty")
    repo = git.Repo.init(tmp_path / "group" / "tool")
    first = commit(repo, "a.py", ann)
    commit(repo, "b.py", bob)
    everyone = Source(type="git", path=tmp_path)
    assert len(read(everyone)) == 2
    [doc] = read(Source(type="git", path=tmp_path, author="ANN@example.com"))
    assert doc.uri == f"git:tool:{first}"
    assert doc.title == "tool: Add a.py"
    assert "Details" in doc.text and doc.text.endswith("a.py")
    assert [doc.title for doc in read(everyone, first)] == ["tool: Add b.py"]
    assert len(read(everyone, "0" * 40)) == 2  # rewritten history


@pytest.mark.parametrize(
    "name, date",
    [
        ("Apollo weekly 2025-05-14", "2025-05-14"),
        ("scan_20250514_0930", "2025-05-14"),
        ("Pöytäkirja 4.5.2025", "2025-05-04"),
        ("invoice 20251399", None),
        ("order 120250514", None),
        ("notes 2025", None),
    ],
)
def test_date_in_file_name(name, date):
    found = sources.date_in(name)
    assert (found and found[:10]) == date


def test_file_name_date_beats_the_file_date(tmp_path):
    path = tmp_path / "Weekly 2025-05-14.txt"
    path.write_text("x")
    [doc] = sources.read_document(path)
    assert doc.date.startswith("2025-05-14")
