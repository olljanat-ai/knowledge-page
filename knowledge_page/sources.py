"""Readers that turn emails, documents and Git commits into Doc objects.

A source yields units: (key, stamp, read). A unit is read again only when its
stamp changes; read() is given the stamp of the previous run.
"""

import email
import email.policy
import hashlib
import io
import logging
import mailbox
import re
import struct
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import getaddresses, parsedate_to_datetime
from functools import cache
from itertools import groupby
from pathlib import Path

import git
import olefile
import webvtt
from markitdown import MarkItDown, StreamInfo
from markitdown.converters import (
    CsvConverter,
    DocxConverter,
    EpubConverter,
    HtmlConverter,
    OutlookMsgConverter,
    PdfConverter,
    PptxConverter,
    XlsConverter,
    XlsxConverter,
)

from . import teams
from .config import Source
from .store import Doc

log = logging.getLogger(__name__)

Unit = tuple[str, str, Callable[[str | None], Iterator[Doc]]]

DOCUMENT_TYPES = {
    ".pdf", ".docx", ".pptx", ".xlsx", ".xls", ".html", ".htm", ".csv", ".epub",
    ".md", ".txt", ".rst", ".org", ".msg", ".vtt",
}  # fmt: skip
PICTURES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".svg", ".webp"}
PLAIN_TYPES = {".md", ".txt", ".rst", ".org", ".vtt"}
MAX_BYTES = 50_000_000
PRIVATE_MARKS = {"personal", "private", "company-confidential", "confidential"}
# Part of the stamp of all mail. Raise it when a change here must reach mail that is stored already.
MAIL_VERSION = "v4"
DOCUMENT_VERSION = "d2"  # the same for documents


@cache
def converter() -> MarkItDown:
    # Not the built-in set: it sends audio to an online service, and reads broken
    # binary files as text.
    result = MarkItDown(enable_builtins=False, enable_plugins=False)
    for each in (
        CsvConverter, DocxConverter, EpubConverter, HtmlConverter, OutlookMsgConverter,
        PdfConverter, PptxConverter, XlsConverter, XlsxConverter,
    ):  # fmt: skip
        result.register_converter(each())
    return result


def to_text(data: bytes, suffix: str) -> str:
    if suffix in PLAIN_TYPES:
        return data.decode("utf-8", "replace")
    info = StreamInfo(extension=suffix)
    return converter().convert_stream(io.BytesIO(data), stream_info=info).markdown


def files(root: Path) -> Iterator[Path]:
    if not root.exists():
        raise FileNotFoundError(root)
    if root.is_file():
        yield root
        return
    for folder, folders, names in root.walk():
        folders[:] = sorted(name for name in folders if not name.startswith("."))
        for name in sorted(names):
            if not name.startswith(".") and (folder / name).is_file():
                yield folder / name


def stamp(path: Path) -> str:
    stat = path.stat()
    return f"{stat.st_mtime_ns}-{stat.st_size}"


