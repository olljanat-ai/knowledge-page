"""SQLite storage: documents, search index and spaces."""

import hashlib
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import sqlite_vec
from semantic_text_splitter import TextSplitter

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS unit (key TEXT PRIMARY KEY, stamp TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS document (
    id INTEGER PRIMARY KEY,
    space TEXT NOT NULL,
    uri TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    date TEXT,
    text TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    category_locked INTEGER NOT NULL DEFAULT 0,
    analyzed INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    UNIQUE (space, uri)
);
CREATE INDEX IF NOT EXISTS document_pending ON document (analyzed, attempts);
CREATE TABLE IF NOT EXISTS chunk (
    id INTEGER PRIMARY KEY,
    doc_id INTEGER NOT NULL REFERENCES document ON DELETE CASCADE,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chunk_doc ON chunk (doc_id);
CREATE TABLE IF NOT EXISTS chunk_vec (
    chunk_id INTEGER PRIMARY KEY REFERENCES chunk ON DELETE CASCADE,
    embedding BLOB NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(
    text, content='chunk', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS chunk_ai AFTER INSERT ON chunk BEGIN
    INSERT INTO chunk_fts (rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS chunk_ad AFTER DELETE ON chunk BEGIN
    INSERT INTO chunk_fts (chunk_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TABLE IF NOT EXISTS entity (
    id INTEGER PRIMARY KEY,
    space TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    page TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS entity_space ON entity (space, kind);
CREATE TABLE IF NOT EXISTS alias (
    space TEXT NOT NULL,
    key TEXT NOT NULL,
    entity_id INTEGER NOT NULL REFERENCES entity ON DELETE CASCADE,
    PRIMARY KEY (space, key)
);
CREATE INDEX IF NOT EXISTS alias_entity ON alias (entity_id);
CREATE TABLE IF NOT EXISTS doc_entity (
    doc_id INTEGER NOT NULL REFERENCES document ON DELETE CASCADE,
    entity_id INTEGER NOT NULL REFERENCES entity ON DELETE CASCADE,
    by_llm INTEGER NOT NULL,
    PRIMARY KEY (doc_id, entity_id)
);
CREATE INDEX IF NOT EXISTS doc_entity_entity ON doc_entity (entity_id);
CREATE TABLE IF NOT EXISTS deprecated (
    entity_id INTEGER PRIMARY KEY REFERENCES entity ON DELETE CASCADE,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sensitive (entity_id INTEGER PRIMARY KEY REFERENCES entity ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS attachment (
    doc_id INTEGER NOT NULL REFERENCES document ON DELETE CASCADE,
    parent_id INTEGER NOT NULL REFERENCES document ON DELETE CASCADE,
    type TEXT NOT NULL,
    size INTEGER NOT NULL,
    PRIMARY KEY (doc_id, parent_id)
);
CREATE INDEX IF NOT EXISTS attachment_parent ON attachment (parent_id);
CREATE TABLE IF NOT EXISTS redacted (
    doc_id INTEGER PRIMARY KEY REFERENCES document ON DELETE CASCADE,
    digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS removed (
    id INTEGER PRIMARY KEY, space TEXT NOT NULL, name TEXT NOT NULL, UNIQUE (space, name)
);
CREATE TABLE IF NOT EXISTS removed_word (
    removed_id INTEGER NOT NULL REFERENCES removed ON DELETE CASCADE, word TEXT NOT NULL,
    PRIMARY KEY (removed_id, word)
);
CREATE TABLE IF NOT EXISTS removed_document (
    removed_id INTEGER NOT NULL REFERENCES removed ON DELETE CASCADE, uri TEXT NOT NULL,
    PRIMARY KEY (removed_id, uri)
);
CREATE TABLE IF NOT EXISTS question (
    id INTEGER PRIMARY KEY,
    space TEXT NOT NULL,
    subject TEXT NOT NULL COLLATE NOCASE,
    text TEXT NOT NULL,
    doc_id INTEGER REFERENCES document ON DELETE CASCADE,
    entity_a INTEGER REFERENCES entity ON DELETE CASCADE,
    entity_b INTEGER REFERENCES entity ON DELETE CASCADE,
    answered INTEGER NOT NULL DEFAULT 0,
    UNIQUE (space, subject)
);
CREATE TABLE IF NOT EXISTS user (name TEXT PRIMARY KEY, salt BLOB NOT NULL, password BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS api_key (
    name TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE, spaces TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS member (
    user TEXT NOT NULL REFERENCES user ON DELETE CASCADE,
    space TEXT NOT NULL,
    PRIMARY KEY (user, space)
);
"""

splitter = TextSplitter(1500, overlap=150)

# Weak matches are left out, measured with embeddinggemma and nomic-embed-text: relevant text
# was within this cosine distance of the best match, and unrelated text was further away.
NEAR_BEST = 0.15
# A keyword match must have this share of the best score. Words like "the" and "is" have less.
KEYWORD_SHARE = 0.1


@dataclass
class Doc:
    uri: str
    kind: str
    title: str
    text: str
    date: str | None = None
    people: list[tuple[str, str]] = field(default_factory=list)  # (name, address)
    authors: list[tuple[str, str]] = field(default_factory=list)  # messages only: who wrote or spoke
    attachments: list["Doc"] = field(default_factory=list)
    type: str = ""  # attachments only: the file type
    size: int = 0  # attachments only: bytes
    sender: str = ""  # email only: the name and address, for the filters
    excluded: bool = False  # by its private mark or a filter: never stored


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    # The web server may open and use a connection on different worker threads.
    db = sqlite3.connect(path, timeout=30, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.enable_load_extension(True)
    sqlite_vec.load(db)
    db.enable_load_extension(False)
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA)
    return db


def spaces(db: sqlite3.Connection) -> list[str]:
    return [row["space"] for row in db.execute("SELECT DISTINCT space FROM document ORDER BY space")]


def marks(values: list) -> str:
    return ",".join("?" * len(values))


def clean(text: str) -> str:
    """Drop what SQLite cannot store: NULs and lone surrogates from broken mail."""
    return text.replace("\x00", "").encode("utf-8", "replace").decode()


def digest(title: str, text: str) -> str:
    return hashlib.sha256(f"{title}\n{text}".encode()).hexdigest()


def save_document(db: sqlite3.Connection, space: str, doc: Doc) -> int | None:
    """Insert or update a document. Returns its id, or None if it is unchanged."""
    title, text = clean(doc.title).strip() or "(untitled)", clean(doc.text)
    old = db.execute(
        "SELECT id, title, text, date FROM document WHERE space = ? AND uri = ?", (space, doc.uri)
    ).fetchone()
    # What was read, when names were taken out of it after that.
    seen = old and db.execute("SELECT digest FROM redacted WHERE doc_id = ?", (old["id"],)).fetchone()
    if old and (seen["digest"] == digest(title, text) if seen else (old["title"], old["text"]) == (title, text)):
        if old["date"] != doc.date:
            db.execute("UPDATE document SET date = ? WHERE id = ?", (doc.date, old["id"]))
        return None
    doc_id = db.execute(
        """INSERT INTO document (space, uri, kind, title, date, text) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (space, uri) DO UPDATE SET title = excluded.title, date = excluded.date,
            text = excluded.text, kind = excluded.kind, summary = '', analyzed = 0, attempts = 0
        RETURNING id""",
        (space, clean(doc.uri), doc.kind, title, doc.date, text),
    ).fetchone()[0]
    db.execute("DELETE FROM redacted WHERE doc_id = ?", (doc_id,))
    save_chunks(db, doc_id, title, text)
    return doc_id


def save_chunks(db: sqlite3.Connection, doc_id: int, title: str, text: str) -> None:
    db.execute("DELETE FROM chunk WHERE doc_id = ?", (doc_id,))
    db.executemany(
        "INSERT INTO chunk (doc_id, text) VALUES (?, ?)",
        [(doc_id, f"{title}\n{part}") for part in splitter.chunks(text) or [""]],
    )


def delete(db: sqlite3.Connection, doc_ids: list[int]) -> None:
    """Delete documents, what was written or learned from them, and attachments that no other message has."""
    doc_ids = list(doc_ids)
    for doc_id in doc_ids:
        doc_ids += [
            row["doc_id"]
            for row in db.execute(
                """SELECT doc_id FROM attachment a WHERE parent_id = ? AND NOT EXISTS (
                    SELECT 1 FROM attachment o WHERE o.doc_id = a.doc_id AND o.parent_id != a.parent_id)""",
                (doc_id,),
            )
            if row["doc_id"] not in doc_ids
        ]
        entity_ids = [
            row["entity_id"]
            for row in db.execute("SELECT entity_id FROM doc_entity WHERE doc_id = ?", (doc_id,))
        ]
        db.execute("DELETE FROM document WHERE id = ?", (doc_id,))
        for entity_id in entity_ids:
            db.execute("UPDATE entity SET page = '' WHERE id = ?", (entity_id,))
            db.execute(
                """DELETE FROM entity WHERE id = ? AND id NOT IN (SELECT entity_id FROM doc_entity)
                    AND id NOT IN (SELECT entity_id FROM deprecated)
                    AND id NOT IN (SELECT entity_id FROM sensitive)""",
                (entity_id,),
            )


def forget(db: sqlite3.Connection, prefix: str, space: str | None = None) -> int:
    """Delete documents by URI prefix, and let their sources be read again."""
    with db:
        db.execute("DELETE FROM unit")
        rows = db.execute(
            "SELECT id FROM document WHERE substr(uri, 1, ?) = ? AND space = coalesce(?, space)",
            (len(prefix), prefix, space),
        ).fetchall()
        delete(db, [row["id"] for row in rows])
    return len(rows)


def pending_chunks(db: sqlite3.Connection, model: str, limit: int) -> list[sqlite3.Row]:
    """Chunks to embed. A new embedding model invalidates every stored vector."""
    row = db.execute("SELECT value FROM meta WHERE key = 'embedding_model'").fetchone()
    if row is None or row["value"] != model:
        with db:
            db.execute("DELETE FROM chunk_vec")
            db.execute("INSERT OR REPLACE INTO meta VALUES ('embedding_model', ?)", (model,))
    return db.execute(
        """SELECT id, text FROM chunk
        WHERE id NOT IN (SELECT chunk_id FROM chunk_vec) ORDER BY id LIMIT ?""",
        (limit,),
    ).fetchall()


def save_vectors(db: sqlite3.Connection, vectors: Iterable[tuple[int, list[float]]]) -> None:
    with db:
        # OR IGNORE + SELECT: the chunk may have been replaced while it was being embedded.
        db.executemany(
            "INSERT OR IGNORE INTO chunk_vec SELECT id, ? FROM chunk WHERE id = ?",
            [(sqlite_vec.serialize_float32(vector), chunk_id) for chunk_id, vector in vectors],
        )


def search(
    db: sqlite3.Connection,
    spaces: list[str],
    query: str,
    vector: list[float] | None = None,
    model: str = "",
    category: str = "",
    limit: int = 20,
    max_distance: float = 0.7,
) -> list[sqlite3.Row]:
    """Best chunks by reciprocal rank fusion of keyword and vector search."""
    where = f"d.space IN ({marks(spaces)}) AND (? = '' OR d.category = ?)"
    scope = [*spaces, category, category]
    rankings = []
    # Prefix match, so that inflected words are found too.
    if words := re.findall(r"\w+", query):
        rows = db.execute(
            f"""SELECT c.id, bm25(chunk_fts) AS score
            FROM chunk_fts f JOIN chunk c ON c.id = f.rowid JOIN document d ON d.id = c.doc_id
            WHERE chunk_fts MATCH ? AND {where} ORDER BY score LIMIT 50""",
            (" OR ".join(f'"{word}"*' for word in words), *scope),
        ).fetchall()
        # Scores are negative, and the lowest is the best.
        rankings.append([row for row in rows if row["score"] <= rows[0]["score"] * KEYWORD_SHARE])
    # shortcut: scans every vector in scope, use a vector index past ~500k chunks
    stored = db.execute("SELECT value FROM meta WHERE key = 'embedding_model'").fetchone()
    if vector and stored and stored["value"] == model:
        rows = db.execute(
            f"""SELECT c.id, vec_distance_cosine(v.embedding, ?) AS distance
            FROM chunk_vec v JOIN chunk c ON c.id = v.chunk_id JOIN document d ON d.id = c.doc_id
            WHERE {where} ORDER BY distance LIMIT 50""",
            (sqlite_vec.serialize_float32(vector), *scope),
        ).fetchall()
        if rows:
            furthest = min(max_distance, rows[0]["distance"] + NEAR_BEST)
            rankings.append([row for row in rows if row["distance"] <= furthest])
    scores: dict[int, float] = defaultdict(float)
    for ranking in rankings:
        for rank, row in enumerate(ranking):
            scores[row["id"]] += 1 / (60 + rank)
    best = sorted(scores, key=scores.__getitem__, reverse=True)[:limit]
    rows = db.execute(
        f"""SELECT c.id AS chunk_id, c.text AS chunk, d.* FROM chunk c
        JOIN document d ON d.id = c.doc_id WHERE c.id IN ({marks(best)})""",
        best,
    ).fetchall()
    return sorted(rows, key=lambda row: best.index(row["chunk_id"]))
