"""The handover: topics that depend on one person, where they are documented, and which are deprecated."""

import sqlite3
from datetime import UTC, datetime

from . import knowledge
from .store import Doc, marks

SHOWN = 50


def topics(db: sqlite3.Connection, spaces: list[str], me: list[str]) -> list[dict]:
    """Open topics where I am in more documents than anybody else, the most one-sided first."""
    mine = [found for space in spaces for name in me if (found := knowledge.find(db, space, name))]
    mine += [found for space in spaces if (found := knowledge.find(db, space, knowledge.ME))]
    # shortcut: compares only the 300 topics that I am in most, raise it if good ones are missing
    rows = db.execute(
        f"""SELECT e.*, mine FROM entity e JOIN (
            SELECT entity_id, count(*) AS mine FROM doc_entity
            WHERE doc_id IN (SELECT doc_id FROM doc_entity WHERE entity_id IN ({marks(mine)}))
            GROUP BY entity_id HAVING mine > 1
        ) ON entity_id = e.id
        WHERE e.space IN ({marks(spaces)}) AND e.kind != 'person'
            AND e.id NOT IN (SELECT entity_id FROM deprecated)
            AND e.id NOT IN (SELECT entity_id FROM doc_entity JOIN document d ON d.id = doc_id WHERE d.kind = 'link')
        ORDER BY mine DESC, name LIMIT 300""",
        (*mine, *spaces),
    ).fetchall()
    ids = [row["id"] for row in rows]
    others: dict[int, sqlite3.Row] = {}
    # CROSS JOIN and + keep SQLite from starting with the people, which takes minutes in a large archive.
    for row in db.execute(
        f"""SELECT topic, p.id, p.name, count FROM (
            SELECT t.entity_id AS topic, o.entity_id AS person, count(*) AS count
            FROM doc_entity t CROSS JOIN doc_entity o ON o.doc_id = t.doc_id
            WHERE t.entity_id IN ({marks(ids)})
                AND +o.entity_id IN (SELECT id FROM entity WHERE kind = 'person' AND id NOT IN ({marks(mine)}))
            GROUP BY 1, 2
        ) JOIN entity p ON p.id = person ORDER BY count, p.name DESC""",
        (*ids, *mine),
    ):
        others[row["topic"]] = row  # the last one has the most
    facts = {
        row["entity_id"]: row
        for row in db.execute(
            f"""SELECT entity_id, sum(kind = 'document') AS written,
                substr(min(date), 1, 4) AS first, substr(max(date), 1, 4) AS last
            FROM doc_entity JOIN document d ON d.id = doc_id
            WHERE entity_id IN ({marks(ids)}) GROUP BY entity_id""",
            ids,
        )
    }
    result = [
        {**dict(row), **dict(facts[row["id"]]), "other": others.get(row["id"])}
        for row in rows
        if row["id"] not in others or is_mine(row["mine"], others[row["id"]])
    ]
    result.sort(key=lambda topic: (topic["other"]["count"] if topic["other"] else 0) - topic["mine"])
    return result[:SHOWN]


def is_mine(mine: int, other: sqlite3.Row) -> bool:
    if other["name"] == knowledge.OTHERS:
        # Everybody else together, since messages have no names: a third of them is a lot.
        return mine * 2 >= other["count"]
    return mine > other["count"]


def refer(db: sqlite3.Connection, entity: sqlite3.Row, location: str, note: str = "") -> None:
    """Point to documentation in another system. It is indexed, so that search and answers find it."""
    doc = Doc(
        uri=f"link:{entity['id']}:{location}",
        kind="link",
        title=f"{entity['name']}: {note or 'documentation'}",
        text=f"Documentation of {entity['name']} is in another system: {location}\n{note}".strip(),
        date=datetime.now(UTC).isoformat(),
    )
    with db:
        doc_id = knowledge.ingest(db, entity["space"], doc)
        if doc_id is not None:
            knowledge.link(db, doc_id, entity["id"], by_llm=False)
            # The LLM has nothing to add to it.
            db.execute("UPDATE document SET analyzed = 1, summary = ? WHERE id = ?", (note, doc_id))


def location(uri: str) -> str:
    """Where a reference points to."""
    return uri.split(":", 2)[2]


def references(db: sqlite3.Connection, spaces: list[str], entity_id: int | None = None) -> list[dict]:
    rows = db.execute(
        f"""SELECT e.id AS entity_id, e.name, e.kind, d.id, d.uri, d.summary AS note
        FROM document d JOIN doc_entity ON doc_id = d.id JOIN entity e ON e.id = entity_id
        WHERE d.kind = 'link' AND e.space IN ({marks(spaces)}) AND e.id = coalesce(?, e.id)
            AND NOT by_llm ORDER BY e.name, d.id""",
        (*spaces, entity_id),
    )
    return [{**dict(row), "location": location(row["uri"])} for row in rows]


def deprecate(db: sqlite3.Connection, entity_id: int, reason: str) -> None:
    with db:
        db.execute("INSERT OR REPLACE INTO deprecated VALUES (?, ?)", (entity_id, reason))
        db.execute("UPDATE entity SET page = '' WHERE id = ?", (entity_id,))  # it was written as if in use


def restore(db: sqlite3.Connection, entity_id: int) -> None:
    with db:
        db.execute("DELETE FROM deprecated WHERE entity_id = ?", (entity_id,))
        db.execute("UPDATE entity SET page = '' WHERE id = ?", (entity_id,))


def deprecated(db: sqlite3.Connection, spaces: list[str]) -> list[sqlite3.Row]:
    return db.execute(
        f"""SELECT e.*, reason FROM deprecated JOIN entity e ON e.id = entity_id
        WHERE space IN ({marks(spaces)}) ORDER BY name""",
        spaces,
    ).fetchall()


def deprecated_in(db: sqlite3.Connection, doc_ids: list[int]) -> str:
    """The deprecated topics of these documents, in words for the LLM."""
    rows = db.execute(
        f"""SELECT DISTINCT name, reason FROM deprecated JOIN entity e ON e.id = deprecated.entity_id
        JOIN doc_entity l ON l.entity_id = e.id WHERE doc_id IN ({marks(doc_ids)}) ORDER BY name""",
        doc_ids,
    ).fetchall()
    names = "; ".join(f"{row['name']} ({row['reason']})" if row["reason"] else row["name"] for row in rows)
    return f"\n\nDeprecated, no longer in use: {names}" if names else ""
