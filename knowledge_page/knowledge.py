"""Entities, the map between them and documents, and clarification questions."""

import re
import sqlite3

from rapidfuzz import fuzz, process, utils

from .store import Doc, clean, delete, marks, save_document

# Who wrote a message, when personal data is left out.
ME, OTHERS = "Me", "Others"


def key(name: str) -> str:
    return " ".join(name.casefold().split())


def find(db: sqlite3.Connection, space: str, name: str) -> int | None:
    row = db.execute(
        "SELECT entity_id FROM alias WHERE space = ? AND key = ?", (space, key(name))
    ).fetchone()
    return row and row["entity_id"]


def add_alias(db: sqlite3.Connection, space: str, name: str, entity_id: int) -> None:
    db.execute("INSERT OR IGNORE INTO alias VALUES (?, ?, ?)", (space, key(name), entity_id))


def create(db: sqlite3.Connection, space: str, kind: str, name: str) -> int:
    lookalike = None if "@" in name else similar(db, space, kind, name)
    entity_id = db.execute(
        "INSERT INTO entity (space, kind, name) VALUES (?, ?, ?)", (space, kind, name)
    ).lastrowid
    add_alias(db, space, name, entity_id)
    if lookalike:
        ask_same(db, space, lookalike, entity_id)
    return entity_id


def similar(db: sqlite3.Connection, space: str, kind: str, name: str) -> int | None:
    # shortcut: compares with every name of the kind, block by prefix past ~50k names
    names = {
        row["id"]: row["name"]
        for row in db.execute("SELECT id, name FROM entity WHERE space = ? AND kind = ?", (space, kind))
        # "Invoice 17" and "Invoice 18" look alike but are different things.
        if re.findall(r"\d+", row["name"]) == re.findall(r"\d+", name)
    }
    match = process.extractOne(
        name, names, scorer=fuzz.token_sort_ratio, processor=utils.default_process, score_cutoff=88
    )
    return match and match[2]


def ask_same(db: sqlite3.Connection, space: str, first: int, second: int) -> None:
    names = [
        db.execute("SELECT name FROM entity WHERE id = ?", (entity_id,)).fetchone()["name"]
        for entity_id in (first, second)
    ]
    db.execute(
        """INSERT OR IGNORE INTO question (space, subject, text, entity_a, entity_b)
        VALUES (?, ?, ?, ?, ?)""",
        (space, f"same:{first}:{second}", "Are “{}” and “{}” the same?".format(*names), first, second),
    )


def person(db: sqlite3.Connection, space: str, name: str, address: str) -> int | None:
    """Find or create a person. The address decides, because names are not unique."""
    name, address = clean(name).strip(" '\""), clean(address).strip()
    if key(name) == key(address):
        name = ""
    if not address:
        return (find(db, space, name) or create(db, space, "person", name)) if name else None
    known = find(db, space, address)
    if known:
        renamed = name and db.execute(
            "UPDATE entity SET name = ? WHERE id = ? AND name = ? COLLATE NOCASE",
            (name, known, address),
        ).rowcount
        # Only the first name counts: notification addresses send under many names.
        if renamed:
            add_alias(db, space, name, known)
        return known
    namesake = find(db, space, name) if name else None
    if namesake is None:
        entity_id = create(db, space, "person", name or address)
    elif db.execute(
        "SELECT 1 FROM alias WHERE entity_id = ? AND key LIKE '%@%'", (namesake,)
    ).fetchone():
        entity_id = create(db, space, "person", f"{name} <{address}>")
        ask_same(db, space, namesake, entity_id)
    else:
        entity_id = namesake
    add_alias(db, space, address, entity_id)
    return entity_id


def link(db: sqlite3.Connection, doc_id: int, entity_id: int, by_llm: bool) -> None:
    db.execute("INSERT OR IGNORE INTO doc_entity VALUES (?, ?, ?)", (doc_id, entity_id, by_llm))


def ingest(db: sqlite3.Connection, space: str, doc: Doc) -> int | None:
    """Save a document and link its people. An excluded one is removed if it was stored before."""
    if doc.excluded:
        rows = db.execute("SELECT id FROM document WHERE space = ? AND uri = ?", (space, clean(doc.uri)))
        delete(db, [row["id"] for row in rows.fetchall()])
        return None
    doc_id = save_document(db, space, doc)
    if doc_id is not None:
        db.execute("DELETE FROM doc_entity WHERE doc_id = ?", (doc_id,))
        db.execute("DELETE FROM question WHERE doc_id = ? AND NOT answered", (doc_id,))
        for name, address in doc.people:
            if entity_id := person(db, space, name, address):
                link(db, doc_id, entity_id, by_llm=False)
    if doc.attachments:
        attach(db, space, doc)
    return doc_id


def attach(db: sqlite3.Connection, space: str, doc: Doc) -> None:
    """Save the attachments of a stored message. A file that several messages have is saved once."""
    where = "SELECT id FROM document WHERE space = ? AND uri = ?"
    parent_id = db.execute(where, (space, clean(doc.uri))).fetchone()["id"]
    for each in doc.attachments:
        known = db.execute(where, (space, clean(each.uri))).fetchone()
        shared = known and db.execute(
            "SELECT 1 FROM attachment WHERE doc_id = ? AND parent_id != ?", (known["id"], parent_id)
        ).fetchone()
        # The name of a file can differ from message to message: the first one stays.
        doc_id = (not shared and save_document(db, space, each)) or known["id"]
        db.execute(
            "INSERT OR IGNORE INTO attachment VALUES (?, ?, ?, ?)", (doc_id, parent_id, each.type, each.size)
        )
        if not each.text:  # a picture or an unknown type: nothing to analyse
            db.execute("UPDATE document SET analyzed = 1 WHERE id = ?", (doc_id,))


