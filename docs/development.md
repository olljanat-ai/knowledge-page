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

## Run it with demo data

Use demo data, not your own mail. `data/`, `sources/`, `knowledge.toml` and `.env` are in
`.gitignore`; never commit them.

```sh
mkdir -p data/demo
printf '# Apollo\nApollo replaces the old invoicing system. Ann Lee leads it.\n' > data/demo/apollo.md
```

`knowledge.toml`:

```toml
data = "data"

[llm]
chat = { model = "ollama_chat/ministral-3:3b", num_ctx = 16384, max_tokens = 2000 }
embedding = { model = "ollama/embeddinggemma" }

[[source]]
type = "documents"
path = "data/demo"
space = "demo"

[[source]]
type = "git" # this repository
path = "."
space = "demo"
```

```sh
ollama pull ministral-3:3b && ollama pull embeddinggemma
uv run kp sync --limit 5   # analyse only 5 documents
uv run kp serve            # http://localhost:8000
```

Without an LLM, `kp sync` reports errors, but files are still read, and the page and
keyword search work. That is enough for most work on the page and the sources.

Python changes need a restart of `kp serve`. To start over, delete `data/knowledge.db*`.

## Try the MCP server

```sh
npx @modelcontextprotocol/inspector --cli uv run kp mcp --method tools/list
npx @modelcontextprotocol/inspector --cli uv run kp mcp --method tools/call --tool-name search --tool-arg query=invoicing
```

For Copilot, with an API key and a tunnel instead of an Entra app:

```sh
uv run kp key add copilot --space demo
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
| `web.py`, `templates/` | The web page |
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
  `MAIL_VERSION` in `sources.py`.
- **Changed schema:** a new table appears by itself, but there are no migrations. A new
  column needs an `ALTER TABLE`, or a fresh database.
