from knowledge_page import config, knowledge, pipeline, store


def test_example_data(db, monkeypatch):
    monkeypatch.setenv("KP_CONFIG", "examples/knowledge.toml")
    counts = [pipeline.ingest_source(db, source) for source in config.load().source]
    assert counts == [6, 4, 2]
    # The private mail and the newsletter are left out.
    everything = store.spaces(db)
    assert store.search(db, everything, "personal private sale") == []
    # Mail and the meeting transcript meet on one person.
    ann = knowledge.find(db, "work", "Ann Lee")
    assert {row["kind"] for row in knowledge.documents(db, ann, 50)} == {"email", "meeting"}
    # Ann writes from two addresses, so there is something to clarify at once.
    [question] = db.execute("SELECT text FROM question").fetchall()
    assert "ann.lee@home.example" in question["text"]
    assert store.search(db, everything, "palomuuri")[0]["title"] == "Palomuurin vaihto Tampereella"
    assert [row["space"] for row in store.search(db, everything, "boiler")] == ["personal"]
