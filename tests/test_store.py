from knowledge_page import store
from knowledge_page.store import Doc


def add(db, uri, text, space="work", title="Title"):
    with db:
        return store.save_document(db, space, Doc(uri, "file", title, text))


def titles(rows):
    return [row["uri"] for row in rows]


def test_save_is_idempotent_and_update_reindexes(db):
    doc_id = add(db, "a", "old firewall text")
    assert add(db, "a", "old firewall text") is None
    db.execute("UPDATE document SET analyzed = 1")
    assert add(db, "a", "new router text") == doc_id
    assert store.search(db, ["work"], "firewall") == []
    assert titles(store.search(db, ["work"], "router")) == ["a"]
    assert db.execute("SELECT analyzed FROM document").fetchone()[0] == 0


def test_search_respects_space_and_category(db):
    add(db, "a", "budget", space="work")
    add(db, "b", "budget", space="private")
    assert titles(store.search(db, ["work"], "budget")) == ["a"]
    assert store.search(db, [], "budget") == []
    assert store.search(db, ["work"], "budget", category="Finance") == []


def test_search_handles_inflection_and_fts_syntax(db):
    add(db, "a", "Palomuurin asennus")
    assert titles(store.search(db, ["work"], "palomuuri")) == ["a"]
    assert store.search(db, ["work"], '"NEAR( *:^') == []


def test_vector_search_and_model_change(db):
    add(db, "cat", "feline")
    add(db, "car", "vehicle")
    pending = store.pending_chunks(db, "m1", 10)
    store.save_vectors(db, zip([row["id"] for row in pending], [[1.0, 0.0], [0.0, 1.0]]))
    assert store.pending_chunks(db, "m1", 10) == []
    assert titles(store.search(db, ["work"], "kitten", [0.9, 0.1], "m1"))[0] == "cat"
    # Vectors of another model are not comparable, so they are ignored and rebuilt.
    assert store.search(db, ["work"], "kitten", [0.9, 0.1, 0.0], "m2") == []
    assert len(store.pending_chunks(db, "m2", 10)) == 2


def test_forget_removes_index_and_only_that_space(db):
    add(db, "/x_y/a", "secret", space="team")
    add(db, "/x_y/a", "secret", space="private")
    assert store.forget(db, "/x_y/", "team") == 1
    assert store.search(db, ["team"], "secret") == []
    assert len(store.search(db, ["private"], "secret")) == 1


def test_broken_unicode_is_stored(db):
    add(db, "a", "bad \udcff and \x00 nul")
    assert len(store.search(db, ["work"], "nul")) == 1


def test_weak_matches_are_left_out(db):
    for uri in ("best", "near", "far"):
        add(db, uri, f"text {uri}")
    pending = store.pending_chunks(db, "m", 10)
    # Cosine distances from the query: 0, 0.1 and 0.4.
    vectors = [[1.0, 0.0], [0.9, 0.436], [0.6, 0.8]]
    store.save_vectors(db, zip([row["id"] for row in pending], vectors))
    assert titles(store.search(db, ["work"], "zebra", [1.0, 0.0], "m")) == ["best", "near"]
    # Nothing is close: no result is better than a wrong one.
    assert store.search(db, ["work"], "zebra", [-1.0, 0.1], "m") == []


def test_common_words_alone_do_not_match(db):
    add(db, "a", "when is the boiler serviced")
    for i in range(8):
        add(db, f"other {i}", f"this is the note number {i} and it is about the garden")
    assert titles(store.search(db, ["work"], "when is the boiler serviced")) == ["a"]


def test_changed_date_reaches_an_unchanged_document(db):
    assert store.save_document(db, "work", Doc("a", "document", "a", "x", "2026-01-01")) is not None
    assert store.save_document(db, "work", Doc("a", "document", "a", "x", "2025-05-14")) is None
    assert db.execute("SELECT date FROM document").fetchone()["date"] == "2025-05-14"
