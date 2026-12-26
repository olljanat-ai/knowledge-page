import pytest
from fastapi.testclient import TestClient

from knowledge_page import graph, handover, knowledge, store
from knowledge_page.config import Config
from knowledge_page.store import Doc
from knowledge_page.web import create_app

ANN, BOB = ("Ann Lee", "ann@example.com"), ("Bob Ray", "bob@example.com")


class FakeLLM:
    embedding_model = "fake"
    max_distance = 0.7

    def embed(self, texts):
        raise ConnectionError

    def chat(self, system, user):
        self.prompt = user
        return "Written [1]"


@pytest.fixture
def topic(db):
    """Adds documents about a topic, with these people in them."""
    numbers = iter(range(1000))

    def add(name, *documents, space="work", kind="email", year=2020):
        with db:
            for people in documents:
                doc = Doc(f"m{next(numbers)}", kind, "T", f"About {name}", f"{year}-01-01", people=list(people))
                doc_id = knowledge.ingest(db, space, doc)
                entity_id = knowledge.find(db, space, name) or knowledge.create(db, space, "project", name)
                knowledge.link(db, doc_id, entity_id, by_llm=True)
        return entity_id

    return add


@pytest.fixture
def llm():
    return FakeLLM()


@pytest.fixture
def client(db, tmp_path, llm):
    config = Config(data=tmp_path / "data", me=["ann@example.com"], allowed_hosts=["testserver"])
    return TestClient(create_app(config, llm))


def names(db, spaces=("work",)):
    return [each["name"] for each in handover.topics(db, list(spaces), ["ANN@example.com", "Nobody"])]


def test_topics_that_depend_on_me(db, topic):
    topic("Shared", [ANN, BOB], [ANN, BOB])  # Bob knows as much
    topic("Mostly mine", [ANN, BOB], [ANN], [ANN], year=2012)
    topic("Only mine", [ANN], [ANN], [ANN], [ANN])
    topic("Seen once", [ANN])
    topic("Not mine", [BOB], [BOB])
    topic("Elsewhere", [ANN], [ANN], space="private")
    assert names(db) == ["Only mine", "Mostly mine"]
    only, mostly = handover.topics(db, ["work"], ["Ann Lee"])
    assert (only["mine"], only["other"]) == (4, None)
    assert (mostly["mine"], mostly["other"]["name"], mostly["other"]["count"]) == (3, "Bob Ray", 1)
    assert (mostly["first"], mostly["written"]) == ("2012", 0)
    assert handover.topics(db, ["work"], []) == []


def test_reference_covers_a_topic_and_is_found(client, db, topic, llm):
    apollo = topic("Apollo", [ANN], [ANN])
    page = client.get("/handover").text
    assert "Apollo" in page and "nothing is written down" in page
    url = "https://wiki.example.com/apollo"
    page = client.post(f"/entity/{apollo}/reference", data={"location": url, "note": "Runbook", "back": "handover"}).text
    assert names(db) == [] and f'href="{url}"' in page and "1 of 1 topics handled" in page
    assert f'href="{url}"' in client.get(f"/entity/{apollo}").text
    # Search and answers know it, and the LLM does not analyse it.
    [row] = store.search(db, ["work"], "Runbook")
    assert row["analyzed"] == 1 and f'href="{url}"' in client.get(f"/doc/{row['id']}").text
    client.post("/ask", data={"q": "Where is the runbook?"})
    assert url in llm.prompt
    client.post(f"/reference/{row['id']}/remove")
    assert names(db) == ["Apollo"]


def test_only_web_addresses_become_links(client, topic):
    apollo = topic("Apollo", [ANN], [ANN])
    for place in ("javascript:alert(1)", r"\\server\share\Apollo", '"><script>x()</script>'):
        page = client.post(f"/entity/{apollo}/reference", data={"location": place}).text
        assert "Apollo" in page
    assert 'href="javascript' not in page and "<script" not in page and r"\\server\share\Apollo" in page


def test_deprecated_topic(client, db, topic, llm):
    oracle = topic("Oracle", [ANN], [ANN])
    db.execute("UPDATE entity SET page = 'Old page'")
    db.commit()
    page = client.post(f"/entity/{oracle}/deprecate", data={"reason": "Replaced by PostgreSQL", "back": "handover"}).text
    assert names(db) == [] and "Replaced by PostgreSQL" in page
    page = client.get(f"/entity/{oracle}").text
    assert "Deprecated." in page and "Old page" not in page
    client.post("/ask", data={"q": "Oracle"})
    assert "no longer in use: Oracle (Replaced by PostgreSQL)" in llm.prompt
    client.post(f"/entity/{oracle}/page")
    assert "no longer in use: Oracle" in llm.prompt
    nodes = graph.draw(db, graph.top(db, ["work"]))["nodes"]
    assert {node["name"]: node["deprecated"] for node in nodes} == {"Ann Lee": False, "Oracle": True}
    client.post(f"/entity/{oracle}/restore")
    assert names(db) == ["Oracle"]


def test_my_marks_survive_reading_the_mail_again_and_merging(db, topic):
    oracle = topic("Oracle", [ANN])
    wiki = topic("Wiki", [ANN])
    handover.deprecate(db, oracle, "")
    row = db.execute("SELECT * FROM entity WHERE id = ?", (wiki,)).fetchone()
    handover.refer(db, row, "https://wiki.example.com")
    store.forget(db, "m")
    assert [each["name"] for each in handover.deprecated(db, ["work"])] == ["Oracle"]
    assert [each["name"] for each in handover.references(db, ["work"])] == ["Wiki"]
    other = topic("Oracle database", [ANN])
    with db:
        knowledge.merge(db, other, oracle)
    assert [each["name"] for each in handover.deprecated(db, ["work"])] == ["Oracle database"]


def test_other_spaces_are_out_of_reach(db, topic, tmp_path):
    from knowledge_page import users

    secret = topic("Secret", [ANN], [ANN], space="private")
    users.save(db, "bob", "long password", ["work"])
    client = TestClient(create_app(Config(data=tmp_path / "data", me=["Ann Lee"], allowed_hosts=["testserver"]), FakeLLM()))
    client.auth = ("bob", "long password")
    assert "Secret" not in client.get("/handover").text
    for action, form in (("reference", {"location": "x"}), ("deprecate", {}), ("restore", {})):
        assert client.post(f"/entity/{secret}/{action}", data=form).status_code == 404
    mail = db.execute("SELECT id FROM document LIMIT 1").fetchone()["id"]
    assert client.post(f"/reference/{mail}/remove").status_code == 404


def test_only_references_can_be_removed(client, db, topic):
    topic("Apollo", [ANN])
    assert client.post("/reference/1/remove").status_code == 404
    assert db.execute("SELECT count(*) FROM document").fetchone()[0] == 1
