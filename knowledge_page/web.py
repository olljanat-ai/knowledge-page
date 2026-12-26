"""The web page. No JavaScript: every page is rendered on the server."""

import json
import logging
import re
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection, Row
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from markupsafe import Markup
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import assistant, graph, handover, knowledge, microsoft, privacy, store, users
from .config import Config
from .llm import Client
from .mcp_server import caller_spaces, create_server

log = logging.getLogger(__name__)
HERE = Path(__file__).parent

# LLM output can carry text from hostile mail: no raw HTML, and no images, which could leak data.
markdown = MarkdownIt("js-default").disable("image")

HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; font-src 'self'; img-src 'self' data:; "
    "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}


@dataclass
class Viewer:
    name: str
    spaces: list[str]
    manager: bool  # sees sensitive topics, and decides which topics are sensitive or removed

    def scope(self, space: str) -> list[str]:
        """The spaces to read: one, or all of the viewer's when none is chosen."""
        return [s for s in self.spaces if space in ("", s)]


# Attachment types that belong together in the list.
FILE_TYPES = {
    "Documents": ["pdf", "doc", "docx", "odt", "rtf", "md", "txt", "html", "htm", "rst", "org", "epub"],
    "Spreadsheets": ["xls", "xlsx", "xlsm", "csv", "ods"],
    "Presentations": ["ppt", "pptx", "odp"],
    "Pictures": ["png", "jpg", "jpeg", "gif", "bmp", "svg", "webp", "tif", "tiff", "heic"],
    "Messages": ["eml", "msg"],
}
SHOWN = 100  # attachments on a page


def file_size(size: int) -> str:
    if size < 1000:
        return f"{size} bytes" if size else ""
    return f"{size / 1000:.0f} kB" if size < 1_000_000 else f"{size / 1_000_000:.1f} MB"


def turns(doc: Row) -> list[dict]:
    """A chat or a meeting without personal data, as what I said and what others said."""
    if doc["kind"] not in ("chat", "meeting"):
        return []
    parts = re.split(r"^(?:(\d\d:\d\d) )?(me|others): ", doc["text"], flags=re.MULTILINE)
    if parts[0].strip() or len(parts) < 4:
        return []  # it has names or no speakers
    return [
        {"time": time, "who": who, "text": text.strip()}
        for time, who, text in zip(parts[1::3], parts[2::3], parts[3::3])
    ]


