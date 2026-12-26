"""Microsoft Teams chats of the signed-in user, read through Microsoft Graph."""

import base64
import hashlib
import logging
import os
import time
from collections.abc import Callable, Iterator
from itertools import groupby
from pathlib import Path
from typing import Any

import httpx
import msal

from .config import Source
from .store import Doc

log = logging.getLogger(__name__)

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPES = ["Chat.Read"]
FILE_SCOPES = ["Files.Read.All"]  # the files that others shared in a chat are in their OneDrive


class Session:
    """The sign-in, kept in a file that only the owner can read."""

    def __init__(self, source: Source, cache: Path):
        self.files = source.files
        self.path = cache
        self.cache = msal.SerializableTokenCache()
        if cache.exists():
            self.cache.deserialize(cache.read_text())
        self.app = msal.PublicClientApplication(
            source.client_id,
            authority=f"https://login.microsoftonline.com/{source.tenant}",
            token_cache=self.cache,
        )

    def save(self) -> None:
        if self.cache.has_state_changed:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
                file.write(self.cache.serialize())
            self.cache.has_state_changed = False

    def login(self, show: Callable[[str], None]) -> str:
        """Sign in with a code in any browser. Returns the account name."""
        flow = self.app.initiate_device_flow(SCOPES + FILE_SCOPES if self.files else SCOPES)
        if "user_code" not in flow:
            raise RuntimeError(flow.get("error_description", "The sign-in did not start"))
        show(flow["message"])
        result = self.app.acquire_token_by_device_flow(flow)
        if "access_token" not in result:
            raise RuntimeError(result.get("error_description", "The sign-in failed"))
        self.save()
        return result["id_token_claims"]["preferred_username"]

    def token(self) -> str:
        accounts = self.app.get_accounts()
        result = self.app.acquire_token_silent(SCOPES, accounts[0]) if accounts else None
        if not result or "access_token" not in result:
            raise RuntimeError("Not signed in to Teams: run kp teams-login")
        self.save()
        return result["access_token"]

    def file_token(self) -> str:
        accounts = self.app.get_accounts()
        result = self.app.acquire_token_silent(FILE_SCOPES, accounts[0]) if accounts else None
        if not result or "access_token" not in result:
            raise RuntimeError("No permission to read files: run kp teams-login again, or set files = false")
        self.save()
        return result["access_token"]


def get(token: Callable[[], str], url: str, params: dict[str, str] | None = None) -> httpx.Response:
    for _ in range(8):
        reply = httpx.get(
            url,
            params=params,
            headers={"Authorization": f"Bearer {token()}"},
            timeout=60,
            follow_redirects=True,  # file contents are on another server, which does not get the token
        )
        if reply.status_code not in (429, 503):
            break
        time.sleep(int(reply.headers.get("Retry-After", 10)))
    return reply.raise_for_status()


def read_files(file_token: Callable[[], str] | None, message: dict[str, Any]) -> list[Doc]:
    """The files that are shared in a message. One that cannot be opened is listed by its name.

    shortcut: such a file is not tried again, run kp forget teams: after the cause is fixed.
    """
    from .sources import MAX_BYTES, attachment

    found = []
    for item in message.get("attachments") or []:
        name, url = item.get("name"), item.get("contentUrl")
        if not name:
            continue
        date = message["createdDateTime"].replace("Z", "+00:00")
        size = 0
        if file_token and url:
            # Through Graph only, so that the token never goes to an address from a message.
            share = base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")
            try:
                size = get(file_token, f"{GRAPH}/shares/u!{share}/driveItem").json().get("size", 0)
                if size <= MAX_BYTES:
                    if doc := attachment(name, get(file_token, f"{GRAPH}/shares/u!{share}/driveItem/content").content, date):
                        found.append(doc)
                    continue
            except (httpx.HTTPError, RuntimeError) as error:
                log.warning("Could not open the Teams file %s: %s", name, error)
        key = hashlib.sha256(f"{url or item.get('id')}{name}".encode()).hexdigest()
        found.append(Doc(f"att:{key}", "attachment", name, "", date, type=Path(name).suffix.lower()[1:], size=size))
    return found


def pages(token: Callable[[], str], url: str, params: dict[str, str]) -> Iterator[dict[str, Any]]:
    """The items of a Graph list, across its pages."""
    query: dict[str, str] | None = params
    while url:
        body = get(token, url, query).json()
        yield from body["value"]
        url, query = body.get("@odata.nextLink", ""), None  # the link has the query in it


def message_text(message: dict[str, Any]) -> str:
    from .sources import to_text

    body = message["body"]
    text = body["content"] or ""
    if body["contentType"] == "html":
        text = to_text(text.encode(), ".html")
    names = [f"Attachment: {item['name']}" for item in message.get("attachments") or [] if item.get("name")]
    return "\n".join([text.strip(), *names]).strip()


def read_chat(
    token: Callable[[], str], file_token: Callable[[], str] | None, chat: dict[str, Any], previous: str | None
) -> Iterator[Doc]:
    """One document per chat and day, because single messages say too little.

    shortcut: later edits to days before the previous sync are missed, use
    lastModifiedDateTime when they matter.
    """
    members = [(m.get("displayName") or "", m.get("email") or "") for m in chat.get("members") or []]
    members = [member for member in members if any(member)]
    name = chat.get("topic") or ", ".join(name or address for name, address in members)
    messages = pages(
        token, f"{GRAPH}/chats/{chat['id']}/messages", {"$top": "50", "$orderby": "createdDateTime desc"}
    )
    for day, group in groupby(messages, lambda message: message["createdDateTime"][:10]):
        # Newest first. The last synced day is read again, since it was not over.
        if previous and day < previous[:10]:
            return
        lines = []
        authors, mentioned, files = [], [], []
        for message in group:
            sender = ((message.get("from") or {}).get("user") or {}).get("displayName")
            if message["messageType"] == "message" and not message.get("deletedDateTime"):
                if text := message_text(message):
                    lines.append(f"{message['createdDateTime'][11:16]} {sender or 'App'}: {text}")
                    authors.append((sender or "App", ""))
                    files += read_files(file_token, message)
                    mentioned += [
                        (user["displayName"], "")
                        for each in message.get("mentions") or []
                        if (user := (each.get("mentioned") or {}).get("user")) and user.get("displayName")
                    ]
        if lines:
            yield Doc(
                uri=f"teams:{chat['id']}:{day}",
                kind="chat",
                title=f"Teams: {name} {day}",
                text="\n".join(reversed(lines)),
                date=f"{day}T00:00:00+00:00",
                # Also those who have left the chat.
                people=list(dict.fromkeys([*members, *(each for each in authors if each[0] != "App"), *mentioned])),
                authors=list(dict.fromkeys(authors)),
                attachments=files,
            )


def units(
    token: Callable[[], str], file_token: Callable[[], str] | None = None
) -> Iterator[tuple[str, str, Callable[[str | None], Iterator[Doc]]]]:
    params = {"$expand": "members,lastMessagePreview", "$top": "50"}
    for chat in pages(token, f"{GRAPH}/me/chats", params):
        if latest := chat.get("lastMessagePreview"):
            yield chat["id"], latest["createdDateTime"], lambda previous, chat=chat: read_chat(
                token, file_token, chat, previous
            )
