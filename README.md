# knowledge-page

A self-hosted second brain. It reads your old emails, documents and Git commits,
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
docker compose exec ollama ollama pull llama3.1
docker compose exec ollama ollama pull nomic-embed-text
docker compose up -d
```

Open http://localhost:8000. Sync runs every hour; `docker compose logs -f sync`
shows the progress. Files must be readable by user id 1000.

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

Old `.doc`, `.ppt` and OpenDocument files are not read. Convert them first:
`soffice --headless --convert-to docx *.doc`.

## Use it in a team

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
