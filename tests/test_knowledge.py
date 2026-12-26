from knowledge_page import knowledge
from knowledge_page.store import Doc


def add(db, uri, *people, space="work", text="text"):
    with db:
        return knowledge.ingest(db, space, Doc(uri, "email", uri, text, people=list(people)))


def names(db, doc_id):
    rows = db.execute(
        "SELECT name FROM entity JOIN doc_entity ON entity_id = entity.id WHERE doc_id = ? ORDER BY name",
        (doc_id,),
    )
    return [row["name"] for row in rows]


def questions(db):
    return db.execute("SELECT * FROM question WHERE NOT answered ORDER BY id").fetchall()


def test_mail_and_commit_meet_on_the_address(db):
    mail = add(db, "mail", ("", "Ann@Example.com"))
    commit = add(db, "commit", ("Ann Lee", "ann@example.com"))
    assert names(db, mail) == names(db, commit) == ["Ann Lee"]


def test_spaces_do_not_share_entities(db):
    add(db, "a", ("Ann Lee", "ann@example.com"), space="work")
    add(db, "a", ("Ann Lee", "ann@example.com"), space="private")
    assert db.execute("SELECT count(*) FROM entity").fetchone()[0] == 2


def test_notification_address_does_not_collect_names(db):
    add(db, "a", ("Ann Lee", "noreply@example.com"))
    add(db, "b", ("Bob Ray", "noreply@example.com"))
    assert knowledge.find(db, "work", "Bob Ray") is None


def test_same_name_with_two_addresses_asks_and_yes_merges(db):
    first = add(db, "a", ("Ann Lee", "ann@work.com"))
    second = add(db, "b", ("Ann Lee", "ann@home.com"))
    [question] = questions(db)
    assert names(db, second) == ["Ann Lee <ann@home.com>"]
    knowledge.answer(db, question, "yes")
    assert names(db, first) == names(db, second) == ["Ann Lee"]
    assert knowledge.find(db, "work", "ann@home.com") == knowledge.find(db, "work", "ann@work.com")
    assert questions(db) == []


def test_no_keeps_both_and_is_not_asked_again(db):
    add(db, "a", ("Jon Smith", "jon@a.com"))
    second = add(db, "b", ("John Smith", "john@b.com"))
    [question] = questions(db)
    knowledge.answer(db, question, "no")
    add(db, "c", ("John Smith", "john@b.com"))
    assert names(db, second) == ["John Smith"]
    assert questions(db) == []


def test_merge_keeps_questions_about_the_merged_entity(db):
    for uri, address in (("a", "x@a.com"), ("b", "x@b.com"), ("c", "x@c.com")):
        add(db, uri, ("Ann Lee", address))
    first, second = questions(db)
    knowledge.answer(db, first, "yes")
    knowledge.answer(db, second, "yes")
    assert db.execute("SELECT count(*) FROM entity").fetchone()[0] == 1


def test_numbered_names_are_not_lookalikes(db):
    with db:
        knowledge.create(db, "work", "topic", "Invoice 1001")
        knowledge.create(db, "work", "topic", "Invoice 1002")
    assert questions(db) == []


def test_answer_becomes_a_fact_and_reopens_the_document(db):
    doc_id = add(db, "a", text="Apollon julkaisu")
    db.execute("UPDATE document SET analyzed = 1")
    db.execute(
        "INSERT INTO question (space, subject, text, doc_id) VALUES ('work', 'Apollo', 'What is it?', ?)",
        (doc_id,),
    )
    knowledge.answer(db, questions(db)[0], "The billing system", "olli")
    [fact] = knowledge.facts(db, "work", "APOLLON julkaisu")
    assert "The billing system" in fact and "olli" in fact
    assert knowledge.facts(db, "private", "Apollo") == []
    assert db.execute("SELECT analyzed FROM document WHERE id = ?", (doc_id,)).fetchone()[0] == 0
