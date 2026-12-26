# knowledge-page

A self-hosted second brain. It reads your old emails, documents, Git commits, Teams chats and meeting transcripts,
and uses any LLM, self-hosted or cloud, to turn them into something you can ask.

- **Ask and search** everything at once, with links to the sources.
- **Map**: people, projects and topics, linked across mails, files and commits.
  The LLM can write a page about any of them.
- **Questions**: it asks you when something is unclear, and uses your answers.
- **Attachments** of mail and Teams messages, on a page of their own.
- **Categories** that you define. The LLM sorts, you can correct.
- **Privacy**: names are left out of messages, topics can be sensitive or removed.
- **Personal or team**: spaces keep private data private on a shared server.

How it works: [docs/architecture.md](docs/architecture.md).

## Try it with example data

With [uv](https://docs.astral.sh/uv/) and [Ollama](https://ollama.com) installed:

```sh
ollama pull ministral-3:3b && ollama pull embeddinggemma
export KP_CONFIG=examples/knowledge.toml
uv run kp sync && uv run kp serve
```

Then open http://localhost:8000 and ask "When does Apollo go live, and what is still
missing?". All people and companies in `examples/` are fictional.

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

### Personal data is left out of messages

Mail, Teams chats and meeting transcripts are stored without people: every message shows only
whether it is from you or from others. Say who you are at the top of `knowledge.toml`, with all
your names and addresses, or every message counts as from others:

```toml
me = ["Ann Lee", "ann@example.com"]
```

- Names of senders, recipients and speakers become `[me]` and `[other]`, also in greetings,
  signatures and quoted mail. Mail addresses, phone numbers and Finnish identity codes go too.
- People who are only mentioned in the text are taken out when the LLM has read the message.
  Until then their names are stored, and a small model misses some. First names of people
  who are not in the message stay.
- Companies that send mail, such as `Fabrikam Hosting <billing@fabrikam.example>`, keep their name.
- It is no guarantee of anonymity: a text can tell who somebody is without the name.
- Documents, attached files and commits keep the names in them.
- A change of this setting, or of `me`, reads everything again, and the LLM analyses the
  changed messages again. Messages whose source is gone keep their names: `kp sync` tells
  how many, and `kp forget` removes them.

Set `strip_personal_data = false` to keep the people, for example for a private archive.

### Attachments

Files that came with mail and Teams messages are indexed as documents of their own, once for
each file however many messages have it. The *Attachments* page filters them by type, sender
and words. Only the text is stored, so open the message in its own system to get the file.
Pictures, archives, scans without text and types that cannot be read are listed by name.

### Private and confidential mail is left out

Mail whose sensitivity is *Personal*, *Private* or *Confidential* in Outlook is
never stored, in any mail format. It is removed at the next sync if an older
version stored it. This mark is the only thing that counts. Still indexed are a
normal reply that quotes such a mail, mail that only has the word in its subject,
and mail with a Microsoft Purview sensitivity label but without this mark.

### Leave out mail by sender or title

An `email` source can have filters, as lists of
[regular expressions](https://docs.python.org/3/library/re.html#regular-expression-syntax):

```toml
[[source]]
type = "email"
path = "/sources/mail"
exclude_sender = ['@newsletter\.example\.com', 'Payroll']
exclude_title = ['^out of office', 'salary|palkka']
```

- A mail that matches any of them is never stored. Letter case does not matter.
- The sender is matched as `Ann Lee <ann@example.com>`, so an expression can use the
  name or the address. Without `^` or `$`, it matches anywhere in the text.
- Use single quotes, or every `\` must be written twice.
- A changed filter also reaches mail that is stored already: the next sync removes what
  now matches, and brings back what no longer does.
- Replies have titles like `RE: Salary`, so `^salary` misses them.

### Teams

**Meeting transcripts:** download them from the meeting's recap in Teams as
`.vtt` or `.docx`, and put them in a `documents` folder. Speakers in a `.vtt`
are linked to the map. Reading them automatically needs an administrator's
consent, so it is not built in.

**Chats** (work or school account; Microsoft does not offer this for personal
accounts, and channels need an administrator's consent):

1. In the [Entra admin center](https://entra.microsoft.com), register an app.
   Under *Authentication*, allow public client flows. Under *API permissions*,
   add the delegated Microsoft Graph permissions `Chat.Read` and `Files.Read.All`.
2. Add a `teams` source with its client id to `knowledge.toml`, as in the example file.
3. Sign in once: `kp teams-login`, or `docker compose run --rm sync kp teams-login`.

`Files.Read.All` is for the files that are shared in chats, which are in the OneDrive of the sender.
It opens every file that you can open yourself, but only those in your chats are read. Without it, set
`files = false`, and the files are listed by name. If you signed in before, run `kp teams-login` again.

Neither permission needs an administrator's consent by default, but your organization
can block app registration or consent. Ask before you copy work chats to a laptop.

Old `.doc`, `.ppt` and OpenDocument files are not read. Convert them first:
`soffice --headless --convert-to docx *.doc`.

## Hand over what you know

The *Handover* page lists the topics that depend on you: you are in more documents about
them than anybody else. Where messages have no names, you wrote at least a third of them.
It needs `me` in `knowledge.toml`, as above.

For each topic, do one of these, on that page or on the topic's own page:

- **Write down what is missing**, as a text file in a folder that is synced.
- **Refer to documentation** that exists in another system: a web address, or any place such
  as a network path. Only the reference is stored, the tool does not open it. Search,
  answers and MCP then tell people where to look.
- **Mark it as deprecated**, with the reason or what replaced it. Its documents stay as
  background, and answers say that it is no longer in use.

The list counts who sent, received or is named in a document. It cannot see who really knows
a topic, and files without names in them count for nobody.

## Remove a topic, or mark it as sensitive

Open the topic from the map. Its page has both actions, and the *Privacy* page lists the result.
A document is about a topic when it is linked to it or has one of its names in the text, and
attachments follow their message.

- **Sensitive:** only people with the role `manager` see the topic and all documents about it.
  To others they do not exist: not in lists, search, answers, the map, topic pages or MCP.
- **Remove its data:** a page shows what will go, then it is deleted from the database, and the
  next sync does not bring it back. The name itself is kept, to recognise new documents. The
  original mail and files, and your backups, are not touched.

Give the role with `--space manager`, next to the spaces: `kp user add ann --space team --space manager`.
With Microsoft sign-in, it is an app role. Without logins you are the manager. AI tools are not,
until you start them with `kp mcp --space work --space manager`. A name with one or two letters
is too short to look for, so only linked documents count.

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

### Try it with Copilot, without an Entra app

Copilot Studio can also connect with an API key. This is meant for development: a
key is not a person, so everyone who uses the agent sees the same spaces.

1. Create a key for the space that Copilot may read. It is shown once.
   ```sh
   docker compose exec web kp key add copilot --space demo
   ```
2. Start the MCP server. It has its own port with nothing else on it.
   ```sh
   docker compose run --rm -p 127.0.0.1:8001:8001 web kp mcp-http --host 0.0.0.0
   ```
3. Give it an HTTPS address, for example with
   [Dev Tunnels](https://learn.microsoft.com/azure/developer/dev-tunnels/):
   ```sh
   devtunnel host -p 8001 --allow-anonymous
   ```
   Anonymous is for the tunnel only; the key is still needed. **Never open a tunnel
   to port 8000**: the personal web page has no login.
4. In Copilot Studio, add a *Model Context Protocol* tool with the tunnel address
   followed by `/mcp`. Choose *API key*, type *Header*, name `X-API-Key`.

Stop the tunnel when you are done, and remove the key with `kp key remove copilot`.
Without containers, leave out `docker compose ...` and run `uv run kp ...`.

### Before you connect an AI tool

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

Everyone in a space can read all of it but sensitive topics, answer its questions and change categories.

To delete something that was indexed by mistake, remove its source from the
config and run `kp forget <start of the URI>`, for example `kp forget /sources/hr/`.
Emails start with `mid:` and commits with `git:<repository>:`.

## Develop

`uv run pytest` runs the tests. For the rest, see [docs/development.md](docs/development.md).
