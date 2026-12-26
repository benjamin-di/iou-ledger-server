# Run your own IOU Ledger

Choose one installation below. The [temporary demo](../README.md#try-it-locally)
is independent of both. Run the commands in Bash from the repository root.
Use a fresh data directory for the example. For real groups, substitute stable
member IDs that match your identity provider before recording any expenses.

## Docker Compose

Use Docker with the Compose plugin. The [Compose file](../examples/compose.yml)
uses the public Linux image for amd64 and arm64. It binds both ports to the
host's loopback interface and keeps SQLite, exports and sign-in state in the
`iou-data` volume at `/data`.

```bash
export COMPOSE_FILE=examples/compose.yml
docker compose up -d --wait
docker compose exec -T iou-ledger iou-ledger group-create demo-group --name "Weekend trip" --export-owner alice
docker compose exec -T iou-ledger iou-ledger member-add demo-group alice --name Alice --role owner
docker compose exec -T iou-ledger iou-ledger member-add demo-group bob --name Bob
docker compose exec -T iou-ledger iou-ledger health
```

Keep `COMPOSE_FILE` set in any shell you use for this example. Run the group and
member commands once. Next, [set a token](#connect-an-mcp-client) or
[configure sign-in](#web-sign-in). To stop the service while keeping your data,
run `docker compose down`. Removing the volume deletes the ledger.

## From source

Use Git, [uv](https://github.com/astral-sh/uv) and Python 3.12+ on Linux or
macOS. If you haven't [cloned the repository](../README.md#try-it-locally)
yet, do that first. Keep the data outside your checkout.

```bash
export IOU_LEDGER_DATA_DIR="$HOME/.local/share/iou-ledger"
uv sync --locked
uv run --locked iou-ledger group-create demo-group --name "Weekend trip" --export-owner alice
uv run --locked iou-ledger member-add demo-group alice --name Alice --role owner
uv run --locked iou-ledger member-add demo-group bob --name Bob
uv run --locked iou-ledger health
```

Run the group and member commands once. Set the same `IOU_LEDGER_DATA_DIR` in
every shell you use. A health response with `"status": "ok"` confirms SQLite
integrity. Choose which server to start below.

## Connect an MCP client

Choose [Codex CLI](#codex-cli-over-http), [MCPorter](#mcporter-over-http-or-stdio)
or another local client. Both HTTP and stdio use the standalone HTTP server.
Each person needs a separate bearer token. Generate at least 32 random
printable ASCII characters without spaces in a password manager. In Bash, paste
it at the hidden prompt for **one** of the following commands.

**Docker Compose** already runs in standalone mode.

```bash
read -rs -p "Alice's token: " token
printf '%s' "$token" | docker compose exec -T iou-ledger iou-ledger token-set alice
unset token
```

**From source**, set the token and start the local MCP server.

```bash
read -rs -p "Alice's token: " token
printf '%s' "$token" | uv run --locked iou-ledger token-set alice
unset token
export IOU_LEDGER_AUTH_MODE=standalone
uv run --locked iou-ledger serve-mcp
```

In your client's connection settings, use these values.

| Setting | Value |
| --- | --- |
| Transport | Streamable HTTP |
| URL | `http://127.0.0.1:8000/users/alice/mcp` |
| Authorization | Bearer, using Alice's saved token in the client's secret store |

Ask **“List my IOU groups”**. The `iou_list_groups` tool should return
`demo-group`. Then try **“I paid EUR 120 for dinner today in demo-group.
Split it equally with Bob. What is my balance?”** On a new ledger Alice
should be owed EUR 60. A retry with the same details should return
`possible_duplicate`. Only confirm a second charge if it actually happened.

To rotate a token, repeat `token-set` and update the client. Never paste it into
a chat. A cloud-hosted client cannot reach your loopback address. For a trusted
gateway, see [authentication and permissions](PERMISSIONS.md). Gateway mode
requires both a backend credential and a gateway-asserted identity.

### Codex CLI over HTTP

Set the token in the shell that launches Codex. This command stores the
environment variable name in your Codex configuration. Use only on a trusted
machine with a server you control listening on the configured port.

```bash
read -rs -p "Alice's token: " IOU_LEDGER_TOKEN
export IOU_LEDGER_TOKEN
codex mcp add iou --url http://127.0.0.1:8000/users/alice/mcp --bearer-token-env-var IOU_LEDGER_TOKEN
codex mcp get iou
```

Launch Codex from that shell. Check that `iou` offers 14 tools, then try
the group question above. Discovery was checked with Codex CLI 0.179.0.
Run `unset IOU_LEDGER_TOKEN` when finished and repeat the hidden prompt
when starting a new session.

### MCPorter over HTTP or stdio

With MCPorter 0.20.1 installed, set `IOU_LEDGER_TOKEN` as above. Save this
as `iou.json` outside your repository. Keep the placeholder literal so
MCPorter reads the token from the environment.

```json
{
  "imports": [],
  "mcpServers": {
    "iou": {
      "baseUrl": "http://127.0.0.1:8000/users/alice/mcp",
      "headers": {"Authorization": "Bearer ${IOU_LEDGER_TOKEN}"}
    }
  }
}
```

Run this from the directory containing the file. A new group has no balances yet.

```bash
mcporter --config ./iou.json call iou.iou_get_balances group_id=demo-group --output json --no-oauth
```

For a **stdio** client, keep the standalone HTTP server running. Install the
[Python project](#from-source) on the client machine with `uv sync --locked`
even if the server runs in Docker. Replace the `iou` object above with
the following object, using the absolute path to your executable.

```json
{
  "command": "/path/to/iou-ledger-server/.venv/bin/iou-ledger",
  "args": ["serve-mcp", "--stdio"],
  "env": {
    "IOU_LEDGER_STDIO_PERSON": "alice",
    "IOU_LEDGER_STDIO_TOKEN": "${IOU_LEDGER_TOKEN}"
  }
}
```

Repeat the same MCPorter call. Both transports should return the same balances.
The [stdio bridge](PERMISSIONS.md#local-stdio-clients) sends the token only to
the local service. If using a different port, update the HTTP URL and append
`"--port", "48117"` to `args`, substituting your server's port. Use a random
token of at least 32 printable ASCII characters without spaces. Other clients
may handle environment variables differently. Use their secret storage and
keep the raw token out of configuration files.

## Web sign-in

The web app needs HTTPS and an OpenID Connect provider. An MCP token cannot
sign you in. Skip this section if you only need MCP.

1. Register a **public** authorization-code client with PKCE (S256), token
   endpoint authentication method `none` and scopes `openid profile groups`.
   Set the redirect URI to `https://iou.example.com/connections/callback`,
   replacing the example hostname with your own.
2. Include a stable `sub`, a `groups` array containing `iou-users` and an
   administrator-controlled `person_id` in the ID token. Alice's `person_id`
   must be `alice` for this example. Use 1–64 lowercase letters, digits,
   underscores or hyphens, starting with a letter or digit. Each person needs
   a unique ID. The required group admits users to the app. The ledger roster
   determines which groups they can see.
3. Terminate HTTPS at a reverse proxy on the host. Forward the public hostname
   and requests at the site root to `http://127.0.0.1:8080`, including the
   [sign-in and application paths](../README.md#reference). Keep MCP separate.
4. Set the following in the same shell as your installation settings. Replace
   the URLs, hostname, client ID and group with your provider's values.

```bash
export IOU_LEDGER_PUBLIC_URL=https://iou.example.com
export IOU_LEDGER_ALLOWED_HOSTS=127.0.0.1,localhost,iou.example.com
export IOU_LEDGER_OIDC_ISSUER=https://id.example.com
export IOU_LEDGER_OIDC_CLIENT_ID=iou-ledger
export IOU_LEDGER_OIDC_REQUIRED_GROUP=iou-users
```

For Compose, run `docker compose up -d --wait` again with these settings.
Keep them in your deployment environment for future recreations. From source,
run `uv run --locked iou-ledger serve-web`. To run both from source, set
`IOU_LEDGER_AUTH_MODE=standalone` and use `uv run --locked iou-ledger serve`
instead of starting the individual servers.

Visit your public URL and sign in as Alice. Open **Weekend trip** and select
**Add entry**. If the web root returns 401 and the login path returns 404,
check that the running service received the OIDC settings. If you can sign in
but see no group, compare the token's `person_id` with the roster. Group
ownership alone does not grant [server administration](PERMISSIONS.md).

## Accounting exports

Under the data directory, a ledger with the example roster writes these files
after an entry is recorded.

| Path | Contents |
| --- | --- |
| `exports/demo-group/alice.json` | Alice's share of the group ledger (`iou-export/1`) |
| `exports/demo-group/latest.json` | The configured export owner's view, here Alice |
| `people/alice.json` | Alice's personal snapshot across eligible direct memberships (`iou-person/1`) |

Read amounts using the accompanying minor-unit precision. For example,
`2000` in EUR means €20.00. Give each consumer read-only access to just its
own files. Exports omit entry text and document links, but include financial
data and identifiers. CSV statements can contain user-entered text.

Back up the data directory separately. To take a consistent file copy, stop
all writers first and include the SQLite database and its sidecar files.
An accounting snapshot cannot restore the full ledger or change history.
