# Architecture

One Python process, one SQLite file, any LLM. Nothing leaves the machine except
calls to the LLM you configure; with Ollama or vLLM, no document leaves it. A Teams
source also calls Microsoft, to read your chats.

```mermaid
flowchart LR
  subgraph Sources
    E[Email: mbox, Maildir, eml, msg, pst]
    D[Documents: pdf, docx, xlsx, pptx, md ...]
    G[Git commits]
    T[Teams chats via Microsoft Graph]
  end
  E & D & G & T -->|1 ingest| DB[(SQLite<br/>FTS5 + sqlite-vec)]
  DB <-->|2 embed| L[LLM via LiteLLM]
  DB <-->|3 analyse: summary, category,<br/>entities, questions| L
  DB -->|read-only| M[MCP server for<br/>local AI tools]
  DB --> W[Web UI: ask, search,<br/>entity pages, questions]
  W -->|answers| DB
```

## Sync pipeline

`kp sync` runs three steps. Each is incremental and resumable, so an
interrupted run continues where it stopped.

1. **Ingest** (no LLM). Each source is split into units: a file, a repository or a chat.
   A unit whose stamp (mtime + size, HEAD commit, or newest message) is unchanged is skipped.
   Text is stored, chunked and keyword-indexed. It is searchable at once.
2. **Embed.** Every chunk without a vector gets one. Changing the embedding
   model drops the vectors, so the next sync rebuilds them.
3. **Analyse.** One LLM call per document returns a summary, a category,
   the entities it mentions, and questions about what is unclear.

## Data model

| Table | Holds |
|---|---|
| `document` | One email, file, commit, answer or reference to another system: text, summary, category, space |
| `chunk`, `chunk_fts`, `chunk_vec` | Retrieval units with keyword and vector index |
| `entity`, `alias` | People, projects, technologies... and every name they go by |
| `doc_entity` | The map: which document mentions which entity |
| `attachment` | Which message a file came with. The file itself is a `document` |
| `deprecated` | Entities that are no longer in use, and why |
| `sensitive` | Entities that only managers see |
| `removed`, `removed_word`, `removed_document` | Topics that must not come back |
| `redacted` | A hash of what was read, for messages that lost names after the analysis |
| `question` | Clarifications, open and answered |
| `user`, `member` | Team logins and the spaces they may see |

Commit authors, and people in messages when `strip_personal_data` is off, are linked by
address without the LLM, so that one person meets on one page. Otherwise a message is linked
only to *Me* or *Others*. Entities are related
when they share documents.

## Clarifications

- **Open question:** the LLM meets something it cannot resolve ("What is
  Apollo?"). The answer is stored as a document, so it is searchable and
  citable. It is also given to the LLM for every later document that mentions
  the subject, and the document that raised it is analysed again.
- **Same thing?** Two names look alike, or one name has two addresses. "Yes"
  merges the entities, "no" is remembered.

A subject is asked about once per space.

## Personal and team

Every document, entity and question belongs to a **space**, and every read is
filtered by the spaces the user may see. Entities are never shared between
spaces, so a private mail cannot surface on a team page.

- **Personal:** no users exist, there is no login, and the server listens on
  localhost only.
- **Team:** the same container on a server. The first `kp user add` turns on
  login for everyone. Each source is assigned a space, and users are given
  spaces, for example a private one plus `team`. With a `[microsoft]` section,
  people sign in with Microsoft Entra instead, and their app roles are their
  spaces. See [team-server.md](team-server.md).

Run separate instances for private life and work if the two must not share a
machine or an LLM.

## Libraries

| Need | Library |
|---|---|
| Any LLM, chat and embeddings | LiteLLM |
| Validated structured output with retries | Instructor + Pydantic |
| Document to text | MarkItDown |
| Email / Outlook PST | Python `email`, `mailbox` / `readpst` |
| Git | GitPython |
| Teams sign-in / transcripts | MSAL / webvtt-py |
| Chunking | semantic-text-splitter |
| Keyword + vector search | SQLite FTS5 + sqlite-vec |
| Fuzzy name matching | RapidFuzz |
| MCP server | Official MCP Python SDK |
| Microsoft sign-in / token checks | MSAL / PyJWT |
| HTTPS | Caddy |
| Web / CLI | FastAPI, Jinja2, Pico CSS, Lucide icons, NetworkX (map layout) / Typer |

## Security

- Indexed text is untrusted. The LLM gets no tools, and its output is rendered
  without raw HTML or images under a strict Content-Security-Policy, so a
  hostile email cannot run script or leak data through the page.
- The MCP server cannot write: SQLite refuses it. It has no login, because it runs
  as a local process of a user who can read the database anyway. `--space` limits
  what an AI tool sees.
- `kp mcp-http` serves MCP with API keys for development. It is a separate server
  without the web page, each key opens only the spaces it was made for, only hashes
  of keys are stored, and it does not start when Microsoft sign-in is set up.
- On a team server, MCP is served at `/mcp` and needs an Entra access token. Its
  signature, tenant, audience, expiry and scope are checked on every request, and
  the app roles in it are the spaces of the caller. Browser sessions do not work there.
- Mail marked personal, private or confidential, or matched by a filter, is dropped while it is read, before anything is stored.
- Sensitive topics are hidden in one place: `privacy.restrict` puts filtered views in front of
  the tables on the connection of everybody who is not a manager, so a query cannot forget to
  check. Changes use a second connection, after a check on the first one. A page about a topic
  that others see is written only from what they may read, also when a manager asks for it.
- Someone who is not a manager can still guess that something is hidden, for example when a
  known document is missing.
- Cross-site POSTs and unknown Host headers are rejected.
- The database holds everything in plain text: keep it on an encrypted disk.
- The Teams sign-in is stored next to the database, readable by its owner only.
- Basic auth needs HTTPS, so put a reverse proxy in front of a team server.

## Known limits

- Vector search scans every chunk in the allowed spaces. This is fine to a few
  hundred thousand chunks; beyond that, use a vector index.
- SQLite has one writer. This suits one sync job and a team reading; move to
  PostgreSQL with pgvector if several servers must share the data.
- Only the start of a long document is analysed. All of it is searchable.
