import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from knowledge_page import config, pipeline
from knowledge_page.config import Config, Source
from knowledge_page.llm import Client
from knowledge_page.store import Doc


@pytest.fixture
def server():
    """An OpenAI-compatible server, like vLLM or LM Studio. Replies are scripted."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.server.requests.append(body)
            if self.path.endswith("/embeddings"):
                data = [
                    {"object": "embedding", "index": i, "embedding": [float(len(text)), 1.0]}
                    for i, text in enumerate(body["input"])
                ]
                reply = {"object": "list", "data": data, "model": "m", "usage": {"prompt_tokens": 1, "total_tokens": 1}}
            else:
                content = self.server.replies.pop(0)
                choice = {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}
                reply = {"id": "1", "object": "chat.completion", "created": 1, "model": "m", "choices": [choice]}
            payload = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    http = HTTPServer(("127.0.0.1", 0), Handler)
    http.requests, http.replies = [], []
    threading.Thread(target=http.serve_forever, daemon=True).start()
    yield http
    http.shutdown()


def settings(server):
    options = {"api_base": f"http://127.0.0.1:{server.server_port}/v1", "api_key": "none"}
    return config.LLM(chat={"model": "openai/m", **options}, embedding={"model": "openai/e", **options})


def analysis(**values):
    return json.dumps({"summary": "S", "category": "Work", "entities": [], "questions": [], **values})


def test_whole_pipeline_over_http(db, server, tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "note.md").write_text("Apollo goes live in May")
    source = Source(type="documents", path=tmp_path / "docs", space="work")
    cfg = Config(llm=settings(server), categories=["Work", "Home"])
    llm = Client(cfg.llm)

    assert pipeline.ingest_source(db, source) == 1
    assert pipeline.ingest_source(db, source) == 0
    assert pipeline.embed_pending(db, llm) == 1
    assert pipeline.embed_pending(db, llm) == 0

    server.replies += [
        "I am not JSON",  # a weak model: the reply is retried
        "```json\n"
        + analysis(
            category="work",
            entities=[{"name": "Apollo", "kind": "Project"}],
            questions=[
                {"subject": "Apex", "question": "Not in the document"},
                {"subject": "Apollo", "question": "What is Apollo?"},
            ],
        )
        + "\n```",
    ]
    assert pipeline.analyse_pending(db, llm, cfg) == 1
    assert pipeline.analyse_pending(db, llm, cfg) == 0
    doc = db.execute("SELECT * FROM document").fetchone()
    assert (doc["summary"], doc["category"]) == ("S", "Work")
    entity = db.execute("SELECT * FROM entity").fetchone()
    assert (entity["name"], entity["kind"], entity["space"]) == ("Apollo", "project", "work")

    # The answer reaches the LLM when the document is analysed again.
    [question] = db.execute("SELECT * FROM question").fetchall()
    pipeline.knowledge.answer(db, question, "The billing system")
    server.replies += [analysis(), analysis()]
    assert pipeline.analyse_pending(db, llm, cfg) == 2
    assert any("The billing system" in r["messages"][0]["content"] for r in server.requests if "messages" in r)


class FakeLLM:
    embedding_model = "fake"
    max_distance = 0.7

    def __init__(self, fail=()):
        self.fail = fail

    def extract(self, schema, system, user):
        if any(word in user for word in self.fail):
            raise ValueError("no")
        return pipeline.Analysis(summary="S", category="Nonsense")


def documents(db, tmp_path, *names):
    for name in names:
        (tmp_path / f"{name}.txt").write_text(name)
    pipeline.ingest_source(db, Source(type="documents", path=tmp_path))


def test_failed_document_does_not_block_others(db, tmp_path):
    documents(db, tmp_path, "poison", "good", "fine")
    assert pipeline.analyse_pending(db, FakeLLM(["poison"]), Config()) == 2
    assert db.execute("SELECT title FROM document WHERE NOT analyzed").fetchone()[0] == "poison.txt"
    assert pipeline.analyse_pending(db, FakeLLM(), Config()) == 1


def test_unreachable_llm_stops_the_run(db, tmp_path):
    documents(db, tmp_path, *"abcdefgh")
    with pytest.raises(RuntimeError):
        pipeline.analyse_pending(db, FakeLLM([""]), Config())
    assert db.execute("SELECT sum(attempts) FROM document").fetchone()[0] == 5


def test_limit_and_locked_category(db, tmp_path):
    documents(db, tmp_path, "a", "b")
    db.execute("UPDATE document SET category = 'Home', category_locked = 1 WHERE title = 'a.txt'")
    assert pipeline.analyse_pending(db, FakeLLM(), Config(), limit=1) == 1
    pipeline.analyse_pending(db, FakeLLM(), Config())
    rows = db.execute("SELECT title, category FROM document ORDER BY title").fetchall()
    assert [tuple(row) for row in rows] == [("a.txt", "Home"), ("b.txt", "")]


def test_broken_file_is_retried_and_does_not_stop_the_rest(db, tmp_path):
    (tmp_path / "a.docx").write_bytes(b"PK\x03\x04\x00\xff\xfe broken")
    documents(db, tmp_path, "b")
    assert db.execute("SELECT count(*) FROM document").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM unit").fetchone()[0] == 1


def test_entities_without_a_kind_are_accepted():
    result = pipeline.Analysis.model_validate({"summary": "S", "entities": ["Apollo", {"name": "Ann", "kind": "person"}]})
    assert [(e.name, e.kind) for e in result.entities] == [("Apollo", "topic"), ("Ann", "person")]


def test_company_that_sends_mail_becomes_an_organization(db):
    people = [("Fabrikam Hosting", "billing@fabrikam.example"), ("Ann Lee", "ann@example.com")]
    with db:
        pipeline.knowledge.ingest(db, "work", Doc("m", "email", "Invoice", "x", people=people))
    found = [{"name": "Fabrikam Hosting", "kind": "organization"}, {"name": "Ann Lee", "kind": "topic"}]
    found += [{"name": "1240.00 EUR"}, {"name": "14 June 2025"}]
    row = db.execute("SELECT * FROM document").fetchone()
    pipeline.save_analysis(db, row, pipeline.Analysis(summary="S", entities=found), [])
    kinds = dict(tuple(each) for each in db.execute("SELECT name, kind FROM entity"))
    assert kinds == {"Fabrikam Hosting": "organization", "Ann Lee": "person"}


def test_ordinary_words_are_not_asked_about(db, tmp_path):
    (tmp_path / "a.txt").write_text("The timeout needs KRT approval")
    pipeline.ingest_source(db, Source(type="documents", path=tmp_path))
    questions = [{"subject": word, "question": f"What is {word}?"} for word in ("timeout", "KRT")]
    row = db.execute("SELECT * FROM document").fetchone()
    pipeline.save_analysis(db, row, pipeline.Analysis(summary="S", questions=questions), [])
    assert [each["subject"] for each in db.execute("SELECT subject FROM question")] == ["KRT"]
