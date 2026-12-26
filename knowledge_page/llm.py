"""Every LLM call goes through here."""

import os
import warnings

# LiteLLM's own type definitions trigger this one, once per type.
warnings.filterwarnings("ignore", message=".*using the `ReadOnly` qualifier.*")
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")  # no download at import

import instructor
import litellm
from pydantic import BaseModel

from . import config

litellm.telemetry = False
litellm.suppress_debug_info = True
litellm.drop_params = True

# Works with every model: the schema is in the prompt, and invalid replies are retried.
structured = instructor.from_litellm(litellm.completion, mode=instructor.Mode.MD_JSON)


def messages(system: str, user: str) -> list[dict[str, str]]:
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


class Client:
    def __init__(self, settings: config.LLM):
        self.settings = settings
        self.embedding_model: str = settings.embedding["model"]
        self.max_distance = settings.max_distance

    def chat(self, system: str, user: str) -> str:
        reply = litellm.completion(messages=messages(system, user), **self.settings.chat)
        return reply.choices[0].message.content or ""

    def extract[T: BaseModel](self, schema: type[T], system: str, user: str) -> T:
        return structured.chat.completions.create(
            response_model=schema,
            messages=messages(system, user),
            max_retries=2,
            **self.settings.chat,
        )

    def embed(self, texts: list[str]) -> list[list[float]]:
        reply = litellm.embedding(input=texts, **self.settings.embedding)
        return [item["embedding"] for item in reply.data]
