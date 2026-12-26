import os
import tomllib
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Source(Strict):
    type: Literal["email", "documents", "git"]
    path: Path
    space: str = "personal"
    author: str = ""  # git only: name or address to keep, empty keeps everyone


class LLM(Strict):
    # Passed to LiteLLM as they are: model, api_base, temperature, timeout ...
    chat: dict[str, Any] = {"model": "ollama_chat/ministral-3:3b", "num_ctx": 16384, "max_tokens": 2000}
    embedding: dict[str, Any] = {"model": "ollama/embeddinggemma"}
    concurrency: int = Field(1, ge=1)


class Config(Strict):
    data: Path = Path("data")
    categories: list[str] = ["Work", "Finance", "Health", "Home", "Travel", "Learning", "Other"]
    allowed_hosts: list[str] = ["localhost", "127.0.0.1"]
    llm: LLM = LLM()
    source: list[Source] = []


def load() -> Config:
    path = Path(os.environ.get("KP_CONFIG", "knowledge.toml"))
    return Config.model_validate(tomllib.loads(path.read_text("utf-8")))
