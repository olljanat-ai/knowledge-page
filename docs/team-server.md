# Team server

A server with HTTPS, Microsoft sign-in for the web page, and an MCP address that
Copilot, VS Code and other AI tools can use. It runs on Docker Swarm; one machine
is enough.

People are managed in Microsoft Entra: an **app role** has the name of a space,
and everyone with the role sees that space.

## 1. Register the server in Entra

In the [Entra admin center](https://entra.microsoft.com), *App registrations* >
*New registration*. The examples use `knowledge.example.com`.

1. **Account type:** this organization only.
2. **Redirect URI:** type *Web*, `https://knowledge.example.com/auth/callback`.
3. **Certificates & secrets:** create a client secret and copy its value.
4. **Expose an API:** set the *Application ID URI* to
   `https://knowledge.example.com/mcp`, without a slash at the end. It must be
   exactly the MCP address, or Entra refuses MCP clients with `AADSTS9010010`.
   Its domain must be verified in your tenant.
5. **Expose an API:** add the scope `knowledge.read`, for admins and users.
6. **App roles:** create one for each space, for *Users/Groups*. *Value* is the
   name of the space, for example `team`. Add one with the value `manager`, for those who may
   see and mark sensitive topics and remove data. They need the roles of the spaces too.
7. **Manifest:** set `requestedAccessTokenVersion` (under `api`) to `2`.
8. *Enterprise applications* > your app > *Users and groups*: give people their
   roles. To give roles to groups needs Entra ID P1.

Someone without a role can sign in, but sees nothing. A role that you remove stops
working in the browser within 8 hours, and in MCP clients when their token expires,
normally in about an hour.

## 2. Configure

In `knowledge.toml`, set the sources with their `space`, the LLM, and:

```toml
data = "/data"

[microsoft]
tenant = "00000000-0000-0000-0000-000000000000"
client_id = "00000000-0000-0000-0000-000000000000"
client_secret_file = "/run/secrets/microsoft_client_secret"
public_url = "https://knowledge.example.com"
```

This replaces the password logins of `kp user`. The LLM is not a part of the stack:
point `api_base` at your GPU server, or use a cloud model.

## 3. Deploy

DNS must point to the node, and ports 80 and 443 must be open to the internet for
the certificate and for Copilot.

```sh
docker swarm init                                    # once
docker node update --label-add knowledge=true NODE   # the node that keeps the data

export KP_IMAGE=registry.example.com/knowledge-page:1
docker build -t $KP_IMAGE . && docker push $KP_IMAGE # with one node, no push is needed

printf %s 'THE CLIENT SECRET' | docker secret create microsoft_client_secret -

export KP_HOST=knowledge.example.com
export KP_SOURCES=/srv/knowledge/sources             # on that node, readable by user id 1000
docker stack deploy --with-registry-auth -c deploy/stack.yaml knowledge
docker service logs -f knowledge_sync
```

- **Change the configuration:** edit `knowledge.toml`, set `KP_CONFIG_VERSION=2`
  (then 3, ...), and deploy again.
- **Update:** build and push a new tag, set `KP_IMAGE`, and deploy again. The page
  is away for some seconds, because the database has one owner.
- **Back up:** `docker exec CONTAINER python -c "import sqlite3; sqlite3.connect('/data/knowledge.db').execute(\"VACUUM INTO '/data/backup.db'\")"`,
  then copy `/data/backup.db` away and delete it. It holds everything in plain text.

## 4. Connect AI tools

To try Copilot before you have an Entra app, use an API key: see the
[README](../README.md#try-it-with-copilot-without-an-entra-app).

The address is `https://knowledge.example.com/mcp`. Each person signs in and sees
only their own spaces. It is read-only.

**Copilot Studio.** Register a second app in Entra for it, with a client secret, and
under *API permissions* add `knowledge.read` of the first app. In your agent, *Tools* >
*Add a tool* > *New tool* > *Model Context Protocol*, then *OAuth 2.0* > *Manual*:

| Field | Value |
|---|---|
| Client ID, client secret | of the second app |
| Authorization URL | `https://login.microsoftonline.com/TENANT/oauth2/v2.0/authorize` |
| Token URL, refresh URL | `https://login.microsoftonline.com/TENANT/oauth2/v2.0/token` |
| Scopes | `https://knowledge.example.com/mcp/knowledge.read offline_access` |

Add the callback URL that it then shows to the second app as a *Web* redirect URI.

**VS Code.** Under *Expose an API* of the first app, add the client application
`aebc6443-996d-45c2-90f0-388ff96faa56` (VS Code) with the scope. Then add to `mcp.json`:

```json
{ "servers": { "knowledge": { "type": "http", "url": "https://knowledge.example.com/mcp" } } }
```

**Others** need a client id, since Entra does not let clients register themselves.
Register an app like the one for Copilot, with the redirect URI of that tool.

What an AI tool reads goes to its own LLM. A document in the index can also hold text
that tries to steer the tool, so let it ask before it sends or changes anything.
