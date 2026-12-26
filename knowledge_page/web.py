"""The web page. No JavaScript: every page is rendered on the server."""

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection, Row
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from markupsafe import Markup
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import assistant, knowledge, store, users
from .config import Config
from .llm import Client

log = logging.getLogger(__name__)
HERE = Path(__file__).parent

# LLM output can carry text from hostile mail: no raw HTML, and no images, which could leak data.
markdown = MarkdownIt("js-default").disable("image")

HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; img-src 'self' data:; "
    "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}


@dataclass
class Viewer:
    name: str
    spaces: list[str]

    def scope(self, space: str) -> list[str]:
        """The spaces to read: one, or all of the viewer's when none is chosen."""
        return [s for s in self.spaces if space in ("", s)]


def create_app(config: Config, llm: Client | None = None) -> FastAPI:
    llm = llm or Client(config.llm)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=config.allowed_hosts, www_redirect=False)
    app.mount("/static", StaticFiles(directory=HERE / "static"))
    templates = Jinja2Templates(HERE / "templates")
    templates.env.filters["markdown"] = lambda text: Markup(markdown.render(text))

    @app.middleware("http")
    async def protect(request: Request, call_next):
        # Browsers send Origin with every POST, so this stops cross-site forms.
        origin = request.headers.get("origin")
        if request.method == "POST" and origin and urlsplit(origin).netloc != request.headers["host"]:
            return PlainTextResponse("Cross-site request refused", 403)
        response = await call_next(request)
        response.headers.update(HEADERS)
        return response

    def database() -> Iterator[Connection]:
        db = store.connect(config.data / "knowledge.db")
        try:
            yield db
        finally:
            db.close()

    Database = Annotated[Connection, Depends(database)]

    basic = HTTPBasic(auto_error=False)

    def viewer(db: Database, given: Annotated[HTTPBasicCredentials | None, Depends(basic)]) -> Viewer:
        if users.exist(db):
            spaces = users.login(db, given.username, given.password) if given else None
            if spaces is None:
                raise HTTPException(401, "Log in", {"WWW-Authenticate": "Basic"})
            return Viewer(given.username, spaces)
        spaces = {row["space"] for row in db.execute("SELECT DISTINCT space FROM document")}
        return Viewer("", sorted(spaces | {source.space for source in config.source}))

    User = Annotated[Viewer, Depends(viewer)]

    def render(request: Request, db: Connection, user: Viewer, name: str, status: int = 200, **values):
        waiting = db.execute(
            f"SELECT count(*) FROM question WHERE NOT answered AND space IN ({store.marks(user.spaces)})",
            user.spaces,
        ).fetchone()[0]
        context = {"user": user, "waiting": waiting, "categories": config.categories, **values}
        return templates.TemplateResponse(request, name, context, status)

    def visible(db: Connection, user: Viewer, table: str, row_id: int) -> Row:
        row = db.execute(
            f"SELECT * FROM {table} WHERE id = ? AND space IN ({store.marks(user.spaces)})",
            (row_id, *user.spaces),
        ).fetchone()
        if row is None:
            raise HTTPException(404)
        return row

    @app.get("/")
    def home(request: Request, db: Database, user: User):
        counts = db.execute(
            f"""SELECT category, count(*) AS count FROM document
            WHERE space IN ({store.marks(user.spaces)}) GROUP BY category ORDER BY count DESC""",
            user.spaces,
        ).fetchall()
        return render(request, db, user, "home.html", counts=counts)

    @app.get("/search")
    def search(request: Request, db: Database, user: User, q: str = "", space: str = "", category: str = ""):
        spaces = user.scope(space)
        if q.strip():
            rows = assistant.find(db, llm, spaces, q, category, limit=50)
        else:
            rows = db.execute(
                f"""SELECT *, substr(text, 1, 300) AS chunk FROM document
                WHERE space IN ({store.marks(spaces)}) AND (? = '' OR category = ?)
                ORDER BY date DESC LIMIT 100""",
                (*spaces, category, category),
            ).fetchall()
        best = {row["id"]: row for row in reversed(rows)}  # the best chunk of each document
        docs = list(reversed(best.values()))
        return render(request, db, user, "results.html", docs=docs, q=q, space=space, category=category)

    @app.post("/ask")
    def ask(
        request: Request,
        db: Database,
        user: User,
        q: Annotated[str, Form(min_length=1)],
        space: Annotated[str, Form()] = "",
        category: Annotated[str, Form()] = "",
    ):
        try:
            answer, rows = assistant.ask(db, llm, user.scope(space), q, category)
            status = 200
        except Exception:
            log.exception("The LLM did not answer")
            answer, rows, status = "The LLM did not answer. The server log has the reason.", [], 502
        docs = list({row["id"]: row for row in rows}.values())
        return render(
            request, db, user, "results.html", status,
            answer=answer, docs=docs, q=q, space=space, category=category,
        )  # fmt: skip

    @app.get("/doc/{doc_id}")
    def document(request: Request, db: Database, user: User, doc_id: int):
        doc = visible(db, user, "document", doc_id)
        entities = db.execute(
            "SELECT e.* FROM entity e JOIN doc_entity ON entity_id = e.id WHERE doc_id = ? ORDER BY kind, name",
            (doc_id,),
        ).fetchall()
        return render(request, db, user, "document.html", doc=doc, entities=entities)

    @app.post("/doc/{doc_id}/category")
    def set_category(db: Database, user: User, doc_id: int, category: Annotated[str, Form()]):
        visible(db, user, "document", doc_id)
        if category not in config.categories:
            raise HTTPException(422, "Unknown category")
        with db:
            db.execute("UPDATE document SET category = ?, category_locked = 1 WHERE id = ?", (category, doc_id))
        return RedirectResponse(f"/doc/{doc_id}", 303)

    @app.get("/entities")
    def entities(request: Request, db: Database, user: User, q: str = "", kind: str = ""):
        rows = db.execute(
            f"""SELECT e.*, count(*) AS count FROM entity e JOIN doc_entity ON entity_id = e.id
            WHERE e.space IN ({store.marks(user.spaces)}) AND (? = '' OR kind = ?)
                AND EXISTS (SELECT 1 FROM alias WHERE entity_id = e.id AND instr(key, ?))
            GROUP BY e.id ORDER BY count DESC, name LIMIT 200""",
            (*user.spaces, kind, kind, knowledge.key(q)),
        ).fetchall()
        kinds = db.execute(
            f"SELECT DISTINCT kind FROM entity WHERE space IN ({store.marks(user.spaces)}) ORDER BY kind",
            user.spaces,
        ).fetchall()
        return render(request, db, user, "entities.html", entities=rows, kinds=kinds, q=q, kind=kind)

    @app.get("/entity/{entity_id}")
    def entity(request: Request, db: Database, user: User, entity_id: int):
        row = visible(db, user, "entity", entity_id)
        aliases = db.execute("SELECT key FROM alias WHERE entity_id = ? ORDER BY key", (entity_id,)).fetchall()
        docs = db.execute(
            """SELECT d.*, substr(text, 1, 300) AS chunk FROM document d JOIN doc_entity ON doc_id = d.id
            WHERE entity_id = ? ORDER BY date DESC LIMIT 100""",
            (entity_id,),
        ).fetchall()
        related = db.execute(
            """SELECT e.*, count(*) AS count FROM doc_entity mine
            JOIN doc_entity other ON other.doc_id = mine.doc_id AND other.entity_id != mine.entity_id
            JOIN entity e ON e.id = other.entity_id
            WHERE mine.entity_id = ? GROUP BY e.id ORDER BY count DESC, name LIMIT 30""",
            (entity_id,),
        ).fetchall()
        return render(request, db, user, "entity.html", entity=row, aliases=aliases, docs=docs, related=related)

    @app.post("/entity/{entity_id}/page")
    def write_page(db: Database, user: User, entity_id: int):
        row = visible(db, user, "entity", entity_id)
        try:
            assistant.write_page(db, llm, row)
        except Exception:
            log.exception("The LLM did not write the page")
            raise HTTPException(502, "The LLM did not answer. The server log has the reason.")
        return RedirectResponse(f"/entity/{entity_id}", 303)

    @app.get("/questions")
    def questions(request: Request, db: Database, user: User):
        rows = db.execute(
            f"""SELECT q.*, d.title FROM question q LEFT JOIN document d ON d.id = q.doc_id
            WHERE NOT answered AND q.space IN ({store.marks(user.spaces)}) ORDER BY q.id LIMIT 50""",
            user.spaces,
        ).fetchall()
        return render(request, db, user, "questions.html", questions=rows)

    @app.post("/questions/{question_id}")
    def answer(db: Database, user: User, question_id: int, answer: Annotated[str, Form()]):
        row = visible(db, user, "question", question_id)
        if not answer.strip() or (row["entity_a"] and answer not in ("yes", "no")):
            raise HTTPException(422, "Unknown answer")
        knowledge.answer(db, row, answer.strip(), user.name)
        return RedirectResponse("/questions", 303)

    return app
