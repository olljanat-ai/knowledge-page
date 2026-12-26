import pytest
from fastapi.testclient import TestClient

from knowledge_page import knowledge
from knowledge_page.config import Config
from knowledge_page.store import Doc
from knowledge_page.web import create_app


class FakeLLM:
    embedding_model = "fake"
    max_distance = 0.7
    reply = "It is billing [1]."

    def embed(self, texts):
        raise ConnectionError("no embedding server")  # search falls back to keywords

    def chat(self, system, user):
        self.prompt = user
        if self.reply is None:
            raise ConnectionError("no chat server")
        return self.reply


@pytest.fixture
def llm():
    return FakeLLM()


@pytest.fixture
def client(db, tmp_path, llm):
    config = Config(data=tmp_path / "data", categories=["Work", "Home"], allowed_hosts=["testserver"])
    return TestClient(create_app(config, llm))


@pytest.fixture
def doc_id(db):
    people = [("Ann Lee", "ann@example.com"), ("Bob Ray", "bob@example.com")]
    with db:
        return knowledge.ingest(db, "work", Doc("m1", "email", "Apollo <b>", "Apollo is billing", people=people))


def test_empty_pages_render(client):
    for path in ("/", "/search", "/search?q=x", "/entities", "/questions"):
        assert client.get(path).status_code == 200
    assert client.get("/doc/1").status_code == 404


def test_search_and_document(client, doc_id):
    assert f"/doc/{doc_id}" in client.get("/search?q=billing").text
    page = client.get(f"/doc/{doc_id}").text
    assert "Apollo &lt;b&gt;" in page and "Ann Lee" in page


def test_ask_cites_sources(client, doc_id, llm):
    page = client.post("/ask", data={"q": "What is Apollo?"}).text
    assert f'<a href="/doc/{doc_id}">[1]</a>' in page
    assert "Apollo is billing" in llm.prompt


def test_ask_reports_llm_failure(client, doc_id, llm):
    llm.reply = None
    reply = client.post("/ask", data={"q": "Apollo"})
    assert reply.status_code == 502 and "did not answer" in reply.text


def test_hostile_llm_output_is_inert(client, doc_id, llm):
    llm.reply = "<script>x()</script> ![a](https://evil.example/?q=secret) [b](javascript:x())"
    page = client.post("/ask", data={"q": "Apollo"})
    assert "<script" not in page.text and "<img" not in page.text and 'href="javascript' not in page.text
    assert "default-src 'none'" in page.headers["content-security-policy"]


def test_category_is_set_and_validated(client, db, doc_id):
    assert client.post(f"/doc/{doc_id}/category", data={"category": "Nope"}).status_code == 422
    client.post(f"/doc/{doc_id}/category", data={"category": "Home"})
    assert tuple(db.execute("SELECT category, category_locked FROM document").fetchone()) == ("Home", 1)
    assert f"/doc/{doc_id}" in client.get("/search?category=Home").text


def test_entity_page_shows_the_map_and_is_written(client, db, doc_id):
    ann = knowledge.find(db, "work", "Ann Lee")
    assert "Bob Ray" in client.get(f"/entity/{ann}").text
    assert "Ann Lee" in client.get("/entities?q=ANN@").text
    assert "It is billing" in client.post(f"/entity/{ann}/page").text


def test_questions_are_answered(client, db, doc_id):
    db.execute("INSERT INTO question (space, subject, text, doc_id) VALUES ('work', 'Apollo', 'What is it?', 1)")
    db.commit()
    assert "What is it?" in client.get("/questions").text
    assert "Nothing to clarify" in client.post("/questions/1", data={"answer": "Billing"}).text
    assert "Answer: Billing" in db.execute("SELECT text FROM document WHERE kind = 'answer'").fetchone()[0]


def test_cross_site_post_and_unknown_host_are_refused(client, doc_id):
    url, data = f"/doc/{doc_id}/category", {"category": "Home"}
    assert client.post(url, data=data, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post(url, data=data, headers={"Origin": "null"}).status_code == 403
    assert client.post(url, data=data, headers={"Origin": "http://testserver"}).status_code == 200
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 400


def test_sources_are_numbered_by_document_and_split_by_use(client, db, llm):
    long = "budget line. " * 300  # several chunks of one document
    with db:
        first = knowledge.ingest(db, "work", Doc("a", "document", "Budget", long))
        knowledge.ingest(db, "work", Doc("b", "document", "Other", "budget too"))
    numbers = {}
    for number in (1, 2):
        llm.reply = f"See [{number}]."
        page = client.post("/ask", data={"q": "budget"}).text
        assert "[3]" not in llm.prompt
        numbers[number] = page.split('class="number"')
        assert page.count('class="number"') == 2 and "not cited (1)" in page
    assert f'/doc/{first}">[' in "".join(numbers[1] + numbers[2])


def test_map_is_drawn_without_inline_styles(client, doc_id):
    for path in ("/", "/entities", "/entity/1"):
        page = client.get(path).text
        assert "<circle" in page and "<line" in page and "Ann Lee" in page
        assert "style=" not in page  # the content security policy would drop it
    for font in ("latin", "latin-ext"):
        assert client.get(f"/static/schibsted-grotesk-{font}-wght-normal.woff2").status_code == 200


def test_entity_page_uses_the_text_not_the_summary(client, db, doc_id, llm):
    with db:
        db.execute("UPDATE document SET summary = 'Wrong summary'")
    client.post("/entity/1/page")
    assert "Apollo is billing" in llm.prompt and "Wrong summary" not in llm.prompt


def test_entity_page_covers_all_the_years(client, db, llm):
    with db:
        for number in range(200):  # 2011 to 2025, most of them recent
            year = 2025 if number >= 60 else 2011 + number // 5
            people = [("Ann Lee", "ann@example.com")]
            knowledge.ingest(db, "work", Doc(f"m{number}", "email", f"T{number}", "x", f"{year}-01-01", people=people))
    client.post("/entity/1/page")
    dates = [line.split("(")[1][:4] for line in llm.prompt.splitlines() if line.startswith("[")]
    assert len(dates) == 40 and dates == sorted(dates, reverse=True)
    assert "2011" in dates and len(set(dates)) >= 5
