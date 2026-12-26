"""Who may see what: personal data in messages, sensitive topics and removed topics."""

import hashlib
import re
import sqlite3
from pathlib import Path

from . import knowledge
from .knowledge import ME, OTHERS
from .store import Doc, connect, delete, digest, marks, save_chunks

MANAGER = "manager"  # the role that opens sensitive topics, next to the roles that are spaces

# Personal data in messages

MESSAGES = ("email", "chat", "meeting")

HEADER = re.compile(
    r"^[> \t*]*(from|to|cc|bcc|reply-to|lähettäjä|vastaanottaja|kopio|från|till|kopia|von|an)[ \t]*:[ \t*]*"
    r"((?:[^\n]*[;,][ \t]*\n)*[^\n]*)$\n?",
    re.IGNORECASE | re.MULTILINE,
)
# A line like "To: do before Monday" is not a header. One with an address, or next to another header, is.
NEXT_TO = re.compile(
    r"[>\s*]*(from|sent|to|cc|bcc|reply-to|date|subject|lähettäjä|lähetetty|vastaanottaja|kopio|päivämäärä|aihe|"
    r"från|skickat|till|kopia|datum|ämne|von|gesendet|an|betreff)\s*:",
    re.IGNORECASE,
)
FROM = {"from", "lähettäjä", "från", "von"}
WROTE = re.compile(
    r"^(?:[>\s]*On [^\n]{5,200}\n)?[^\n]{0,200}\b(?:wrote|kirjoitti|skrev|schrieb)\s*:[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
ADDRESS = re.compile(r"(?:mailto:)?[\w.+'-]+@[\w-]+(?:\.[\w-]+)+", re.IGNORECASE)
PHONE = re.compile(r"(?<![\w/.+-])(?:\+\d[\d ()-]{6,}\d|(?=(?:\d[ -]?){8,12}(?!\d))0[1-9][\d -]*\d)(?![\w/-])")
IDENTITY = re.compile(r"(?<!\w)\d{6}[-+A-FU-Y]\d{3}[0-9A-Y](?!\w)")  # Finnish personal identity code
# Finnish, Swedish and English endings, so that "Liisalle" and "Bob's" go too.
ENDING = r"(?::?(?:n|a|ä|in|ia|iä|lle|lla|llä|lta|ltä|ssa|ssä|sta|stä|ille|illa|illä|ilta|iltä)|['’]?s)?"
SHARED = {
    "info", "billing", "invoice", "invoices", "support", "sales", "noreply", "no-reply", "donotreply", "admin",
    "office", "help", "helpdesk", "service", "news", "newsletter", "notifications", "contact", "laskutus", "tuki",
}  # fmt: skip
WORDS = {"April", "May", "June", "August", "The", "And", "For", "Team", "Support", "Service"}  # also names


def words(name: str) -> list[str]:
    return re.findall(r"[^\W\d_][\w'’-]*", name)


def same(name: str) -> str:
    """The same for "Ann Lee" and "Lee, Ann"."""
    return " ".join(sorted(knowledge.key(word) for word in words(name)))


def is_company(name: str, address: str) -> bool:
    """Fabrikam Billing <billing@fabrikam.example> is not a person, and its name is worth keeping."""
    local, _, domain = address.casefold().partition("@")
    parts = [word.casefold() for word in words(name)]
    if not domain or not parts:
        return False
    # Notifications come from shared addresses under the names of people, so the name must fit too.
    return (len(parts[0]) > 3 and parts[0] in domain and parts[0] not in local) or (
        local in SHARED and any(part in SHARED for part in parts)
    )


def people_in(text: str) -> list[tuple[str, str]]:
    """The people in the value of a header, also in "Lee, Ann" and "Ann Lee; Bob Ray"."""
    found = []
    for part in re.split(r";|(?<=>),|\n", text):
        address = ADDRESS.search(part)
        name = re.sub(r"[<\[(].*", "", ADDRESS.sub("", part)).strip(" '\"*,>")
        if name or address:
            found.append((name, address[0].removeprefix("mailto:") if address else ""))
    if len(found) == 1 and not found[0][1] or not found:
        return found
    # Plain addresses with commas between them.
    return found + [("", address.removeprefix("mailto:")) for address in ADDRESS.findall(text)]


def headers(text: str) -> list[re.Match]:
    found = []
    for match in HEADER.finditer(text):
        before, after = text[: match.start()].removesuffix("\n"), text[match.end() :]
        if re.match(r"\W*[A-ZÅÄÖ]", match[2]):  # like a name: some mail has empty lines between the headers
            before, after = before.rstrip("\n"), after.lstrip("\n")
        before, after = before.rpartition("\n")[2], after.partition("\n")[0]
        if "@" in match[2] or NEXT_TO.match(before) or NEXT_TO.match(after):
            found.append(match)
    return found


class Names:
    """The people of one message, and what to write in place of their names."""

    def __init__(self, me: list[str]):
        self.addresses = {knowledge.key(each) for each in me if "@" in each}
        self.mine = {same(each) for each in me if "@" not in each}
        self.found: dict[str, str] = {}

    def is_me(self, name: str, address: str) -> bool:
        return knowledge.key(address) in self.addresses or bool(name) and same(name) in self.mine

    def add(self, people: list[tuple[str, str]]) -> None:
        # Two rounds: my address in one place tells my name in another.
        for name, address in people:
            if name and knowledge.key(address) in self.addresses:
                self.mine.add(same(name))
        for name, address in people:
            name = ADDRESS.sub("", name).strip(" '\"<>()*")
            if name and not is_company(name, address):
                self.found[name] = "[me]" if self.is_me(name, address) else "[other]"

    def who(self, name: str, address: str = "") -> str:
        return "me" if self.is_me(name, address) else "others"

    def clean(self, text: str) -> str:
        text = PHONE.sub("[phone]", IDENTITY.sub("[id]", ADDRESS.sub("[email]", text)))
        # Whole names first, then their parts: a greeting has only the first name.
        for name, mark in sorted(self.found.items(), key=lambda item: -len(item[0])):
            parts = words(name)
            for each in (name, ", ".join([parts[-1], " ".join(parts[:-1])]) if len(parts) > 1 else name):
                text = re.sub(rf"(?<!\w){re.escape(each)}{ENDING}(?!\w)", mark, text, flags=re.IGNORECASE)
        for name, mark in self.found.items():
            for part in words(name):
                if len(part) > 2 and part[0].isupper() and part not in WORDS:
                    text = re.sub(rf"(?<!\w)(?:{re.escape(part)}{ENDING}|{re.escape(part.upper())})(?!\w)", mark, text)
        return re.sub(r"(\[(?:me|other)\])(?:\s+\1)+", r"\1", text)


def strip(doc: Doc, me: list[str]) -> Doc:
    """Take the people out of a message. What is left says only whether I or somebody else wrote it.

    This finds the people that the message itself names as senders, recipients and speakers.
    redact() takes out those that are only mentioned, after the LLM has read the message.
    """
    if doc.kind not in MESSAGES:
        return doc
    names = Names(me)
    names.add(doc.people + doc.authors)
    found = headers(doc.text)
    for match in found:
        names.add(people_in(match[2]))
    for match in WROTE.finditer(doc.text):
        names.add(re.findall(r"([^\W\d_][\w'’-]*(?: [^\W\d_][\w'’-]*){1,3})\s*[<(\[]+([^\s<>()]+@[^\s<>()\]]+)", match[0]))

    starts = {match.start() for match in found}

    def header(match: re.Match) -> str:
        if match.start() not in starts:
            return match[0]
        if match[1].casefold() not in FROM:
            return ""
        people = people_in(match[2])
        if any(names.is_me(*person) for person in people):
            return "From: me\n"
        company = next((name for name, address in people if name and is_company(name, address)), "")
        return f"From: others ({company})\n" if company else "From: others\n"

    def wrote(match: re.Match) -> str:
        mine = any(names.is_me(name, "") for name in names.found if name in match[0])
        mine = mine or any(address in match[0].casefold() for address in names.addresses)
        return "Earlier, from me:" if mine else "Earlier, from others:"

    text = WROTE.sub(wrote, HEADER.sub(header, doc.text))
    for name, _ in sorted(doc.authors, key=lambda author: -len(author[0])):
        if name:  # the speaker at the start of a line
            text = re.sub(rf"^(\d\d:\d\d )?{re.escape(name)}: ", rf"\g<1>{names.who(name)}: ", text, flags=re.MULTILINE)
    doc.text = re.sub(r"\n{3,}", "\n\n", names.clean(text))
    doc.title = re.sub(r"\[(?:me|other)\](?:, \[(?:me|other)\])*(?= \d{4}-\d\d-\d\d$)", "private chat", names.clean(doc.title))
    for each in doc.attachments:
        each.title = names.clean(each.title)
        if each.kind == "email":  # a forwarded message
            strip(each, me)
            each.people = []
    doc.people = [({"me": ME, "others": OTHERS}[who], "") for who in dict.fromkeys(names.who(*each) for each in doc.authors)]
    doc.authors, doc.sender = [], ""
    return doc


def redact(db: sqlite3.Connection, doc: sqlite3.Row, people: list[str]) -> None:
    """Take out people that the LLM found in the text of a stored message, but who are not in its headers."""
    names = Names([])
    for name in people:
        parts = words(name)
        # Not single words, and not what is known as something else: small models mix up the kinds.
        known = [
            db.execute("SELECT kind FROM entity WHERE id = ?", (found,)).fetchone()["kind"]
            for each in [name, *parts]
            if (found := knowledge.find(db, doc["space"], each))
        ]
        if len(parts) > 1 and all(part[0].isupper() for part in parts) and set(known) <= {"person"}:
            names.found[name] = "[other]"
    row = db.execute("SELECT title, text, summary FROM document WHERE id = ?", (doc["id"],)).fetchone()
    title, text, summary = (names.clean(row[each]) if names.found else row[each] for each in ("title", "text", "summary"))
    if (title, text) != (row["title"], row["text"]):
        # Remembered, so that the next sync does not take the original for a change.
        db.execute("INSERT OR IGNORE INTO redacted VALUES (?, ?)", (doc["id"], digest(row["title"], row["text"])))
        save_chunks(db, doc["id"], title, text)
    db.execute("UPDATE document SET title = ?, text = ?, summary = ? WHERE id = ?", (title, text, summary, doc["id"]))


def setting_changed(db: sqlite3.Connection, strip_personal_data: bool, me: list[str]) -> bool:
    """After a change, everything is read again, so that it reaches what is stored already. Returns whether it is."""
    value = hashlib.sha256(repr((strip_personal_data, sorted(me))).encode()).hexdigest() if strip_personal_data else "keep"
    row = db.execute("SELECT value FROM meta WHERE key = 'personal_data'").fetchone()
    if (row["value"] if row else "keep") == value:
        return False
    with db:
        db.execute("INSERT OR REPLACE INTO meta VALUES ('personal_data', ?)", (value,))
        stored = db.execute("DELETE FROM unit").rowcount > 0
        db.execute("UPDATE entity SET page = ''")  # they can have names in them
    return stored


def left_behind(db: sqlite3.Connection) -> int:
    """Messages that still have names, because their source is gone and they could not be read again."""
    return db.execute(
        f"""SELECT count(DISTINCT d.id) FROM document d JOIN doc_entity ON doc_id = d.id
        JOIN entity e ON e.id = entity_id
        WHERE d.kind IN ({marks(MESSAGES)}) AND e.kind = 'person' AND NOT by_llm AND name NOT IN (?, ?)""",
        (*MESSAGES, ME, OTHERS),
    ).fetchone()[0]


# Topics: which documents are about them


def topic_words(db: sqlite3.Connection, entity_id: int) -> list[str]:
    """The names of a topic that are long enough to look for in a text."""
    rows = db.execute("SELECT key FROM main.alias WHERE entity_id = ? ORDER BY key", (entity_id,))
    return [row["key"] for row in rows if len("".join(re.findall(r"\w", row["key"]))) > 2]


def about(db: sqlite3.Connection, entity_id: int) -> set[int]:
    """Documents that are linked to the topic or have its name in them, and their attachments.

    The text counts too: the LLM does not link every document, and not before it is analysed.
    """
    found = {row[0] for row in db.execute("SELECT doc_id FROM main.doc_entity WHERE entity_id = ?", (entity_id,))}
    for name in topic_words(db, entity_id):
        phrase = " ".join(re.findall(r"\w+", name))
        rows = db.execute(
            """SELECT DISTINCT c.doc_id FROM main.chunk_fts f JOIN main.chunk c ON c.id = f.rowid
            JOIN main.document d ON d.id = c.doc_id
            WHERE chunk_fts MATCH ? AND d.space = (SELECT space FROM main.entity WHERE id = ?)""",
            (f'"{phrase}"*' if len(phrase) > 3 else f'"{phrase}"', entity_id),
        )
        found |= {row[0] for row in rows}
    # What somebody answered to a question that such a document raised.
    found |= {
        row["id"]
        for row in db.execute(
            """SELECT d.id, q.doc_id FROM main.question q
            JOIN main.document d ON d.space = q.space AND d.uri = 'answer:' || q.subject WHERE answered"""
        )
        if row["doc_id"] in found
    }
    return found | {
        row["doc_id"]
        for row in db.execute("SELECT doc_id, parent_id FROM main.attachment")
        if row["parent_id"] in found
    }


def link_summaries(db: sqlite3.Connection, entity_id: int, doc_id: int | None = None) -> None:
    """Link the documents whose summary names the topic: the LLM can know it from an earlier answer."""
    names = topic_words(db, entity_id)
    for row in db.execute(
        """SELECT id, summary FROM document WHERE id = coalesce(?, id) AND summary != ''
        AND space = (SELECT space FROM entity WHERE id = ?)""",
        (doc_id, entity_id),
    ).fetchall():
        if any(name in knowledge.key(row["summary"]) for name in names):
            knowledge.link(db, row["id"], entity_id, by_llm=True)


def protect(db: sqlite3.Connection, doc: sqlite3.Row) -> None:
    """After an analysis: what is about a sensitive topic must not stay on a page that others see."""
    for row in db.execute("SELECT entity_id FROM sensitive JOIN entity ON id = entity_id WHERE space = ?", (doc["space"],)).fetchall():
        link_summaries(db, row["entity_id"], doc["id"])
    if db.execute(
        "SELECT 1 FROM doc_entity WHERE doc_id = ? AND entity_id IN (SELECT entity_id FROM sensitive)", (doc["id"],)
    ).fetchone():
        clear_pages(db, {doc["id"]})


# Sensitive topics


def sensitive(db: sqlite3.Connection, spaces: list[str]) -> list[sqlite3.Row]:
    return db.execute(
        f"""SELECT e.* FROM main.sensitive JOIN main.entity e ON e.id = entity_id
        WHERE space IN ({marks(spaces)}) ORDER BY name""",
        spaces,
    ).fetchall()


def mark_sensitive(db: sqlite3.Connection, entity_id: int) -> None:
    with db:
        db.execute("INSERT OR IGNORE INTO sensitive VALUES (?)", (entity_id,))
        link_summaries(db, entity_id)
        clear_pages(db, about(db, entity_id))


def unmark_sensitive(db: sqlite3.Connection, entity_id: int) -> None:
    with db:
        db.execute("DELETE FROM sensitive WHERE entity_id = ?", (entity_id,))
        # A manager may have written it from documents that are still hidden for another reason.
        db.execute("UPDATE entity SET page = '' WHERE id = ?", (entity_id,))


def clear_pages(db: sqlite3.Connection, doc_ids: set[int]) -> None:
    """Drop the pages that can hold something from these documents."""
    for doc_id in doc_ids:
        db.execute(
            "UPDATE entity SET page = '' WHERE id IN (SELECT entity_id FROM doc_entity WHERE doc_id = ?)", (doc_id,)
        )


def restrict(db: sqlite3.Connection, roles: list[str]) -> list[str]:
    """Limit the connection to what these roles may see. Returns their spaces.

    Views with the names of the tables hide sensitive topics from every query on this
    connection, so no query can forget to. Changes need another connection: views are read-only.
    """
    spaces = [role for role in roles if role != MANAGER]
    topics = [row[0] for row in db.execute("SELECT entity_id FROM sensitive")]
    if MANAGER in roles or not topics:
        return spaces
    hidden = set().union(*(about(db, entity_id) for entity_id in topics))
    db.execute("CREATE TEMP TABLE hidden_document (id INTEGER PRIMARY KEY)")
    db.executemany("INSERT INTO hidden_document VALUES (?)", [(doc_id,) for doc_id in hidden])
    db.execute("CREATE TEMP TABLE hidden_entity (id INTEGER PRIMARY KEY)")
    db.executemany("INSERT INTO hidden_entity VALUES (?)", [(entity_id,) for entity_id in topics])
    # Things that are known only from hidden documents.
    db.execute(
        """INSERT OR IGNORE INTO hidden_entity SELECT DISTINCT entity_id FROM main.doc_entity l
        WHERE doc_id IN (SELECT id FROM hidden_document) AND NOT EXISTS (
            SELECT 1 FROM main.doc_entity o WHERE o.entity_id = l.entity_id
                AND o.doc_id NOT IN (SELECT id FROM hidden_document))"""
    )
    documents, entities = "(SELECT id FROM hidden_document)", "(SELECT id FROM hidden_entity)"
    for table, shown in {
        "document": f"id NOT IN {documents}",
        "chunk": f"doc_id NOT IN {documents}",
        "attachment": f"doc_id NOT IN {documents} AND parent_id NOT IN {documents}",
        "entity": f"id NOT IN {entities}",
        "alias": f"entity_id NOT IN {entities}",
        "deprecated": f"entity_id NOT IN {entities}",
        "doc_entity": f"doc_id NOT IN {documents} AND entity_id NOT IN {entities}",
        "question": f"coalesce(doc_id, 0) NOT IN {documents} AND coalesce(entity_a, 0) NOT IN {entities} "
        f"AND coalesce(entity_b, 0) NOT IN {entities}",
    }.items():
        db.execute(f"CREATE TEMP VIEW {table} AS SELECT * FROM main.{table} WHERE {shown}")
    db.commit()
    return spaces


def page_reader(path: Path, spaces: list[str], entity_id: int) -> sqlite3.Connection | None:
    """A connection with what may go on the page of an entity, or None when there is nothing.

    Everybody in the space reads the page, so it must not hold what is only for managers. Only
    the page of a sensitive topic itself may.
    """
    db = connect(path)
    if db.execute("SELECT 1 FROM sensitive WHERE entity_id = ?", (entity_id,)).fetchone():
        return db
    restrict(db, spaces)
    if db.execute("SELECT 1 FROM entity WHERE id = ?", (entity_id,)).fetchone():
        return db
    db.close()
    return None


# Removed topics


def remove_topic(db: sqlite3.Connection, entity: sqlite3.Row) -> int:
    """Delete everything about a topic, and never store it again. Returns the number of documents."""
    with db:
        link_summaries(db, entity["id"])
    doc_ids = about(db, entity["id"])
    names = topic_words(db, entity["id"])
    # Overwrite the deleted text on disk too.
    db.execute("PRAGMA secure_delete = ON")
    with db:
        db.execute("INSERT INTO chunk_fts (chunk_fts, rank) VALUES ('secure-delete', 1)")
        db.execute("INSERT OR IGNORE INTO removed (space, name) VALUES (?, ?)", (entity["space"], entity["name"]))
        removed_id = db.execute(
            "SELECT id FROM removed WHERE space = ? AND name = ?", (entity["space"], entity["name"])
        ).fetchone()["id"]
        db.executemany("INSERT OR IGNORE INTO removed_word VALUES (?, ?)", [(removed_id, name) for name in names])
        db.executemany(
            "INSERT OR IGNORE INTO removed_document SELECT ?, uri FROM document WHERE id = ?",
            [(removed_id, doc_id) for doc_id in doc_ids],
        )
        delete(db, list(doc_ids))
        db.execute("DELETE FROM entity WHERE id = ?", (entity["id"],))
        db.executemany("DELETE FROM question WHERE space = ? AND subject = ?", [(entity["space"], name) for name in names])
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return len(doc_ids)


def removed(db: sqlite3.Connection, spaces: list[str]) -> list[sqlite3.Row]:
    return db.execute(
        f"""SELECT r.*, (SELECT count(*) FROM removed_document WHERE removed_id = r.id) AS count
        FROM removed r WHERE space IN ({marks(spaces)}) ORDER BY name""",
        spaces,
    ).fetchall()


def allow_again(db: sqlite3.Connection, removed_id: int) -> None:
    """Let the next sync read the topic again."""
    with db:
        db.execute("DELETE FROM removed WHERE id = ?", (removed_id,))
        db.execute("DELETE FROM unit")


class Removed:
    """Recognises what must not come back into a space."""

    def __init__(self, db: sqlite3.Connection, space: str):
        rows = db.execute("SELECT word FROM removed_word JOIN removed ON id = removed_id WHERE space = ?", (space,))
        patterns = [
            r"\W+".join(re.escape(part) for part in re.findall(r"\w+", row["word"])) + (r"\w*" if len(row["word"]) > 3 else "")
            for row in rows
        ]
        self.pattern = re.compile(rf"(?<!\w)(?:{'|'.join(patterns)})(?!\w)", re.IGNORECASE) if patterns else None
        self.uris = {
            row["uri"]
            for row in db.execute("SELECT uri FROM removed_document JOIN removed ON id = removed_id WHERE space = ?", (space,))
        }

    def __call__(self, doc: Doc) -> bool:
        return doc.uri in self.uris or bool(self.pattern and self.pattern.search(f"{doc.title}\n{doc.text}"))

    def apply(self, doc: Doc) -> Doc:
        doc.excluded = doc.excluded or self(doc)
        doc.attachments = [each for each in doc.attachments if not self(each)]
        return doc
