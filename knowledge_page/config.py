import os
import re
import tomllib
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Source(Strict):
    type: Literal["email", "documents", "git", "teams"]
    path: Path | None = None  # all but teams
    space: str = "personal"
    author: str = ""  # git only: name or address to keep, empty keeps everyone
    # email only: leave out mail whose sender or title matches one of these, in any letter case
    exclude_sender: list[re.Pattern[str]] = []
    exclude_title: list[re.Pattern[str]] = []
    tenant: str = "organizations"  # teams only
    client_id: str = ""  # teams only: the Entra app registration
    files: bool = True  # teams only: read the files that are shared in chats

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.space == "manager":
            raise ValueError("A space cannot have the name manager: it is the role that opens sensitive topics")
        needed = "client_id" if self.type == "teams" else "path"
        if not getattr(self, needed):
            raise ValueError(f"A source of type {self.type} needs {needed}")
        if self.type != "email" and (self.exclude_sender or self.exclude_title):
            raise ValueError("exclude_sender and exclude_title work only for a source of type email")
        return self


class LLM(Strict):
    # Passed to LiteLLM as they are: model, api_base, temperature, timeout ...
    chat: dict[str, Any] = {"model": "ollama_chat/ministral-3:3b", "num_ctx": 16384, "max_tokens": 2000}
    embedding: dict[str, Any] = {"model": "ollama/embeddinggemma"}
    # Search leaves out text further than this from the query, as cosine distance. Fits embeddinggemma.
    max_distance: float = Field(0.7, gt=0, le=2)
    concurrency: int = Field(1, ge=1)


GUID = r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$"


class Microsoft(Strict):
    """Sign-in for a team server. The tenant is an id, so that no other tenant can sign in."""

    tenant: str = Field(pattern=GUID)
    client_id: str = Field(pattern=GUID)
    client_secret_file: Path
    public_url: str = Field(pattern=r"^https://[A-Za-z0-9.-]+(:\d+)?$")

    @property
    def authority(self) -> str:
        return f"https://login.microsoftonline.com/{self.tenant}"

    @property
    def issuer(self) -> str:
        return f"{self.authority}/v2.0"

    @property
    def resource(self) -> str:
        """The MCP address. Entra needs the same text as the Application ID URI."""
        return f"{self.public_url}/mcp"

    @property
    def scope(self) -> str:
        return f"{self.resource}/knowledge.read"


class Config(Strict):
    data: Path = Path("data")
    me: list[str] = []  # my names and mail addresses
    # Leave people out of mail, chats and transcripts: store only whether I or somebody else wrote it.
    strip_personal_data: bool = True
    categories: list[str] = ["Work", "Finance", "Health", "Home", "Travel", "Learning", "Other"]
    allowed_hosts: list[str] = ["localhost", "127.0.0.1"]
    llm: LLM = LLM()
    source: list[Source] = []
    microsoft: Microsoft | None = None

    @property
    def teams_cache(self) -> Path:
        return self.data / "teams-login.json"


def load() -> Config:
    path = Path(os.environ.get("KP_CONFIG", "knowledge.toml"))
    return Config.model_validate(tomllib.loads(path.read_text("utf-8")))
