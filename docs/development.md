# Local development

## Set up

You need [uv](https://docs.astral.sh/uv/) and Git. uv installs Python and the libraries.
`readpst` (package `pst-utils` or `libpst`) is needed only for PST files; on Windows, use WSL 2.

```sh
git clone https://github.com/olljanat-ai/knowledge-page.git
cd knowledge-page
uv run pytest
```

The tests need no LLM, no GPU, no network and no accounts.

## Run it with the example data

`examples/` has a small fictional archive: work mail, documents, a meeting transcript and
private notes. It shows two spaces, categories, a mail in Finnish, a question about two
addresses of one person, and mail that is left out (one private, one by a filter).

```sh
ollama pull ministral-3:3b && ollama pull embeddinggemma
export KP_CONFIG=examples/knowledge.toml
uv run kp sync    # 12 documents, one LLM call each
uv run kp serve   # http://localhost:8000
```

Good first questions: "When does Apollo go live, and what is still missing?", "How do I run
the migration?" and "When is the firewall in Tampere replaced?" (the answer is in Finnish mail).
To see commits too, add this repository as a source of type `git` with `path = "."`.

Do not develop with your own mail. `data/`, `sources/`, `knowledge.toml` and `.env` are in
`.gitignore`; never commit them.

Without an LLM, `kp sync` reports errors, but files are still read, and the page and
keyword search work. That is enough for most work on the page and the sources.

Python changes need a restart of `kp serve`. To start over, delete `data/example/`.

## Try the MCP server

```sh
npx @modelcontextprotocol/inspector --cli uv run kp mcp --method tools/list
npx @modelcontextprotocol/inspector --cli uv run kp mcp --method tools/call --tool-name search --tool-arg query=migration
```

For Copilot, with an API key and a tunnel instead of an Entra app:

```sh
uv run kp key add copilot --space work
uv run kp mcp-http                         # port 8001, MCP only
devtunnel host -p 8001 --allow-anonymous   # never port 8000: it has no login
```

The Copilot Studio settings are in the [README](../README.md#try-it-with-copilot-without-an-entra-app).

## Try the containers

```sh
docker compose up -d --build web sync
```

The paths and addresses in `knowledge.toml` differ there: see the comment in `compose.yaml`.

## Where things are

| File in `knowledge_page/` | Job |
|---|---|
| `cli.py`, `config.py` | The `kp` command, and `knowledge.toml` |
| `sources.py`, `teams.py` | Read mail, documents, Git and Teams into `Doc` objects |
| `store.py` | SQLite schema, documents and search |
| `knowledge.py` | People and topics, merging, and the questions |
| `pipeline.py` | The steps of `kp sync`, and the analysis prompt |
| `llm.py`, `assistant.py` | LLM calls, and the prompts for answers and pages |
| `web.py`, `templates/`, `static/` | The web page, without JavaScript |
| `graph.py` | The map, drawn as SVG |
| `privacy.py` | Personal data in messages, sensitive topics and removed topics |
| `handover.py` | Topics that depend on one person, references and deprecated topics |
| `mcp_server.py`, `api_keys.py` | The MCP tools, and MCP with API keys |
| `microsoft.py`, `users.py` | Entra sign-in, and password logins |

The design and its reasons are in [architecture.md](architecture.md).

## Rules for changes

- Every query that reads documents, entities or questions filters by space.
  `test_team.py`, `test_mcp.py` and `test_microsoft.py` guard this.
- Indexed text and LLM output are untrusted: never render them as raw HTML.
- Every change of behaviour comes with a test.
- Prefer a maintained library over own code. `uv add NAME` also updates `uv.lock`; commit both.
- **New source type:** add a function that yields units to `sources.py`, and its name to
  `Source.type` in `config.py`.
- **Changed mail reading** that must reach mail that is already stored: raise
  `MAIL_VERSION` in `sources.py`, or `DOCUMENT_VERSION` for documents.
- **Changed schema:** a new table appears by itself, but there are no migrations. A new
  column needs an `ALTER TABLE`, or a fresh database.