def iso(when: datetime) -> str:
    return (when if when.tzinfo else when.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def msg_is_private(data: bytes) -> bool:
    """Whether an Outlook .msg file is marked Personal (1), Private (2) or Confidential (3)."""
    with olefile.OleFileIO(io.BytesIO(data)) as msg:
        # A 32 byte header, then 16 bytes for each property: tag, flags, value.
        properties = msg.openstream("__properties_version1.0").read()[32:]
    return any(
        tag == 0x00360003 and value in (1, 2, 3)
        for tag, _, value, _ in struct.iter_unpack("<IIII", properties[: len(properties) // 16 * 16])
    )


def msg_text(data: bytes, *tags: str) -> str:
    """The first of these text properties that a .msg file has."""
    with olefile.OleFileIO(io.BytesIO(data)) as msg:
        for tag in tags:
            for kind, encoding in (("001F", "utf-16-le"), ("001E", "latin-1")):
                name = f"__substg1.0_{tag}{kind}"
                if msg.exists(name):
                    return msg.openstream(name).read().decode(encoding, "replace").strip("\x00")
    return ""


def msg_people(data: bytes) -> list[tuple[str, str]]:
    """The sender of a .msg file, and the person it was sent for."""
    # The internet address comes before the Exchange one.
    tags = (("0C1A", "5D01", "0C1F"), ("0042", "5D02", "0065"))
    people = [(msg_text(data, name), msg_text(data, *addresses)) for name, *addresses in tags]
    return [person for person in people if any(person)]


def msg_attachments(data: bytes) -> Iterator[tuple[str, bytes]]:
    with olefile.OleFileIO(io.BytesIO(data)) as msg:
        for folder in sorted({path[0] for path in msg.listdir() if path[0].startswith("__attach_version1.0_#")}):
            names = [
                msg.openstream(f"{folder}/__substg1.0_{tag}{kind}").read().decode(encoding, "replace").strip("\x00")
                for tag in ("3707", "3704")  # the long name, then the short one
                for kind, encoding in (("001F", "utf-16-le"), ("001E", "latin-1"))
                if msg.exists(f"{folder}/__substg1.0_{tag}{kind}")
            ]
            content = f"{folder}/__substg1.0_37010102"
            inline = msg.exists(f"{folder}/__substg1.0_3712001F") and Path(names[0] if names else "").suffix.lower() in PICTURES
            if names and msg.exists(content) and not inline:
                yield names[0], msg.openstream(content).read()


def attachment(name: str, data: bytes, date: str | None) -> Doc | None:
    """A file that came with a message. Its content is its identity, so copies are stored once."""
    suffix = Path(name).suffix.lower()
    doc = Doc(
        f"att:{hashlib.sha256(data).hexdigest()}", "attachment", name, "", date, type=suffix[1:], size=len(data)
    )
    if suffix in DOCUMENT_TYPES and len(data) <= MAX_BYTES:
        try:
            if suffix == ".msg":
                if msg_is_private(data):
                    return None
                doc.kind, doc.people = "email", msg_people(data)
                doc.authors = doc.people[:1]
                doc.title = msg_text(data, "0037") or name
                doc.sender = senders(doc.people)
            doc.text = to_text(data, suffix)
        except Exception as error:
            log.warning("Unreadable attachment %s: %s", name, error)
    return doc


def senders(people: list[tuple[str, str]]) -> str:
    return ", ".join(f"{name} <{address}>" for name, address in people)


# Documents


def read_transcript(path: Path) -> tuple[str, list[str]]:
    """The text of a WebVTT meeting transcript, one line per turn, and its speakers."""
    captions = webvtt.from_buffer(io.StringIO(path.read_text("utf-8-sig", "replace")))
    turns = groupby(captions, lambda caption: caption.voice or "")
    lines = []
    speakers = []
    for speaker, group in turns:
        speakers.append(speaker)
        text = " ".join(" ".join(caption.text.split()) for caption in group)
        lines.append(f"{speaker}: {text}" if speaker else text)
    return "\n".join(lines), [name for name in dict.fromkeys(speakers) if name]


def date_in(name: str) -> str | None:
    """The date in a file name: 2025-05-14, 20250514 or 14.5.2025."""
    for pattern, order in (
        (r"(?<!\d)((?:19|20)\d\d)([-_.]?)(\d\d)\2(\d\d)(?!\d)", (1, 3, 4)),
        (r"(?<!\d)(\d\d?)\.(\d\d?)\.((?:19|20)\d\d)(?!\d)", (3, 2, 1)),
    ):
        for match in re.finditer(pattern, name):
            try:
                return iso(datetime(*(int(match[group]) for group in order)))
            except ValueError:
                pass  # digits that are not a date
    return None


def read_document(path: Path) -> Iterator[Doc]:
    # The file's own date is often only when it was copied.
    date = date_in(path.stem) or iso(datetime.fromtimestamp(path.stat().st_mtime, UTC))
    if path.suffix.lower() == ".vtt":
        text, speakers = read_transcript(path)
        people = [(name, "") for name in speakers]
        yield Doc(str(path), "meeting", path.stem, text, date, people, authors=list(people))
        return
    data = path.read_bytes()
    if path.suffix.lower() == ".msg":
        if msg_is_private(data):
            yield Doc(str(path), "email", path.name, "", excluded=True)
            return
        people = msg_people(data)
        files = [attachment(name, content, date) for name, content in msg_attachments(data)]
        yield Doc(
            str(path), "email", path.name, to_text(data, ".msg"), date, people, people[:1],
            [each for each in files if each], sender=senders(people),
        )  # fmt: skip
        return
    yield Doc(str(path), "document", path.name, to_text(data, path.suffix.lower()), date)


def document_units(source: Source) -> Iterator[Unit]:
    for path in files(source.path):
        if path.suffix.lower() not in DOCUMENT_TYPES:
            continue
        if path.stat().st_size > MAX_BYTES:
            log.warning("Skipped %s: larger than %d MB", path, MAX_BYTES // 1_000_000)
            continue
        version = MAIL_VERSION if path.suffix.lower() == ".msg" else DOCUMENT_VERSION
        yield str(path), f"{stamp(path)}-{version}", lambda _, path=path: read_document(path)


# Email


def part_text(part: EmailMessage) -> str:
    try:
        text = part.get_content()
    except LookupError:  # unknown charset
        text = part.get_payload(decode=True).decode("latin-1")
    return to_text(text.encode("utf-8", "replace"), ".html") if "html" in part.get_content_type() else text


def read_attachment(part: EmailMessage, date: str | None) -> list[Doc]:
    """The file, or a forwarded mail together with its own attachments."""
    name = part.get_filename() or ""
    if part.get_content_type() == "message/rfc822":
        raw = part.get_payload(0).as_bytes()
        doc = parse_message(raw)
        if doc.excluded:
            return []
        doc.uri, doc.type, doc.size = f"att:{hashlib.sha256(raw).hexdigest()}", "eml", len(raw)
        inner, doc.attachments = doc.attachments, []
        return [doc, *inner]
    # Logos and other pictures inside the text are not worth a place in the list.
    inline = part.get("Content-ID") or part.get_content_disposition() == "inline"
    if not name or part.get_content_maintype() == "image" and inline:
        return []
    doc = attachment(name, part.get_payload(decode=True) or b"", date)
    return [doc] if doc else []


def parse_message(raw: bytes) -> Doc:
    message = email.message_from_bytes(raw, policy=email.policy.default)

    def header(name: str) -> str:
        try:
            return str(message.get(name) or "")
        except Exception:  # the standard parser raises on some malformed headers
            return ""

    try:
        date = iso(parsedate_to_datetime(header("Date")))
    except (ValueError, OverflowError):
        date = None
    message_id = header("Message-ID").strip() or hashlib.sha256(raw).hexdigest()
    if header("Sensitivity").strip().casefold() in PRIVATE_MARKS:
        return Doc(f"mid:{message_id}", "email", "", "", excluded=True)
    body = message.get_body(("plain", "html"))
    shown = [f"{name}: {header(name)}" for name in ("From", "To", "Cc", "Date") if header(name)]
    parts = ["\n".join(shown), part_text(body) if body else ""]
    attachments = [each for part in message.iter_attachments() for each in read_attachment(part, date)]
    parts.append("\n".join(f"Attachment: {each.title}" for each in attachments))
    people = {
        # One header at a time: getaddresses drops everybody when one is empty or malformed.
        name: [person for person in getaddresses([header(name)]) if any(person)]
        for name in ("From", "To", "Cc")
    }
    return Doc(
        uri=f"mid:{message_id}",
        kind="email",
        title=header("Subject"),
        text="\n\n".join(part for part in parts if part),
        date=date,
        sender=header("From"),
        people=sum(people.values(), []),
        authors=people["From"],
        attachments=attachments,
    )


def parse_or_skip(raw: bytes, origin: Path) -> Iterator[Doc]:
    try:
        doc = parse_message(raw)
    except Exception as error:
        log.warning("Skipped an unreadable message in %s: %s", origin, error)
        return
    yield doc


def read_mbox(path: Path) -> Iterator[Doc]:
    box = mailbox.mbox(path, create=False)
    try:
        for key in box.iterkeys():
            yield from parse_or_skip(box.get_bytes(key), path)
    finally:
        box.close()


def read_pst(path: Path) -> Iterator[Doc]:
    with tempfile.TemporaryDirectory() as folder:
        # The .eml files lack the private mark, so -m writes a .msg file next to each.
        command = ["readpst", "-q", "-m", "-t", "e", "-o", folder, str(path.resolve())]
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
        for file in files(Path(folder)):
            if file.suffix != ".eml":
                continue
            for doc in parse_or_skip(file.read_bytes(), path):
                # Fails when the .msg file is missing: better no mail than a private one.
                doc.excluded = doc.excluded or msg_is_private(file.with_suffix(".msg").read_bytes())
                yield doc


def read_message(path: Path) -> Iterator[Doc]:
    yield from parse_or_skip(path.read_bytes(), path)


def read_msg(path: Path) -> Iterator[Doc]:
    data = path.read_bytes()
    for doc in read_document(path):
        if doc.excluded:
            yield doc
            continue
        doc.title = msg_text(data, "0037") or doc.title
        yield doc


def apply_filters(docs: Iterator[Doc], source: Source) -> Iterator[Doc]:
    def unwanted(doc: Doc) -> bool:
        return doc.excluded or any(
            re.search(pattern.pattern, text, re.IGNORECASE)
            for patterns, text in ((source.exclude_sender, doc.sender), (source.exclude_title, doc.title))
            for pattern in patterns
        )

    for doc in docs:
        doc.excluded = unwanted(doc)
        # Also a mail that is attached to another one.
        doc.attachments = [each for each in doc.attachments if each.kind != "email" or not unwanted(each)]
        yield doc


def is_mbox(path: Path) -> bool:
    with path.open("rb") as file:
        return file.read(5) == b"From "


def email_units(source: Source) -> Iterator[Unit]:
    # In the stamp, so that a changed filter reaches the mail that is stored already.
    version = MAIL_VERSION
    if source.exclude_sender or source.exclude_title:
        filters = [[each.pattern for each in every] for every in (source.exclude_sender, source.exclude_title)]
        version += "-" + hashlib.sha256(repr(filters).encode()).hexdigest()[:12]
    for path in files(source.path):
        suffix = path.suffix.lower()
        if suffix == ".pst":
            read = read_pst
        elif suffix == ".msg":
            read = read_msg
        elif suffix == ".eml" or path.parent.name in ("cur", "new"):  # Maildir
            read = read_message
        elif is_mbox(path):  # Thunderbird's mbox files have no suffix
            read = read_mbox
        else:
            continue
        yield str(path), f"{stamp(path)}-{version}", lambda _, path=path, read=read: apply_filters(
            read(path), source
        )


# Git


def read_commits(folder: Path, author: str, previous: str | None) -> Iterator[Doc]:
    with git.Repo(folder) as repo:
        revisions = "HEAD"
        if previous:
            try:
                repo.git.cat_file("-e", previous)
                revisions = f"{previous}..HEAD"
            except git.GitCommandError:
                pass  # the commit is gone after a history rewrite: read it all again
        options = {"author": author, "fixed_strings": True, "regexp_ignore_case": True}
        for commit in repo.iter_commits(revisions, **(options if author else {})):
            message = commit.message
            if isinstance(message, bytes):
                message = message.decode("utf-8", "replace")
            people = [(commit.author.name or "", commit.author.email or "")]
            changed = "\n".join(str(name) for name in commit.stats.files)
            yield Doc(
                uri=f"git:{folder.name}:{commit.hexsha}",
                kind="commit",
                title=f"{folder.name}: {message.partition('\n')[0]}",
                text=f"Repository: {folder.name}\nCommit: {commit.hexsha}\n"
                f"Author: {commit.author.name} <{commit.author.email}>\n\n"
                f"{message}\n\nChanged files:\n{changed}",
                date=iso(commit.committed_datetime),
                people=people,
            )


def repositories(root: Path) -> Iterator[Path]:
    if not root.exists():
        raise FileNotFoundError(root)
    for folder, folders, names in root.walk():
        # .git is a file in worktrees and submodules; a bare repository has none.
        if ".git" in folders or ".git" in names or ("HEAD" in names and "objects" in folders):
            yield folder
            folders.clear()
        folders[:] = sorted(name for name in folders if not name.startswith("."))


def git_units(source: Source) -> Iterator[Unit]:
    for folder in repositories(source.path):
        with git.Repo(folder) as repo:
            if not repo.head.is_valid():
                continue
            head = repo.head.commit.hexsha
        read = lambda previous, folder=folder: read_commits(folder, source.author, previous)  # noqa: E731
        yield f"{folder}|{source.author}", head, read


def units(source: Source, teams_cache: Path | None = None) -> Iterator[Unit]:
    if source.type == "teams":
        session = teams.Session(source, teams_cache)
        return teams.units(session.token, session.file_token if source.files else None)
    readers = {"email": email_units, "documents": document_units, "git": git_units}
    return readers[source.type](source)
