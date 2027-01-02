# MCP server for AI clients

The engine can serve its read-only tools to an AI client over [MCP](https://modelcontextprotocol.io), at `/mcp` on the API port. The client finds sources, learns their columns, looks at sample rows, runs query views and reads hunts. Each call goes through the matching API route as the caller, with the same permissions. With [direct SQL](../data-plane/query-api.md#direct-sql) on, it can also run its own read-only SQL.

What a tool returns, event data included, goes to the client and the model behind it.

## Turn it on

It's off by default, and `/mcp` answers 404. Set this and restart the engine:

```sh
DFE_ENGINE_MCP_ENABLED=true
```

The address is the engine's own with `/mcp` and no trailing slash, such as `https://dfe.example.com/mcp`, or `http://localhost:8003/mcp` from `make dev`. A gateway in front has to route `/mcp` to the engine's API port.

The engine doesn't check the `Host`. dfe-infra's engine route matches one hostname, so a request for any other never reaches `/mcp` through it. A request with an `Origin` header, which a browser sends, gets 403.

## Make a key

Two credentials work, each as `Authorization: Bearer <credential>`: an API key, or the token `POST /api/v1/auth/login` returns, which lasts an hour by default. There's no browser sign-in (OAuth) from a client.

With the edge's [`jwtAuthn`](../auth-envoy-topology.md) on, neither works: the gateway takes only the identity provider's token, and the engine doesn't accept that at `/mcp`.

The key's group decides what the AI can read.

| For | Group's role | Key's `--org` | Tools it can use |
| --- | --- | --- | --- |
| One org | `org_viewer`, in the `<org>-viewers` group each org has | that org | `dfe_my_access`, sources, columns and query views |
| The whole deployment | `data_analyst_viewer` | your own org | all but `dfe_queries_sql` |
| Its own SQL | a role with `query:direct`, as [direct SQL](../data-plane/query-api.md#permission-group-and-tier) sets out | your own org | `dfe_queries_sql`, and what its other roles allow |

A new group or key needs a grant, which asks for your password. For the whole deployment:

```sh
dfe auth reauth --kind group --target ai-readers --query grant --output text
dfe auth groups create --name ai-readers --roles data_analyst_viewer --x-dfe-reauth <grant>

dfe auth reauth --kind api_key --target claude --query grant --output text
dfe auth api-keys create --name claude --groups ai-readers --org <your org> --x-dfe-reauth <grant>
```

For one org, skip the group and use `--groups <org>-viewers --org <org>`. `full_key` in the answer is the key, shown once. It lasts 90 days unless `--expires-at` or `auth.api_key_default_ttl_days` says otherwise.

## Connect a client

The Claude Code and Codex blocks read the key from `DFE_API_KEY` in the environment.

### Claude Code

```sh
claude mcp add --transport http dfe https://dfe.example.com/mcp --header 'Authorization: Bearer ${DFE_API_KEY}'
claude mcp list
```

Keep the single quotes, so that the variable's name is stored and not the key. The list shows `dfe` as connected.

### Codex

```sh
codex mcp add dfe --url https://dfe.example.com/mcp --bearer-token-env-var DFE_API_KEY
```

Or in `~/.codex/config.toml`:

```toml
[mcp_servers.dfe]
url = "https://dfe.example.com/mcp"
bearer_token_env_var = "DFE_API_KEY"
```

### Claude Desktop

A connector added in Claude Desktop reaches the engine over the public internet, not from your machine. For an engine reachable there, add the address under Settings > Connectors with the key sent as `Authorization: Bearer`.

For a private engine, [`mcp-remote`](https://www.npmjs.com/package/mcp-remote) calls from your machine. It's a third-party package that handles the key, and it needs Node.js. In Settings > Developer > Edit Config:

```json
{
  "mcpServers": {
    "dfe": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote",
        "https://dfe.example.com/mcp",
        "--no-oauth",
        "--header",
        "Authorization:${AUTH_HEADER}"
      ],
      "env": { "AUTH_HEADER": "Bearer <key>" }
    }
  }
}
```

Leave no space after `Authorization:`, which Claude Desktop mangles on Windows. Restart Claude Desktop after.

### Any other client

Choose the streamable HTTP transport, with the address and an `Authorization: Bearer <key>` header. To check both by hand:

```sh
curl -sS https://dfe.example.com/mcp \
  -H "Authorization: Bearer $DFE_API_KEY" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

## The tools

Every caller is listed every tool. A call needs the permission beside it. `dfe_queries_sql` is listed only while direct SQL is on.

| Tool | What it does | Permission |
| --- | --- | --- |
| `dfe_hunts_executions_list` | List one hunt's finished runs, newest first, with how much each detected. | `hunt:read` |
| `dfe_hunts_get` | Get one hunt: its schedule, source and target tables, customers and rules. | `hunt:read` |
| `dfe_hunts_list` | List the hunts: the scheduled detections, each with its rules and how it last ran. | `hunt:read` |
| `dfe_my_access` | Get who the caller is, its org, its roles and what those let it do. | any caller |
| `dfe_queries_sql` | Run the caller's own read-only SQL as its group's ClickHouse user. | `query:direct` |
| `dfe_queries_views` | List the query views: the saved, parameterized queries this deployment offers. | `query:read` |
| `dfe_queries_views_execute` | Run one query view and return its rows. It only reads. | `query:execute` |
| `dfe_queries_views_get` | Get one query view: its SQL, and each parameter's name, type and allowed values. | `query:read` |
| `dfe_schemas_vocabulary` | Get what a column's type, use case and attribute values mean, and every value each may take. | `schema:read` |
| `dfe_sources_columns_list` | List the columns of a source's table, each with its type, use case and description. | `source:read` |
| `dfe_sources_list` | List the sources: the kinds of data held, each with its own table of events. | `source:read` |
| `dfe_sources_sample_rows` | Return a few random rows of a source's real data, to see what its fields hold. | `schema:read` |

No tool changes anything. The engine refuses to start if an operation that writes is offered as one.

### How much a query returns

- A query view returns up to 1,000 rows, or `options.limit` up to 100,000. `query_views.default_limit` and `query_views.max_limit` set the two.
- A tool's answer over 1 MiB comes back as the error `answer_too_large`, which says to ask for less. `DFE_ENGINE_MCP_MAX_ANSWER_BYTES` sets the size, up to 16 MiB.
- `has_more` means the answer filled its limit. Send `next_offset` as `options.offset` for the next page.
- `dfe_queries_sql` takes a top-level `limit`, and its page from `LIMIT` and `OFFSET` in the SQL. Its group's tier sets its run time, memory and hourly quota.
- A view with its own `limit` parameter has no pages, so its `next_offset` is null. Narrow the time range, or raise `options.limit`.

### The query views a deployment starts with

| View | Who can run it |
| --- | --- |
| `dfe_v_analytics_event_counts` | a key whose `--org` is an org its group may read and has one tenant id. Send `time_from` and `time_to` in `options` |
| `dfe_v_overview_*` (six views), `dfe_v_system_health`, `dfe_v_system_table_sizes` | the `admin` role bound system-wide, as they read across orgs |

A [view of your own](../data-plane/query-api.md) that takes `org_id` runs for an org's key. An org with more than one tenant id can run neither.

## Errors

| You see | It means |
| --- | --- |
| 404 at `/mcp` | MCP is off, or the gateway doesn't route `/mcp` |
| 401 | The key is wrong, expired, disabled or deleted, the token has run out, or the session has ended. The answer's `detail` says when a key is expired or disabled |
| `401 org_disabled`, `401 org_unreadable` | The key's org is disabled, or its file doesn't load. A new key for that org fails too |
| `403 password_change_required` | The account is on an issued password. Change it, then sign in again |
| `403 recovery_session` | A break-glass or recovery session can't use MCP |
| `403 origin_not_allowed` | The request came from a web page |
| `403 forbidden` from a tool | The key's role lacks the tool's permission, or the view needs `admin` |
| `403 no_org` | The view reads one org and the key was made without `--org` |
| `403 org_not_granted` | The key's `--org` isn't an org its group may read, or the source belongs to another org |
| `404 not_found` | No source, hunt or view by that name, or a view this caller may not see |
| `409 several_tenant_ids` | The view reads one tenant id and the key's org has more than one. A retry gets the same answer |
| `label must be one path segment` | Send the view's name, such as `dfe_v_analytics_event_counts`, not its label |
| `500 query_error` | The query failed in ClickHouse, often for a parameter that wasn't sent. The engine's log has its reason |
| `503 reader_unprovisioned` | The engine hasn't set up its ClickHouse reader yet. Try again once it has |
