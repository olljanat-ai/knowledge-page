import pytest

from knowledge_page import handover, knowledge, pipeline, privacy
from knowledge_page.config import Config, Source
from knowledge_page.pipeline import Analysis
from knowledge_page.store import Doc
from knowledge_page.web import turns

ME = ["Ann Lee", "ann@x.com"]


def mail(text, sender=("Bob Ray", "bob@y.com"), to=(("Ann Lee", "ann@x.com"),), title="Hello"):
    header = f"From: {sender[0]} <{sender[1]}>\nTo: {', '.join(f'{n} <{a}>' for n, a in to)}\nDate: Mon, 2 Jun 2025"
    return Doc("m", "email", title, f"{header}\n\n{text}", people=[sender, *to], authors=[sender])


def test_mail_shows_only_whether_it_is_from_me_or_others():
    doc = privacy.strip(mail("Hi Ann,\n\nApollo is late.\n\nBob Ray\n+358 40 123 4567\nbob@y.com", title="For Ann"), ME)
    assert doc.text == "From: others\nDate: Mon, 2 Jun 2025\n\nHi [me],\n\nApollo is late.\n\n[other]\n[phone]\n[email]"
    assert (doc.title, doc.people, doc.authors, doc.sender) == ("For [me]", [("Others", "")], [], "")
    assert privacy.strip(mail("Hi", sender=("Lee, Ann", "ANN@x.com")), ME).people == [("Me", "")]


@pytest.mark.parametrize(
    "quoted, left",
    [
        ("On 1 Jun 2025 at 9.00 Cid Doe <cid@z.com> wrote:\n> Cid here", "Earlier, from others:\n> [other] here"),
        ("Ann Lee <ann@x.com> kirjoitti:\n> Moi", "Earlier, from me:\n> Moi"),
        ("From: Doe, Cid <cid@z.com>\nSent: Monday\nTo: Ann Lee; Eve Fox\nSubject: X\n\nEve, ok", "From: others\nSent: Monday\nSubject: X\n\n[other], ok"),
        ("**From:** Ann Lee\n**To:** Cid Doe\n\nThanks Cid", "From: me\n\nThanks [other]"),
        ("Lähettäjä: Liisa Aho\nLähetetty: 1.6.2025\nVastaanottaja: Ann Lee\n\nLiisalle", "From: others\nLähetetty: 1.6.2025\n\n[other]"),
    ],
)  # fmt: skip
def test_people_in_quoted_mail(quoted, left):
    assert privacy.strip(mail(quoted), ME).text.partition("Jun 2025\n\n")[2] == left


@pytest.mark.parametrize(
    "text",
    ["To: do before Monday", "Budget 2025-06-02 is 120 000 EUR", "Order 4500012345 on 02.06.2025", "Version 10.0.20348",
     "The bobbin and the ray tracer", "https://example.com/a/0401234567"],
)  # fmt: skip
def test_ordinary_text_stays(text):
    assert privacy.strip(mail(text), ME).text.endswith(f"\n\n{text}")


def test_companies_stay_but_people_behind_shared_addresses_do_not():
    text = privacy.strip(mail("Invoice", sender=("Fabrikam Hosting", "billing@fabrikam.example")), ME).text
    assert text.startswith("From: others (Fabrikam Hosting)\n") and "@" not in text
    assert "Cid" not in privacy.strip(mail("Cid Doe commented", sender=("Cid Doe", "notifications@github.com")), ME).text


def test_chat_and_meeting():
    people = [("Ann Lee", "ann@x.com"), ("Bob Ray", "")]
    text = "08:00 Ann Lee: Bob, when?\n09:00 Bob Ray: June\nor July"
    doc = privacy.strip(Doc("c", "chat", "Teams: Ann Lee, Bob Ray 2025-05-06", text, people=people, authors=people), ME)
    assert doc.title == "Teams: private chat 2025-05-06"
    assert doc.text == "08:00 me: [other], when?\n09:00 others: June\nor July"
    assert doc.people == [("Me", ""), ("Others", "")]
    assert turns({"kind": "chat", "text": doc.text}) == [
        {"time": "08:00", "who": "me", "text": "[other], when?"},
        {"time": "09:00", "who": "others", "text": "June\nor July"},
    ]
    assert turns({"kind": "chat", "text": text}) == []


