# knowledge-page

A self-hosted second brain. It reads your old emails, documents, Git commits, Teams chats and meeting transcripts,
and uses any LLM, self-hosted or cloud, to turn them into something you can ask.

- **Ask and search** everything at once, with links to the sources.
- **Map**: people, projects and topics, linked across mails, files and commits.
  The LLM can write a page about any of them.
- **Questions**: it asks you when something is unclear, and uses your answers.
- **Categories** that you define. The LLM sorts, you can correct.
- **Personal or team**: spaces keep private data private on a shared server.

How it works: [docs/architecture.md](docs/architecture.md).

## Run in containers

```sh
cp knowledge.example.toml knowledge.toml   # set data, paths and api_base as compose.yaml says
export KP_SOURCES=/path/to/my/archive      # mounted read-only as /sources
docker compose up -d ollama
docker compose exec ollama ollama pull ministral-3:3b
docker compose exec ollama ollama pull embeddinggemma
docker compose up -d
```

Open http://localhost:8000. Sync runs every hour; `docker compose logs -f sync`
shows the progress. Files must be readable by user id 1000.

### NVIDIA GPU

Install the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
(on Windows, Docker Desktop with WSL 2 has it built in), then run this once
before the commands above:

```sh
export COMPOSE_FILE=compose.yaml:compose.gpu.yaml   # Windows: use ; instead of :
```

The default models are chosen for a 6 GB card, such as a laptop RTX 4050:
`ministral-3:3b` and `embeddinggemma` need about 5 GB together. Keep
`concurrency = 1`. `docker compose exec ollama ollama ps` must show `100% GPU`;
if it does not, lower `num_ctx`.

## Run without containers

Needs [uv](https://docs.astral.sh/uv/), Git, and `readpst` (package `pst-utils`
or `libpst`) for Outlook PST files.

```sh
cp knowledge.example.toml knowledge.toml
uv run kp sync
uv run kp serve
```

The first sync of a large archive takes long, because every document is one LLM
call. Keyword search works as soon as the files are read, the newest documents
are analysed first, and you can stop and continue at any time.
`kp sync --limit 100` tries the settings on a few documents first.

## Choose the LLM

`[llm]` in `knowledge.toml` takes any [LiteLLM model](https://docs.litellm.ai/docs/providers)
for `chat` and for `embedding`: Ollama, vLLM, LM Studio, OpenAI, Azure, Anthropic,
Mistral and others. Put API keys in the environment or in `.env`.
With a cloud model, the text of your documents is sent to that provider.

## Get the data out

| Source | How |
|---|---|
| Gmail | [Google Takeout](https://takeout.google.com), mbox |
| Outlook | Export to a `.pst` file |
| Thunderbird | Point at the profile's `Mail` or `ImapMail` folder |
| Other IMAP | Sync to a Maildir with `mbsync` or `offlineimap` |

### Private mail is left out

Mail whose sensitivity is *Private* or *Personal* in Outlook is never stored, in
any mail format. It is removed at the next sync if an older version stored it.
*Confidential* mail is kept. The mark is the only thing that counts: a normal
reply that quotes a private mail is indexed, and so is mail that only has the
word "private" in its subject.

### Teams

**Meeting transcripts:** download them from the meeting's recap in Teams as
`.vtt` or `.docx`, and put them in a `documents` folder. Speakers in a `.vtt`
are linked to the map. Reading them automatically needs an administrator's
consent, so it is not built in.

**Chats** (work or school account; Microsoft does not offer this for personal
accounts, and channels need an administrator's consent):

1. In the [Entra admin center](https://entra.microsoft.com), register an app.
   Under *Authentication*, allow public client flows. Under *API permissions*,
   add the delegated Microsoft Graph permission `Chat.Read`.
2. Add a `teams` source with its client id to `knowledge.toml`, as in the example file.
3. Sign in once: `kp teams-login`, or `docker compose run --rm sync kp teams-login`.

`Chat.Read` needs no administrator's consent by default, but your organization
can block app registration or consent. Ask before you copy work chats to a laptop.

Old `.doc`, `.ppt` and OpenDocument files are not read. Convert them first:
`soffice --headless --convert-to docx *.doc`.

## Use it from other AI tools

For a team server, see [docs/team-server.md](docs/team-server.md). On your own machine, `kp mcp` is a read-only [MCP](https://modelcontextprotocol.io) server for tools on
the same machine, such as Claude, Cursor or VS Code. It can search, read a document
and look up a person or topic. The tool starts it, and nothing listens on the network.

```json
{
  "mcpServers": {
    "knowledge": {
      "command": "docker",
      "args": ["compose", "--project-directory", "/path/to/knowledge-page", "exec", "-T", "web", "kp", "mcp", "--space", "work"]
    }
  }
}
```

Without containers, use `uv` with
`["run", "--directory", "/path/to/knowledge-page", "kp", "mcp", "--space", "work"]`.

- What the tool reads goes to **its** LLM, often in the cloud. `--space` limits
  it; without it, every space is visible.
- An indexed email can hold text that tries to steer the tool. Let it ask you
  before it sends, changes or deletes anything.

## Use it in a team

For Microsoft sign-in, HTTPS, Copilot and Docker Swarm, follow
[docs/team-server.md](docs/team-server.md). The steps below are the simple
way, with passwords and your own reverse proxy.

1. Give each source in `knowledge.toml` a `space`, for example `team`.
2. Add users. The first one turns on login for everyone.
   ```sh
   docker compose exec web kp user add ann --space team --space ann
   ```
3. Remove `KP_ALLOW_ANONYMOUS` from `compose.yaml`, add the public host name to
   `allowed_hosts`, and put an HTTPS reverse proxy in front that keeps the
   `Host` header.

Everyone in a space can read all of it, answer its questions and change categories.

To delete something that was indexed by mistake, remove its source from the
config and run `kp forget <start of the URI>`, for example `kp forget /sources/hr/`.
Emails start with `mid:` and commits with `git:<repository>:`.

## Develop

```sh
uv run pytest
```