def attachments(db: sqlite3.Connection, doc_id: int) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT d.*, type, size FROM attachment JOIN document d ON d.id = doc_id WHERE parent_id = ? ORDER BY title",
        (doc_id,),
    ).fetchall()


def attached_to(db: sqlite3.Connection, doc_id: int) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT d.* FROM attachment JOIN document d ON d.id = parent_id WHERE doc_id = ? ORDER BY date DESC",
        (doc_id,),
    ).fetchall()


def writers(db: sqlite3.Connection, doc_ids: list[int]) -> dict[int, str]:
    """Whether I, others or both wrote these messages. Only for those without personal data."""
    rows = db.execute(
        f"""SELECT doc_id, group_concat(name) AS names FROM doc_entity JOIN entity ON id = entity_id
        WHERE doc_id IN ({marks(doc_ids)}) AND kind = 'person' AND name IN (?, ?) GROUP BY doc_id""",
        (*doc_ids, ME, OTHERS),
    )
    return {row["doc_id"]: "both" if "," in row["names"] else row["names"].casefold() for row in rows}


def prune_people(db: sqlite3.Connection) -> None:
    """Forget people that no document has any more."""
    with db:
        db.execute(
            """DELETE FROM entity WHERE kind = 'person' AND id NOT IN (SELECT entity_id FROM doc_entity)
            AND id NOT IN (SELECT entity_id FROM deprecated) AND id NOT IN (SELECT entity_id FROM sensitive)"""
        )


def merge(db: sqlite3.Connection, keep: int, drop: int) -> None:
    if db.execute("SELECT 1 FROM sensitive WHERE entity_id IN (?, ?)", (keep, drop)).fetchone():
        # More documents become sensitive, and any page can have something from them.
        db.execute("UPDATE entity SET page = '' WHERE space = (SELECT space FROM entity WHERE id = ?)", (keep,))
    db.execute("UPDATE alias SET entity_id = ? WHERE entity_id = ?", (keep, drop))
    db.execute(
        "INSERT OR IGNORE INTO doc_entity SELECT doc_id, ?, by_llm FROM doc_entity WHERE entity_id = ?",
        (keep, drop),
    )
    db.execute("UPDATE OR IGNORE sensitive SET entity_id = ? WHERE entity_id = ?", (keep, drop))
    db.execute("UPDATE OR IGNORE deprecated SET entity_id = ? WHERE entity_id = ?", (keep, drop))
    for column, other in (("entity_a", "entity_b"), ("entity_b", "entity_a")):
        db.execute(
            f"UPDATE question SET {column} = ? WHERE {column} = ? AND {other} != ?", (keep, drop, keep)
        )
    db.execute("DELETE FROM entity WHERE id = ?", (drop,))


def aliases(db: sqlite3.Connection, entity_id: int) -> list[sqlite3.Row]:
    return db.execute("SELECT key FROM alias WHERE entity_id = ? ORDER BY key", (entity_id,)).fetchall()


def documents(db: sqlite3.Connection, entity_id: int, limit: int) -> list[sqlite3.Row]:
    return db.execute(
        """SELECT d.*, substr(text, 1, 300) AS chunk FROM document d JOIN doc_entity ON doc_id = d.id
        WHERE entity_id = ? ORDER BY date DESC LIMIT ?""",
        (entity_id, limit),
    ).fetchall()


def related(db: sqlite3.Connection, entity_id: int) -> list[sqlite3.Row]:
    """Entities that share the most documents."""
    return db.execute(
        """SELECT e.*, count(*) AS count FROM doc_entity mine
        JOIN doc_entity other ON other.doc_id = mine.doc_id AND other.entity_id != mine.entity_id
        JOIN entity e ON e.id = other.entity_id
        WHERE mine.entity_id = ? AND e.name NOT IN ('Me', 'Others') GROUP BY e.id ORDER BY count DESC, name LIMIT 30""",
        (entity_id,),
    ).fetchall()


def facts(db: sqlite3.Connection, space: str, text: str) -> list[str]:
    """Earlier answers about subjects that the text mentions."""
    answers = db.execute(
        "SELECT title, text FROM document WHERE space = ? AND kind = 'answer' ORDER BY id DESC", (space,)
    )
    return [
        row["text"]
        for row in answers
        # Matches the start of a word, so that inflected forms are found.
        if re.search(rf"(?<!\w){re.escape(row['title'])}", text, re.IGNORECASE)
    ][:10]


def answer(db: sqlite3.Connection, question: sqlite3.Row, text: str, user: str = "") -> None:
    """Record the answer to an open question, or "yes" / "no" to a same-thing question."""
    with db:
        done = db.execute(
            "UPDATE question SET answered = 1 WHERE id = ? AND answered = 0", (question["id"],)
        ).rowcount
        if not done:
            return
        if question["entity_a"]:
            if text == "yes":
                merge(db, question["entity_a"], question["entity_b"])
            return
        by = f"\nAnswered by: {user}" if user else ""
        ingest(
            db,
            question["space"],
            Doc(
                uri=f"answer:{question['subject']}",
                kind="answer",
                title=question["subject"],
                text=f"Question: {question['text']}\nAnswer: {text}{by}",
            ),
        )
        db.execute(
            "UPDATE document SET analyzed = 0, attempts = 0 WHERE id = ?", (question["doc_id"],)
        )