def test_documents_and_commits_keep_their_people():
    doc = Doc("d", "document", "Plan", "Owner: Bob Ray <bob@y.com>")
    assert privacy.strip(doc, ME).text == "Owner: Bob Ray <bob@y.com>"


def test_a_changed_setting_reaches_stored_mail(db, tmp_path):
    (tmp_path / "a.eml").write_text("From: Bob Ray <bob@y.com>\nTo: Ann Lee <ann@x.com>\nSubject: Hi\n\nBob on Apollo")
    source = Source(type="email", path=tmp_path)

    def sync(me):
        changed = privacy.setting_changed(db, me is not None, me or [])
        pipeline.ingest_source(db, source, strip_for=me)
        knowledge.prune_people(db)
        return changed

    assert not sync(None)
    with db:
        db.execute("UPDATE document SET summary = 'Bob Ray says', analyzed = 1")
    assert privacy.left_behind(db) == 1
    assert sync(ME) and not sync(ME)
    [row] = db.execute("SELECT * FROM document").fetchall()
    assert "Bob" not in row["text"] + row["summary"] and row["analyzed"] == 0
    assert [row["name"] for row in db.execute("SELECT name FROM entity")] == ["Others"]
    assert db.execute("SELECT count(*) FROM chunk_fts WHERE chunk_fts MATCH 'bob'").fetchone()[0] == 0
    assert privacy.left_behind(db) == 0


def test_the_llm_does_not_bring_people_back(db):
    with db:
        knowledge.ingest(db, "s", privacy.strip(mail("Apollo"), ME))
    [doc] = db.execute("SELECT * FROM document").fetchall()
    found = [{"name": n, "kind": k} for n, k in (("Cid Doe", "person"), ("[other]", "topic"), ("plan.docx", "topic"), ("Apollo", "project"))]
    pipeline.save_analysis(db, doc, Analysis(summary="x", entities=found), Config().categories, people=False)
    assert {row["name"] for row in db.execute("SELECT name FROM entity")} == {"Others", "Apollo"}


def test_people_that_the_llm_finds_in_the_text_are_taken_out_for_good(db):
    text = "Carla Diaz handles KRT. Ask Carla. Fabrikam Hosting pays."
    with db:
        knowledge.create(db, "s", "organization", "Fabrikam Hosting")
        knowledge.ingest(db, "s", privacy.strip(mail(text, title="Carla Diaz"), ME))
    found = [{"name": n, "kind": "person"} for n in ("Carla Diaz", "Fabrikam Hosting", "KRT")]

    def analyse():
        [doc] = db.execute("SELECT * FROM document").fetchall()
        pipeline.save_analysis(db, doc, Analysis(summary="Carla Diaz knows", entities=found), [], people=False)
        return db.execute("SELECT * FROM document").fetchone()

    for _ in range(2):  # again, as after an answered question
        row = analyse()
        assert row["text"].endswith("[other] handles KRT. Ask [other]. Fabrikam Hosting pays.")
        assert (row["title"], row["summary"]) == ("[other]", "[other] knows")
        assert db.execute("SELECT count(*) FROM chunk_fts WHERE chunk_fts MATCH 'carla'").fetchone()[0] == 0
        # Reading the same mail again is not a change.
        with db:
            assert knowledge.ingest(db, "s", privacy.strip(mail(text, title="Carla Diaz"), ME)) is None
    with db:
        assert knowledge.ingest(db, "s", privacy.strip(mail(text + " More", title="Carla Diaz"), ME))


def test_handover_works_without_names(db):
    with db:
        for i, (who, topic) in enumerate([("Me", "Apollo")] * 2 + [("Others", "Apollo")] * 3 + [("Me", "Zeus")] * 2 + [("Others", "Zeus")] * 5):
            doc_id = knowledge.ingest(db, "s", Doc(str(i), "email", "t", str(i), people=[(who, "")]))
            entity_id = knowledge.find(db, "s", topic) or knowledge.create(db, "s", "project", topic)
            knowledge.link(db, doc_id, entity_id, by_llm=True)
    assert [topic["name"] for topic in handover.topics(db, ["s"], ME)] == ["Apollo"]
