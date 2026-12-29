# MCP host

`guanlan mcp` is an optional add-on layer: a **read-only MCP server** that exposes the wiki's search/read-page/graph/health/Q&A as tools to any MCP client (Claude Code / Codex / Cursor …). It is the P4 host layer's **second transport**, over two channels: **stdio** (default, launched by the caller as a subprocess) and **Streamable HTTP** (`--transport http`, cross-process / cross-machine).

> Prerequisite: `pip install 'guanlan-wiki[mcp]'` (pulls in the official `mcp` SDK + anyio; the uvicorn/starlette stack that HTTP needs ships with the SDK — no extra dependency). Without it, `guanlan mcp` degrades gracefully with an install hint (exit code `1`).

## Start (stdio, default)

You normally **don't run it by hand** — the calling Agent launches it as a subprocess. To verify manually:

```bash
guanlan -C my-wiki mcp                     # read-only MCP server over stdio (default)
guanlan -C my-wiki mcp --transport stdio   # equivalent explicit form
guanlan -C my-wiki mcp --model <id>        # override the model for the ask tool (ask only)
```

## Start (HTTP, cross-process / cross-machine)

`--transport http` starts the Streamable HTTP transport, binding `127.0.0.1:8766` by default, so MCP clients in **another process / on another machine** can connect:

```bash
# Same machine, cross-process (loopback, no token)
guanlan -C my-wiki mcp --transport http                 # binds 127.0.0.1:8766
guanlan -C my-wiki mcp --transport http --port 9000

# Cross-machine (non-loopback: token required + declare the external Host)
GUANLAN_MCP_TOKEN=<your-secret> \
guanlan -C my-wiki mcp --transport http \
  --host 0.0.0.0 --allowed-host kb.example.internal \
  --auth-token-env GUANLAN_MCP_TOKEN
```

