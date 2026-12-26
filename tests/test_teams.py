import stat
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from knowledge_page import knowledge, pipeline, sources, teams
from knowledge_page.config import Source

SOURCE = Source(type="teams", client_id="app", space="me")


def message(when, name, html, **more):
    sender = {"user": {"displayName": name}} if name else None
    return {
        "createdDateTime": when, "messageType": "message", "from": sender,
        "body": {"contentType": "html", "content": html}, **more,
    }  # fmt: skip


@pytest.fixture
def graph(monkeypatch):
    """Microsoft Graph with one chat, two messages a page, newest first."""
    state = {"calls": [], "throttle": 1, "messages": [
        message("2025-05-06T09:00:00Z", "Bob Ray", "<p>Moved to <b>June</b></p>", attachments=[{"name": "plan.docx"}]),
        message("2025-05-06T08:00:00Z", "Ann Lee", "<p>When is go-live?</p>"),
        message("2025-05-05T10:00:00Z", "Ann Lee", "<p>secret</p>", deletedDateTime="2025-05-05T11:00:00Z"),
        message("2025-05-05T09:00:00Z", None, "<p>x</p>", messageType="systemEventMessage"),
        message("2025-05-04T09:00:00Z", "Ann Lee", "<p>Hello</p>"),
    ]}  # fmt: skip

    def get(url, params, headers, timeout, follow_redirects):
        assert headers == {"Authorization": "Bearer token"}
        request = httpx.Request("GET", url)
        state["calls"].append(url)
        if state["throttle"]:
            state["throttle"] -= 1
            return httpx.Response(429, headers={"Retry-After": "0"}, request=request)
        if url.endswith("/me/chats"):
            members = [{"displayName": "Ann Lee", "email": "ann@example.com"}, {"displayName": "Bob Ray", "email": None}]
            latest = {"createdDateTime": state["messages"][0]["createdDateTime"]}
            chat = {"id": "c1", "topic": None, "members": members, "lastMessagePreview": latest}
            return httpx.Response(200, json={"value": [chat, {"id": "empty"}]}, request=request)
        start = int(url.partition("skip=")[2] or 0)
        body = {"value": state["messages"][start : start + 2]}
        if start + 2 < len(state["messages"]):
            body["@odata.nextLink"] = f"{teams.GRAPH}/chats/c1/messages?skip={start + 2}"
        return httpx.Response(200, json=body, request=request)

    monkeypatch.setattr(teams.httpx, "get", get)
    monkeypatch.setattr(teams.Session, "token", lambda self: "token")
    monkeypatch.setattr(teams.Session, "__init__", lambda self, source, cache: None)
    return state


def test_chat_becomes_one_document_a_day(db, graph):
    assert pipeline.ingest_source(db, SOURCE) == 2
    rows = db.execute("SELECT * FROM document WHERE kind = 'chat' ORDER BY date").fetchall()
    assert [row["uri"] for row in rows] == ["teams:c1:2025-05-04", "teams:c1:2025-05-06"]
    assert rows[1]["title"] == "Teams: Ann Lee, Bob Ray 2025-05-06"
    assert rows[1]["text"] == "08:00 Ann Lee: When is go-live?\n09:00 Bob Ray: Moved to **June**\nAttachment: plan.docx"
    assert knowledge.find(db, "me", "ann@example.com") == knowledge.find(db, "me", "Ann Lee")


def test_next_sync_reads_only_the_new_days(db, graph):
    pipeline.ingest_source(db, SOURCE)
    graph["calls"].clear()
    assert pipeline.ingest_source(db, SOURCE) == 0
    assert len(graph["calls"]) == 1  # the chat list
    graph["messages"].insert(0, message("2025-05-06T12:00:00Z", "Ann Lee", "Thanks"))
    graph["calls"].clear()
    assert pipeline.ingest_source(db, SOURCE) == 1
    assert len(graph["calls"]) == 3  # the chat list and two pages, not the whole history
    text = db.execute("SELECT text FROM document WHERE uri LIKE '%05-06'").fetchone()[0]
    assert "When is go-live?" in text and "Thanks" in text


def test_sign_in_is_needed_and_stored_privately(tmp_path, monkeypatch):
    class App:
        def __init__(self, *args, **kwargs):
            pass

        def get_accounts(self):
            return []

    monkeypatch.setattr(teams.msal, "PublicClientApplication", App)
    session = teams.Session(SOURCE, tmp_path / "data" / "login.json")
    with pytest.raises(RuntimeError, match="kp teams-login"):
        session.token()
    session.cache.has_state_changed = True
    session.save()
    assert stat.S_IMODE(session.path.stat().st_mode) == 0o600


def test_source_needs_its_own_settings():
    for values in ({"type": "teams"}, {"type": "email"}):
        with pytest.raises(ValidationError):
            Source(**values)


def test_meeting_transcript(tmp_path):
    (tmp_path / "Weekly.vtt").write_text(
        "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n<v Ann Lee>Apollo is late.</v>\n\n"
        "00:00:03.000 --> 00:00:05.000\n<v Ann Lee>Two weeks.</v>\n\n"
        "00:00:05.000 --> 00:00:07.000\n<v Bob Ray>Understood,\nthanks.</v>\n",
        "utf-8",
    )
    [(_, _, read)] = sources.units(Source(type="documents", path=Path(tmp_path)))
    [doc] = read(None)
    assert (doc.kind, doc.title) == ("meeting", "Weekly")
    assert doc.text == "Ann Lee: Apollo is late. Two weeks.\nBob Ray: Understood, thanks."
    assert doc.people == [("Ann Lee", ""), ("Bob Ray", "")]