def create_app(config: Config, llm: Client | None = None) -> FastAPI:
    llm = llm or Client(config.llm)
    entra = config.microsoft
    hosts = config.allowed_hosts + ([urlsplit(entra.public_url).hostname] if entra else [])
    mcp_server = entra and create_server(
        config,
        caller_spaces,
        llm,
        auth=microsoft.mcp_auth(entra),
        token_verifier=microsoft.Verifier(entra),
    )
    # Stateless: every request is checked and answered on its own. Host and Origin are checked below.
    mcp_app = mcp_server and mcp_server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if mcp_server:
            async with mcp_server.session_manager.run():
                yield
        else:
            yield

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts, www_redirect=False)
    app.mount("/static", StaticFiles(directory=HERE / "static"))
    templates = Jinja2Templates(HERE / "templates")
    templates.env.filters["file_size"] = file_size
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

    def writable() -> Iterator[Connection]:
        db = store.connect(config.data / "knowledge.db")
        try:
            yield db
        finally:
            db.close()

    # Sees everything, so check with visible() on the other connection first.
    Writable = Annotated[Connection, Depends(writable)]

    basic = HTTPBasic(auto_error=False)

    def viewer(
        request: Request, db: Database, given: Annotated[HTTPBasicCredentials | None, Depends(basic)]
    ) -> Viewer:
        name, roles = roles_of(request, db, given)
        # From here on, this connection does not show sensitive topics to others than managers.
        return Viewer(name, privacy.restrict(db, roles), privacy.MANAGER in roles)

    def roles_of(request: Request, db: Connection, given: HTTPBasicCredentials | None) -> tuple[str, list[str]]:
        if entra:
            user = request.session.get("user")
            if user and user["until"] > time.time():
                return user["name"], user["spaces"]
            if request.method != "GET":
                raise HTTPException(401, "Your session has ended. Open the page again to sign in.")
            request.session["next"] = request.url.path
            raise HTTPException(303, headers={"Location": "/auth/login"})
        if users.exist(db):
            spaces = users.login(db, given.username, given.password) if given else None
            if spaces is None:
                raise HTTPException(401, "Log in", {"WWW-Authenticate": "Basic"})
            return given.username, spaces
        # Without logins, there is one user, and everything is theirs.
        return "", [*sorted({*store.spaces(db), *(source.space for source in config.source)}), privacy.MANAGER]

    User = Annotated[Viewer, Depends(viewer)]

    def render(request: Request, db: Connection, user: Viewer, name: str, status: int = 200, **values):
        waiting = db.execute(
            f"SELECT count(*) FROM question WHERE NOT answered AND space IN ({store.marks(user.spaces)})",
            user.spaces,
        ).fetchone()[0]
        if "docs" in values:
            values["writers"] = knowledge.writers(db, [doc["id"] for doc in values["docs"]])
        context = {"user": user, "waiting": waiting, "categories": config.categories, "entra": entra, **values}
        return templates.TemplateResponse(request, name, context, status)

    def visible(db: Connection, user: Viewer, table: str, row_id: int) -> Row:
        row = db.execute(
            f"SELECT * FROM {table} WHERE id = ? AND space IN ({store.marks(user.spaces)})",
            (row_id, *user.spaces),
        ).fetchone()
        if row is None:
            raise HTTPException(404)
        return row

    def manager_only(user: Viewer) -> None:
        if not user.manager:
            raise HTTPException(403, "Only a manager can do this")

    if entra:
        sign_in = microsoft.SignIn(entra)
        with closing(store.connect(config.data / "knowledge.db")) as db:
            key = microsoft.session_key(db)
        app.add_middleware(
            SessionMiddleware, secret_key=key, session_cookie="__Host-session", https_only=True, same_site="lax"
        )

        @app.get("/auth/login")
        def login(request: Request):
            request.session["flow"] = flow = sign_in.start()
            return RedirectResponse(flow["auth_uri"], 303)

        @app.get("/auth/callback")
        def callback(request: Request):
            try:
                user = sign_in.finish(request.session.pop("flow", {}), dict(request.query_params))
            except (ValueError, KeyError) as error:
                log.warning("Refused a sign-in: %s", error)
                return PlainTextResponse("The sign-in failed. Open the page again.", 403)
            if not user["spaces"]:
                return PlainTextResponse(f"{user['name']} has no space here. Ask an administrator for a role.", 403)
            # One leading slash, so that the address cannot lead to another site.
            target = "/" + request.session.pop("next", "").lstrip("/\\")
            request.session["user"] = user
            return RedirectResponse(target, 303)

        @app.post("/auth/logout")
        def logout(request: Request):
            request.session.clear()
            return PlainTextResponse("You are signed out of the knowledge base.")

    @app.get("/")
    def home(request: Request, db: Database, user: User):
        counts = db.execute(
            f"""SELECT category, count(*) AS count FROM document
            WHERE space IN ({store.marks(user.spaces)}) GROUP BY category ORDER BY count DESC""",
            user.spaces,
        ).fetchall()
        docs = db.execute(
            f"""SELECT *, substr(text, 1, 300) AS chunk FROM document
            WHERE space IN ({store.marks(user.spaces)}) ORDER BY date DESC LIMIT 6""",
            user.spaces,
        ).fetchall()
        drawing = graph.draw(db, graph.top(db, user.spaces, limit=24))
        total = db.execute(
            f"""SELECT (SELECT count(*) FROM document WHERE space IN ({store.marks(user.spaces)})) AS documents,
                (SELECT count(DISTINCT doc_id) FROM attachment JOIN document ON id = doc_id
                    WHERE space IN ({store.marks(user.spaces)})) AS attachments,
                (SELECT count(*) FROM entity WHERE space IN ({store.marks(user.spaces)})
                    AND name NOT IN ('Me', 'Others')) AS topics""",
            user.spaces * 3,
        ).fetchone()
        return render(request, db, user, "home.html", counts=counts, docs=docs, drawing=drawing, total=total)

    @app.get("/attachments")
    def attachments(
        request: Request, db: Database, user: User, q: str = "", type: str = "", written: str = "",
        page: Annotated[int, Query(ge=1)] = 1,
    ):  # fmt: skip
        where, values = [f"d.space IN ({store.marks(user.spaces)})"], list(user.spaces)
        if words := re.findall(r"\w+", q):  # in the name and in the content
            where.append("d.id IN (SELECT doc_id FROM chunk_fts f JOIN chunk c ON c.id = f.rowid WHERE chunk_fts MATCH ?)")
            values.append(" AND ".join(f'"{word}"*' for word in words))
        known = [each for types in FILE_TYPES.values() for each in types]
        if type in FILE_TYPES:
            where.append(f"type IN ({store.marks(FILE_TYPES[type])})")
            values += FILE_TYPES[type]
        elif type:
            where.append(f"type NOT IN ({store.marks(known)})")
            values += known
        if written in ("me", "others"):
            where.append("parent_id IN (SELECT doc_id FROM doc_entity JOIN entity ON id = entity_id WHERE name = ?)")
            values.append(knowledge.ME if written == "me" else knowledge.OTHERS)
        rows = db.execute(
            f"""SELECT d.*, type, max(size) AS size, count(*) AS messages, max(p.date), p.id AS parent_id,
                p.title AS parent_title, p.kind AS parent_kind
            FROM attachment a JOIN document d ON d.id = a.doc_id JOIN document p ON p.id = a.parent_id
            WHERE {" AND ".join(where)} GROUP BY d.id ORDER BY d.date DESC, d.id LIMIT ? OFFSET ?""",
            (*values, SHOWN + 1, (page - 1) * SHOWN),
        ).fetchall()
        group = {each: name for name, types in FILE_TYPES.items() for each in types}
        return render(
            request, db, user, "attachments.html", files=rows[:SHOWN], more=len(rows) > SHOWN, page=page, q=q,
            type=type, written=written, group=group, types=[*FILE_TYPES, "Other"],
            writers=knowledge.writers(db, [row["parent_id"] for row in rows]),
        )  # fmt: skip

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
            answer, docs = assistant.ask(db, llm, user.scope(space), q, category)
            status = 200
        except Exception:
            log.exception("The LLM did not answer")
            answer, docs, status = "The LLM did not answer. The server log has the reason.", [], 502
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
        location = handover.location(doc["uri"]) if doc["kind"] == "link" else ""
        return render(
            request, db, user, "document.html", doc=doc, entities=entities, location=location, turns=turns(doc),
            files=knowledge.attachments(db, doc_id), messages=knowledge.attached_to(db, doc_id),
            writers=knowledge.writers(db, [doc_id]),
        )  # fmt: skip

    @app.post("/doc/{doc_id}/category")
    def set_category(db: Database, own: Writable, user: User, doc_id: int, category: Annotated[str, Form()]):
        visible(db, user, "document", doc_id)
        if category not in config.categories:
            raise HTTPException(422, "Unknown category")
        with own:
            own.execute("UPDATE document SET category = ?, category_locked = 1 WHERE id = ?", (category, doc_id))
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
        drawing = graph.draw(db, [row for row in rows if row["name"] not in (knowledge.ME, knowledge.OTHERS)][:40])
        return render(request, db, user, "entities.html", entities=rows, kinds=kinds, q=q, kind=kind, drawing=drawing)

    @app.get("/entity/{entity_id}")
    def entity(request: Request, db: Database, user: User, entity_id: int):
        row = visible(db, user, "entity", entity_id)
        keys = [each["key"] for each in knowledge.aliases(db, entity_id)]
        aliases = [key for key in keys if key != knowledge.key(row["name"])]
        docs = knowledge.documents(db, entity_id, 100)
        near = [each["id"] for each in knowledge.related(db, entity_id)[:16]]
        drawing = graph.around(db, [entity_id, *near])
        old = [each for each in handover.deprecated(db, [row["space"]]) if each["id"] == entity_id]
        return render(
            request, db, user, "entity.html", entity=row, aliases=aliases, docs=docs, drawing=drawing,
            references=handover.references(db, [row["space"]], entity_id), deprecated=old and old[0],
            sensitive=user.manager and any(each["id"] == entity_id for each in privacy.sensitive(db, [row["space"]])),
        )  # fmt: skip

    @app.get("/handover")
    def handover_page(request: Request, db: Database, user: User):
        references = handover.references(db, user.spaces)
        deprecated = handover.deprecated(db, user.spaces)
        documented = {each["entity_id"] for each in references} - {each["id"] for each in deprecated}
        return render(
            request, db, user, "handover.html", me=config.me, open=handover.topics(db, user.spaces, config.me),
            references=references, deprecated=deprecated, documented=len(documented), shown=handover.SHOWN,
        )  # fmt: skip

    def back_to(back: str, entity_id: int) -> RedirectResponse:
        return RedirectResponse("/handover" if back == "handover" else f"/entity/{entity_id}", 303)

    Back = Annotated[Literal["handover", "entity"], Form()]
    Note = Annotated[str, Form(max_length=300)]

    @app.post("/entity/{entity_id}/reference")
    def add_reference(
        db: Database,
        own: Writable,
        user: User,
        entity_id: int,
        location: Annotated[str, Form(min_length=1, max_length=1000)],
        note: Note = "",
        back: Back = "entity",
    ):
        row = visible(db, user, "entity", entity_id)
        if not location.strip():
            raise HTTPException(422, "The place is empty")
        handover.refer(own, row, location.strip(), note.strip())
        return back_to(back, entity_id)

    @app.post("/reference/{doc_id}/remove")
    def remove_reference(db: Database, own: Writable, user: User, doc_id: int):
        if visible(db, user, "document", doc_id)["kind"] != "link":
            raise HTTPException(404)
        with own:
            store.delete(own, [doc_id])
        return RedirectResponse("/handover", 303)

    @app.post("/entity/{entity_id}/deprecate")
    def deprecate(
        db: Database, own: Writable, user: User, entity_id: int, reason: Note = "", back: Back = "entity"
    ):
        visible(db, user, "entity", entity_id)
        handover.deprecate(own, entity_id, reason.strip())
        return back_to(back, entity_id)

    @app.post("/entity/{entity_id}/restore")
    def restore(db: Database, own: Writable, user: User, entity_id: int, back: Back = "entity"):
        visible(db, user, "entity", entity_id)
        handover.restore(own, entity_id)
        return back_to(back, entity_id)

    @app.post("/entity/{entity_id}/page")
    def write_page(db: Database, user: User, entity_id: int):
        row = visible(db, user, "entity", entity_id)
        reader = privacy.page_reader(config.data / "knowledge.db", user.spaces, entity_id)
        if reader is None:
            raise HTTPException(409, "All documents about this are sensitive. Mark it as sensitive too to write a page.")
        try:
            with closing(reader):
                assistant.write_page(reader, llm, row)
        except Exception:
            log.exception("The LLM did not write the page")
            raise HTTPException(502, "The LLM did not answer. The server log has the reason.")
        return RedirectResponse(f"/entity/{entity_id}", 303)

    @app.get("/privacy")
    def privacy_page(request: Request, db: Database, user: User):
        manager_only(user)
        return render(
            request, db, user, "privacy.html", sensitive=privacy.sensitive(db, user.spaces),
            removed=privacy.removed(db, user.spaces), stripped=config.strip_personal_data, me=config.me,
        )  # fmt: skip

    @app.post("/entity/{entity_id}/sensitive")
    def mark_sensitive(db: Database, user: User, entity_id: int):
        visible(db, user, "entity", entity_id)
        manager_only(user)
        privacy.mark_sensitive(db, entity_id)
        return RedirectResponse(f"/entity/{entity_id}", 303)

    @app.post("/entity/{entity_id}/not-sensitive")
    def unmark_sensitive(db: Database, user: User, entity_id: int):
        visible(db, user, "entity", entity_id)
        manager_only(user)
        privacy.unmark_sensitive(db, entity_id)
        return RedirectResponse(f"/entity/{entity_id}", 303)

    @app.get("/entity/{entity_id}/remove")
    def confirm_removal(request: Request, db: Database, user: User, entity_id: int):
        row = visible(db, user, "entity", entity_id)
        manager_only(user)
        ids = sorted(privacy.about(db, entity_id))
        docs = db.execute(
            """SELECT *, substr(text, 1, 300) AS chunk FROM document
            WHERE id IN (SELECT value FROM json_each(?)) ORDER BY date DESC LIMIT 100""",
            (json.dumps(ids),),
        ).fetchall()
        return render(request, db, user, "remove.html", entity=row, docs=docs, count=len(ids))

    @app.post("/entity/{entity_id}/remove")
    def remove_topic(db: Database, user: User, entity_id: int):
        row = visible(db, user, "entity", entity_id)
        manager_only(user)
        privacy.remove_topic(db, row)
        return RedirectResponse("/privacy", 303)

    @app.post("/removed/{removed_id}/allow")
    def allow_again(db: Database, user: User, removed_id: int):
        visible(db, user, "removed", removed_id)
        manager_only(user)
        privacy.allow_again(db, removed_id)
        return RedirectResponse("/privacy", 303)

    @app.get("/questions")
    def questions(request: Request, db: Database, user: User):
        rows = db.execute(
            f"""SELECT q.*, d.title FROM question q LEFT JOIN document d ON d.id = q.doc_id
            WHERE NOT answered AND q.space IN ({store.marks(user.spaces)}) ORDER BY q.id LIMIT 50""",
            user.spaces,
        ).fetchall()
        return render(request, db, user, "questions.html", questions=rows)

    @app.post("/questions/{question_id}")
    def answer(db: Database, own: Writable, user: User, question_id: int, answer: Annotated[str, Form()]):
        row = visible(db, user, "question", question_id)
        if not answer.strip() or (row["entity_a"] and answer not in ("yes", "no")):
            raise HTTPException(422, "Unknown answer")
        knowledge.answer(own, row, answer.strip(), user.name)
        return RedirectResponse("/questions", 303)

    if mcp_app:
        app.mount("/", mcp_app)  # last: it serves /mcp and its OAuth metadata, and nothing else
    return app