| Arg | Default | Meaning |
|---|---|---|
| `--transport {stdio,http}` | `stdio` | Transport channel; omitting it means stdio, byte-for-byte the old behavior |
| `--host` | `127.0.0.1` | HTTP bind address; non-loopback **requires** `--auth-token-env` |
| `--port` | `8766` | HTTP port (offset from the Web host's 8765; must be 1–65535) |
| `--auth-token-env ENVVAR` | — | Read the bearer token from this env var (**never** CLI plaintext / on disk) |
| `--allowed-host HOST[:PORT]` | — | Extra allowed `Host` header (repeatable); a reverse-proxy's external domain must be added explicitly |
| `--allow-ask` | off | Over HTTP, explicitly expose the expensive `ask` tool (stdio always exposes it) |
| `--kb ID=DIR` | — | Mount several KBs (repeatable), see "One server, several knowledge bases" below |
| `--model` | — | Override the Agentao model for the `ask` tool (**`ask` only**) |

### HTTP safe defaults (the red lines to remember)

- **Binds only `127.0.0.1` by default**: same posture as the Web host — loopback is the trust boundary.
- **Non-loopback requires a token**: when `--host` is non-loopback (e.g. `0.0.0.0`), you **must** supply a bearer token via `--auth-token-env`, or it **refuses to start** — never expose an unauthenticated wiki on the network. The token is read only from the env var (blank / unset is rejected).
- **Wildcard binds must declare the external Host**: when binding `0.0.0.0`/`::`, you must name the domain / IP clients use via `--allowed-host`, otherwise DNS-rebinding protection rejects every remote request (this case refuses to start with a hint, rather than being silently unreachable).
- **`ask` is off the network by default**: over HTTP only the **seven zero-LLM tools** are exposed; `ask` spawns a paid LLM subprocess (a cost / DoS surface), so it takes an explicit `--allow-ask`.
- **`ask` reads only knowledge-base material**: its agent can read only `wiki/`, `raw/`, `AGENTAO.md`, `SCHEMA.md` and the skills needed for Q&A — not `.env`, logs, `workspace/` or files outside the KB, and it does not follow links inside `raw/` that point outside the KB (`raw/` as a whole may still be a link to outside storage). The same applies over stdio and HTTP. The limit **does not cover external MCP servers**: read-only tools of a server with `"trust": true` in the Agentao config (`~/.agentao/mcp.json` or `<kb>/.agentao/mcp.json`) still run. Before you expose `ask`, make sure none of them can read local files.
- **`ask` can activate other skills on the machine**, including those in `~/.agentao/skills/` that have nothing to do with the KB. A caller may get the model to repeat the `SKILL.md` text of such a skill (other files in the skill folder stay unreadable). On a machine that exposes `ask`, keep private content out of skill text, or run the service under a separate system account.
- **Stateless**: HTTP runs in stateless mode (no `Mcp-Session-Id`, no event replay).
- **TLS is external**: the server itself only speaks plaintext HTTP; for cross-machine encryption put a reverse proxy (caddy/nginx) or SSH tunnel in front to terminate TLS and forward to `127.0.0.1:8766`.

### Health check and logs

> To run it as a Linux service, with backup and restore, see [Linux deployment](09-linux-deployment.md).

`GET /healthz` is for monitors and load balancers, and needs **no token**:

| Situation | Response |
|---|---|
| Every KB is readable | `200 ok` |
| Any KB is unreadable, or the check takes over 5 seconds | `503 unavailable` |
| `Host` / `Origin` not in the allowlist | `421` / `403`, same as `/mcp` |

- This is a **readiness** check, not a liveness check: with several KBs, one bad KB makes the whole service report 503 although the others still answer. Don't restart automatically on it; a restart can't fix an unreadable directory.
- The response doesn't say which KB failed; the log does. Only `GET /healthz` skips the token.
- It only checks that the directories are readable, not that the model works.

The HTTP server logs to **stderr**, one line per event (under systemd: `journalctl -u <service>`). Messages are in Chinese; the `key=value` fields are stable:

```
2026-12-28 10:00:00 INFO MCP 服务已启动 http://127.0.0.1:8766/mcp 知识库 2 个
2026-12-28 10:03:12 WARNING 单库失败 tool=search kb=standards kind=kb_unavailable ms=1
2026-12-28 10:05:40 WARNING 工具失败 tool=ask kb=policies kind=agent_failed detail=runtime_error ms=8123
```

| `kind` | Meaning |
|---|---|
| `bad_request` | The caller passed a wrong argument, KB id or page name (INFO; all others are WARNING) |
| `kb_unavailable` | The KB directory can't be read |
| `agent_failed` | `ask` got no answer; `detail=agentao_not_found` means `agentao` is not on the service's `PATH` |
| `timeout` | This KB exceeded the time limit in a cross-KB `ask` |
| `merge_failed` | Merging a cross-KB `ask` failed; answers were returned per KB |
| `all_failed` | Every selected KB failed (each also has its own line) |
| `internal` | Unexpected exception; `detail` is its class name |

When only some KBs fail the call still succeeds, but each failed KB is logged. Questions, raw error text and tokens are **never** logged here. Details of `ask` are in `<kb>/agentao.log` (or `~/.agentao/agentao.log` when the KB is read-only); that file holds full questions and answers, so restrict access to it.

## One server, several knowledge bases

Use the repeatable `--kb ID=DIR` instead of `-C` (they can't be combined). It works over stdio and HTTP:

```bash
guanlan mcp --transport http --kb policy=/srv/kb/a --kb standards=/srv/kb/b
```

The ID is the `kb_id` in the interface. It may contain letters (Chinese included), digits, `_`, `-` and `.`. If a directory moves, change the path and keep the ID. Each knowledge base still keeps its own `raw/`, `wiki/` and graph in its own directory.

| Tool | Arguments with several KBs | Extra fields returned |
|---|---|---|
| `list_kbs` | none | `kbs`: `kb_id` and `name` (directory name) for each |
| `search` | `kb_ids`: which to search, all if omitted; `limit` is **per KB** | `kb_id` on each hit; `failed`: KBs that couldn't be searched, with `kb_id` and `error` |
| `read_page` / `list_pages` / `graph` / `health` / `lint` | `kb_id`: exactly one, required | none |
| `ask` | `kb_ids`: required, one or more | `failed`: KBs that couldn't answer, as in `search` |

- A missing or unknown ID is an error that lists the available ones. With a single KB you can omit it everywhere.
- Hits are **grouped by KB, not interleaved**: scores from two KBs aren't comparable. `pages_searched` and `matched` are totals.
- If one KB can't be read, the others still return and the reason goes in `failed`. It is an error only when every selected KB fails.
- **No per-KB permissions**: one token can query every KB on the server. Run separate servers if you need isolation.

A full exchange (list, search, read), showing `arguments` and results:

```jsonc
// tools/call list_kbs {}
{ "kbs": [ { "kb_id": "policy", "name": "a" }, { "kb_id": "standards", "name": "b" } ] }

// tools/call search { "query": "管理办法", "kb_ids": ["policy", "standards"], "limit": 5 }
{ "ok": true, "query": "管理办法", "pages_searched": 2, "matched": 2,
  "results": [
    { "kb_id": "policy", "page": "wiki/sources/管理办法.md", "title": "管理办法", "type": "source", "score": 1.57, "snippet": "…", "citation": { … } },
    { "kb_id": "standards", "page": "wiki/sources/管理办法.md", "title": "管理办法", "type": "source", "score": 1.57, "snippet": "…", "citation": { … } } ],
  "failed": [] }

// tools/call read_page { "kb_id": "policy", "path": "wiki/sources/管理办法.md" }
{ "path": "wiki/sources/管理办法.md", "title": "管理办法", "content": "…", "citations": [] }

// If you want GuanLan to answer (HTTP needs --allow-ask): tools/call ask { "question": "…", "kb_ids": ["policy"] }
{ "answer": "… [[管理办法]] …", "citations": [ … ], "failed": [] }

// Across KBs: ask { "question": "…", "kb_ids": ["policy", "standards"] }
{ "answer": "… [[policy:管理办法]] … [[standards:管理办法]] …", "citations": [ … ], "failed": [] }
```

### Asking across knowledge bases

When `ask` gets several `kb_ids`, each KB answers in parallel (up to 4 at a time), then one more model call merges the answers:

- **Citations carry the KB ID**: `[[policy:管理办法]]`. Split it and call `read_page(kb_id="policy", name="管理办法")` to read that page. When you ask a single KB, citations stay `[[管理办法]]`.
- **Cost**: N KBs take N+1 model calls. If only one KB answers, there is no merge call.
- **A KB fails or times out**: each KB gets 300 seconds, counted from when it starts running. KBs that couldn't answer are listed in `failed` with the reason and named at the end of the answer. It is an error only when all of them fail.
- **Unreliable merges fall back to one section per KB**: if the merge fails, times out (also 300 seconds), or cites a page that isn't in the KB answers, you get the individual answers, with a note at the top saying they couldn't be merged. This check only confirms that the citations exist. It does not judge whether the merged wording is accurate.
- **Mind the model settings**: each KB answers with the model in its own `.env`; the merge uses the model of the first KB that answered, so **the other KBs' answers are sent to that model too**. If two KBs must not share a model service, don't put them in the same `ask`.

Give the MCP client a long enough call timeout, since several KBs plus the merge can take minutes. For something faster and cheaper, let the client combine `search` and `read_page` itself.

## Structured citations

To turn citations into clickable links, use these fields instead of parsing `[[…]]` yourself:

| Tool | Field | Content |
|---|---|---|
| `ask` | `citations` | Every citation in the answer |
| `search` | `citation` on each hit | The source document when the hit is a source page, otherwise `null` |
| `read_page` | `citations` | Filled only with `with_citations: true`: the page's source documents and the citations in its text that carry line numbers. It can be longer than the page itself |

```jsonc
{ "answer": "应每年检修([[标准甲|该标准]]:31)。",
  "citations": [
    { "ref": "[[标准甲|该标准]]:31", "kb_id": "标准",
      "page": "wiki/sources/标准甲.md", "title": "标准甲",
      "raw": "raw/std/标准甲.md", "raw_sha256": "…", "source_sha256": "…",
      "version_status": "verified",
      "line": 31, "line_end": null, "pdf_page": 5, "heading": "4.2 技术要求" } ],
  "failed": [] }
```

- **Make the link**: find the `ref` text in the answer and replace it. An answer can contain both `[[甲]]:31` and `[[甲]]`, so replace the longer one first.
- **Match the original file**: `source_sha256` is the SHA-256 of the uploaded original. Compare it with the hash of your own copy. `pdf_page` is the page number in the PDF.
- **Check `version_status` before jumping to a position**: line, page and heading are given only for `verified` (the raw text matches the version the source page was built from). `drifted` means the raw text changed, `missing` means it is gone or unreadable, and `unknown` means no version was recorded. In those cases you can only open the page.
- Anything uncertain is `null`. Citations of entity and concept pages have no source document. `ask` answers mostly cite pages without line numbers.
- GuānLán does not build URLs and has no tool that reads `raw/`.

## Register in a client

**stdio** — register it as a stdio server:

```jsonc
{ "mcpServers": {
    "guanlan": { "command": "guanlan", "args": ["-C", "my-wiki", "mcp"] }
} }
```

**HTTP (same machine, no token):**

```jsonc
{ "mcpServers": {
    "guanlan-http": { "type": "streamable-http", "url": "http://127.0.0.1:8766/mcp" }
} }
```

**HTTP (cross-machine, via reverse proxy + token):**

```jsonc
{ "mcpServers": {
    "guanlan-remote": {
      "type": "streamable-http",
      "url": "https://kb.example.internal/mcp",
      "headers": { "Authorization": "Bearer ${GUANLAN_MCP_TOKEN}" }
} } }
```

On the server side, put caddy/nginx in front to terminate TLS and forward to `127.0.0.1:8766`. `--allowed-host kb.example.internal` **can't be omitted** — a reverse proxy typically passes through the original `Host: kb.example.internal`, and without it in the allowlist DNS-rebinding protection rejects the request.

## The read-only tools

| Tool | LLM? | Meaning |
|---|---|---|
| `list_kbs` | no | List the knowledge bases this server mounts (`kb_id`, name) |
| `search` | no | Full-page recall (reuses the `guanlan search` kernel); each hit carries its `kb_id` |
| `read_page` | no | Read a wiki page: by `path` (the `page` field from `search`, with path-traversal protection) or by `name` (page name, alias, or the text of a `[[link]]`, resolved like `check` does, so you can follow links without another `search`). Pass exactly one |
| `list_pages` | no | List content pages |
| `graph` | no | Graph (nodes/edges/communities/topology stats) |
| `health` | no | Health report; also carries `flash_pending`: quick-captured pages still to deepen (an empty list when there are none) |
| `lint` | no | Lint report |
| `ask` | **yes** | Ask the knowledge base (reuses the CLI-query read-only subprocess path) |

> **stdio exposes all eight**; **HTTP exposes only the seven zero-LLM tools by default** — `ask` appears only with `--allow-ask`. The zero-LLM tools reuse the same kernels as the Web read endpoints; `ask` runs the read-only subprocess (so the P4-8 embedding pitfalls don't apply).

## Skills (remote skills)

Besides the tools, `guanlan mcp` publishes one read-only skill through the MCP Skills extension (`io.modelcontextprotocol/skills`): `guanlan-query`. It hands the query workflow to the client's skill discovery: `search` first, then `read_page`, follow `[[links]]` with `read_page(name=…)`, answer only from the pages read and cite them, and say so when the knowledge base doesn't cover something. The user approves it before it activates. It is published over both stdio and HTTP, behind the same token gate; clients without the extension just see the tools. The skill is static and ships with each guanlan version. It covers querying only, **not** write workflows such as ingest or heal.

Here is a walkthrough with agentao 0.5.10 as the client. Install the client on its own; it doesn't need to share an environment with the knowledge base:

```bash
uv tool install 'agentao[cli]==0.5.10' --with 'mcp>=2,<3'
```

Ask for `mcp>=2` explicitly: agentao itself allows mcp 1.x, but Skills need mcp 2.x on the client. With 1.x, skills are silently turned off and only the tools remain.

Register the server in `~/.agentao/mcp.json` with `"skills": true` (only the literal `true` counts):

```jsonc
// stdio
{ "mcpServers": {
    "guanlan": { "command": "guanlan", "args": ["-C", "/path/to/kb", "mcp"],
                 "trust": true, "skills": true }
} }
```

```jsonc
// HTTP (export GUANLAN_MCP_TOKEN=... first and start the server with --auth-token-env GUANLAN_MCP_TOKEN)
{ "mcpServers": {
    "guanlan": { "url": "http://127.0.0.1:8766/mcp",
                 "headers": { "Authorization": "Bearer ${GUANLAN_MCP_TOKEN}" },
                 "trust": true, "skills": true }
} }
```

On loopback without a token, drop `headers` and add `"oauth": false` (agentao 0.5.10 defaults URL servers without an `Authorization` header to OAuth).

Then start **interactive** agentao in an **empty directory unrelated to the knowledge base** and ask a question about the knowledge base's subject:

```bash
mkdir -p /tmp/elsewhere && cd /tmp/elsewhere && agentao
```

When the model calls `activate_skill`, the terminal asks for consent (server, name, description, file count, size, manifest fingerprint). After you approve, it follows the skill: it calls `mcp_guanlan_search` / `mcp_guanlan_read_page` and cites the source pages. Two limits:

- **Use interactive `agentao`, not `agentao run`**: the unattended `agentao run` refuses the consent prompt for remote skills.
- **`"trust": true`**: agentao ignores the read-only annotations of servers that aren't trusted. Without it, read-only mode denies every tool and the default mode asks before each call. All of guanlan's tools carry `readOnlyHint`, so once the server is trusted they work in read-only mode without prompts.

## Design notes

- **Zero-write contract**: mirrors the `--reader` zero-byte KB-write posture — MCP **does not do convert** (writing `raw/` conflicts with the read-only posture).
- **No server-side session state**: MCP clients hold their own conversation, so the host needs no server-side session/conversation state (its biggest subtraction vs the Web host).
- **Opposite direction from DESIGN's "Tool injection"**: here GuānLán is the **MCP server** (exposing the wiki); DESIGN's tool injection is the reverse — **Agentao as MCP client** consuming external tools.
- **HTTP's network trust boundary ≠ the injection trust boundary**: `--auth-token-env`/`--allowed-host` govern "who may connect, on which address" — an orthogonal trust line from P4.11's prompt-injection defense; neither substitutes for the other.
- It is the **precursor to E2** ("remote / scoped MCP"); full OAuth / multi-tenant source-level scoping is left to E2.

See: repo [`docs/P4.10-MCP宿主.md`](../../P4.10-MCP宿主.md), [`docs/P4.17-MCP远程传输.md`](../../P4.17-MCP远程传输.md), [`docs/P4.24-MCP技能发布.md`](../../P4.24-MCP技能发布.md), [`docs/P4.39-结构化引用.md`](../../P4.39-结构化引用.md).
