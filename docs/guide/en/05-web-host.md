# Web host

`guanlan web` is an **optional add-on layer after the MVP**: it puts the CLI commands in a browser. Without installing or starting it, everything still runs from the CLI; markdown remains the sole source of truth, and the Web is just another entry point for ingest/Q&A and a read-only browser for the wiki.

> Prerequisite: `pip install 'guanlan-wiki[web]'` (pulls in fastapi / uvicorn / markdown / python-multipart / anyio). Without it, `guanlan web` degrades gracefully with an install hint (exit code `1`).

## Start

```bash
guanlan -C my-wiki web                          # default 127.0.0.1:8765, opens a browser
guanlan -C my-wiki web --port 9000 --no-browser # different port / no browser
```

| Arg | Default | Meaning |
|---|---|---|
| `--port` | `8765` | Listen port (**127.0.0.1 only**) |
| `--no-browser` | — | Don't auto-open a browser on start |
| `--model` | — | Override the Agentao model (passed to write jobs and sessions) |
| `--reader` | off | Read-only multi-conversation deployment (see below) |
| `--agent-log` / `--no-agent-log` | on for non-reader / off for reader | Whether to write session agent logs to `<kb>/agentao.log` |
| `--max-conversations` | `100` | In-memory conversation hard cap (must be ≥ 1) |
| `--no-session-persist` | off (persists by default) | Don't persist read-only chat sessions to `<kb>/.agentao/sessions/`; off ⇒ memory-only (privacy/ephemeral) |
| `--mode` | `read-only` | Opening posture for new sessions; `workspace-write` lets the Agent write `wiki`/`workspace` from the start, switchable in-browser via `/mode` |
| `--confirm` | `ask` | Under workspace-write, whether ASK operations (operator/piped shell, confirmation-required tools) are **confirmed by a human**; `auto` keeps silent auto-approve (see "Tool confirmation") |
| `--confirm-timeout` | `120` | Seconds to wait for the user's confirm/answer; no answer ⇒ **deny by default** |
| `--goal` | `on` | Switch for `/goal` long-task auto-continuation (P4.16); `off` removes the entry, always off under `--reader` |
| `--background-agents [N]` | off | Turn on background sub-agents (P4.37): sub-agents launched in one turn run at the same time, at most N at once (4 when the flag has no value). Each turn waits for all of them to end before it finishes and under workspace-write holds the KB write lock the whole time, so other conversations and background tasks wait; not allowed with `--reader` |
| `--profile PATH` / `--no-profile` | uses `~/.guanlan/USER.md` if present | Attach an asker profile from outside the KB (≤1500 chars) to chat sessions, or none (see "Asker profile"); not allowed with `--reader` |

## What it does

- **Browse the wiki**, click `[[wikilink]]` to navigate
- **Checkup** (top bar "Checkup", P4.34): runs check·health·lint in one go and groups the results as "must fix / suggested / status / structure hints", each group with its fix entry (heal, ingest, audit, index repair, dead-source fix, open graph). The "status" group lists quick-captured pages still to deepen, each with a "Deepen" button (a full ingest of that source). An optional deep check runs the quote check (`quotes`) in the background. The info area shows the trash size. Zero-LLM and read-only; every fix goes through a preview and then a background task
- **Graph panel** (top bar "Graph"): browse the wiki's link structure by community — community overview → click a community to expand it → click a page to open it; "View in graph" on a wiki page jumps to that page's one-hop neighborhood. Each view shows at most the 300 most-connected pages and says so when it cuts; isolated pages are only counted (they are in the `lint` orphan list). Read-only, never writes `graph/`, also available under `--reader`; the panel's "Static list" link opens the zero-JS `graph.html` from `guanlan graph` (P4.27)
- Top-bar "Ingest": pick a source from `raw/` and **trigger ingest** (lists not-yet-ingested sources by default; ingested ones can be re-run; single worker, serialized, polled). Unlike "One-click import" under "Import", it parses no originals and only takes `.md` already in `raw/`
- **Read-only multi-turn chat** with the agent (token-streamed); a read-only session can read only `wiki/`, `raw/`, `AGENTAO.md`, `SCHEMA.md`, the upload folder `workspace/uploads/` and the skills needed for Q&A, not the rest of `workspace/`, `.env` or files outside the KB
  - The upload folder is shared by all sessions: the agent can read a file no matter which session uploaded it. The agent in `--reader` deployments and IM cannot read the upload folder
  - `raw/` as a whole may be a link to storage outside the KB; links **inside** `raw/` that point outside the KB are not readable in read-only sessions
- **Asker profile** (P5.5.2): when `~/.guanlan/USER.md` exists (or `--profile` is given at start), each new session puts it into the system prompt so answers adjust angle, depth and terms; the session shows a portrait marker; click it or use `/profile off` to turn the profile off for that session (click again or `/profile on` to turn it back on), and `/profile` shows it. The profile is sent to the model provider and logged in plain text to `agentao.log`. Backfill, ingest jobs and `--reader` never carry it
- **Full-text search** (`/api/search`), debounced recall from the input box
- **Feed** (top bar "Feed"): paste a piece of material into `raw/` (`POST /api/raw`)
- **Import** (top bar "Import"): click "Upload files…" to send PDF, DOCX and other originals to `workspace/uploads/` (multiple allowed; attaching files in the chat works too), then click "One-click import" on a file: parse · normalize · split → confirm → land in `raw/` → ingest one by one; it shares task manifests with the CLI `guanlan import`
  - **Quick capture** (P5.6): tick "Quick capture" at confirmation to write only each part's summary page; the time estimate on the card switches when you tick it. The mode is stored in the task and kept on resume. Directory batch tasks are confirmed in the terminal only (`guanlan import <dir> --flash`)
  - **Download from URL** (P4.31): paste one URL into "Download from URL…" to fetch a PDF, web page, Word / PowerPoint / Excel file, image or Markdown file into `workspace/uploads/`. The file is marked 🔗; after import, `origin` records the URL plus the fetch date `fetched`. Same names are never overwritten (a number is added). Tick "Start one-click import when the download finishes" to chain the import (it still stops for confirmation before writing `raw/`). Other formats (EPUB, CSV, legacy Office…) must be downloaded locally and uploaded. Pages that need a login, a browser check (e.g. Zhihu columns) or JavaScript rendering cannot be fetched — you get “the site refused automated download”; open the page in your browser, save it as a web page or print it to PDF, then use “Upload files…”. If `AGENTAO_WEB_FETCH_FALLBACK` is set for agentao (in `<kb>/.env`), a 403 is retried once that way: `playwright` renders the page in a local headless browser (needs `pip install 'agentao[playwright]'` and `playwright install chromium`), `jina` has the third-party r.jina.ai fetch it; on success the completion message and the `fetched_via` key in `raw/` say so
  - **Web-page main-content extraction**: web pages lose navigation, sidebars and footers first (trafilatura, installed with `[web]`), then pandoc converts them to Markdown; remote images become links and are not downloaded. If extraction lost content, cancel the task and use "Whole-page one-click import" on the same file. Extraction drops merged table cells, so import pages with such tables as whole pages
  - **Network and safety**: never to loopback or private addresses (checked on every redirect); set `AGENTAO_WEB_FETCH_ALLOW_CIDRS` in `<kb>/.env` (or a `.env` found walking up from the launch directory; comma-separated ranges, shared with agentao's `web_fetch`) to reach intranet documents. With a fake-ip proxy such as Clash / Surge every domain resolves into `198.18.0.0/15`, so add that range or nothing can be downloaded. For a proxy, set the standard `HTTPS_PROXY` / `HTTP_PROXY` / `NO_PROXY` (shared with agentao's `web_fetch`; the local address check still applies when proxying)
- **Backfill** (`query --backfill`): persist Q&A into the wiki (gated)
- **Remove a source** (P4.35): on a summary page, "Remove this source" in the page header → preview (what moves, which references are stripped, which pages will have dangling links) → confirm, and it runs as a background task with the same plan as CLI `remove`; a split part also offers "all parts of the original". Removed files go to the "Trash" tab of the task center, where they can be viewed, restored or purged (same as CLI [`guanlan trash`](04-maintenance.md#guanlan-trash))
- **Background task center** (top bar "Tasks", P4.33): after you submit Ingest, Backfill, Heal or Audit the dialog closes and the task runs in the background while you keep chatting. The number on the button = running + queued + needing attention; the drawer groups tasks into "Needs attention / In progress / Recently finished", and expanding one shows its log and receipt. One-click imports are listed too (click one to manage it in the Import panel). Records live in `workspace/jobs/` and survive a reload or restart; on restart, unfinished tasks are marked "Interrupted" and not-yet-started ones "Cancelled" — neither is re-run automatically. A writable session waiting for a background task to release the write lock says which task it is waiting for; pressing Stop then takes effect only once it gets the lock. Expanding a task shows its actions: a task that hasn't started (queued, or waiting for the write lock) can be cancelled; a finished one can be retried or have its record deleted; a running task can be stopped, and its current step is then rolled back from a pre-run snapshot, with any overwritten or removed file moved into `.trash/` first; a task interrupted by a restart offers "Roll back" or "Keep as is". When a CLI command is using the knowledge base, the task shows "Waiting for write lock" and who holds it, and starts by itself when the command ends (it waits up to 30 minutes). Submitting the same task again while it hasn't finished doesn't queue a second one. A "Trash" tab at the top of the drawer manages the recycle area (P4.36)
- **Semantic audit** (`audit`): re-review drifted sources whose `raw/` changed but wiki wasn't re-synthesized (top-bar "Audit" button: preview drifted-source groups → review in one click → poll the structured receipt; gated)
- **Slash commands + read-only introspection**: `/status` `/context` `/skills` `/tools` `/mode`, stop button
- **Writable work-session** `/mode workspace-write`: the Agent may write `workspace/` (`raw/` stays hard read-only), with a three-layer write guard + single-writer + undo
- **External MCP config diagnostics** (top-bar "MCP" button): see which external MCP servers this KB actually gets injected with, and run one explicit connection check (read-only; executes no external tool)
- **Bilingual UI**: a top-right 中文 ⇄ English toggle (pure-frontend i18n; only translates interface chrome — wiki content / agent answers / report bodies stay in their source language)

## Rich rendering (in-browser, pure frontend)

A few kinds of markup in wiki pages and chat answers render into rich output in the browser — **markdown stays the sole source of truth**; rendering is an overlay enhancement, and the CLI / plain-text fallback still shows honest source:

- **mermaid diagrams**: ` ```mermaid ` fenced blocks → flow / sequence / class / state diagrams (P4.13)
- **Math**: `$…$` / `$$…$$` / `\(…\)` / `\[…\]` → KaTeX typesetting (P4.14)
- **Chemistry**: mhchem `\ce{}` / `\pu{}`, **must be inside math delimiters** (e.g. `$\ce{2H2 + O2 -> 2H2O}$`); a bare `\ce{}` stays literal (P4.14)
- **Code highlighting**: language-fenced blocks like ` ```python ` → syntax highlighting (highlight.js common, ~36 languages; uncovered languages stay plain text) (P4.14)
- **Data charts**: ` ```flint ` fenced blocks ([flint](https://github.com/microsoft/flint-chart) chart-spec JSON) → bar / line / scatter / heatmap and 33 other chart types (P4.20)

**About data charts**: the data is **inlined whole** in that markdown block (the renderer accepts **only inline `data.values` and rejects `data.url`** — the browser never goes online to fetch data), so a chart is 100% reconstructible from that block alone, and `check`/`graph`/`search` keep working unchanged. It is a **snapshot of the moment the data was pulled** and never refreshes itself; to update it, ask again and produce a new block. Charts are **not interactive drill-downs** (read-only presentation, not a BI panel). The three failure states each mean something different: "data too large" → fewer rows, "data truncated" → fewer **categories**, "render failed" → fix the spec. To let the Agent actually write valid blocks, install the bundled `flint-chart-author` skill (see [CLI commands · install-skill](03-cli-commands.md)).

The renderers are all **vendored, bundled, non-CDN, offline-capable**, and **lazy-loaded** (pages without such content load nothing); any load/syntax failure **keeps the source** and never blanks the page. Security-wise: KaTeX `trust:false` (blocks `\href`/`\html*`), mermaid `securityLevel:'strict'`, highlight is fed escaped text, and flint goes through an entry allowlist + key-domain exit assertion + SVG rendering + a tooltip path that never touches HTML — **products are not assumed unconditionally trusted**; trust boundaries are in the per-phase design docs. CLI / MCP text channels do not render (they return literal source).

> **Copy raw Markdown**: each answer bubble has a clipboard icon in its bottom-right corner; clicking it copies that turn's **markdown source** (not the rendered text — formulas / code / `[[links]]` paste back verbatim) to the clipboard, with a brief "Copied" confirmation.

## Tool confirmation / human-in-the-loop (writable sessions, P4.15)

In a writable session (`workspace-write`), whenever the Agent wants to run an **operator/piped shell command** or a tool **marked "needs confirmation"** (what agentao decides is `ASK`), it is no longer silently approved — a confirmation request **pops in the browser**: the bubble **shows the full command verbatim** (displayed literally, never rendered or executed) and you click:

- **Allow** — approve this one tool only;
- **Auto-allow this session** — approve this one and stop asking for the rest of this session (reversible: click "Restore per-call confirm");
- **Deny** — this one doesn't run (the Agent gets a "tool denied" and continues this turn, rerouting on its own).

Not clicking ⇒ **deny by default** after `--confirm-timeout` (120s); hitting "Stop" or closing the tab (disconnect) also denies — so walking away never pins the write lock forever. The model can also **ask you a question** through the same channel (with options / free text); you fill in an answer that's sent back.

**Key boundary**: "Allow" **≠** "bypass the read-only wall". Confirmation only decides whether one ASK tool **runs**; it opens **no** new write path for the Agent — `raw/` and `AGENTAO.md` stay read-only via the deterministic write guards (layers ①②). Even after you allow a shell command, if it then tries to write `raw/` it is still refused. "Auto-allow this session" likewise only loosens "ask or not" — the **posture stays workspace-write and every write guard stays in place**; it is **not** CLI-style full-access.

For batch maintenance where you don't want per-call prompts: start with `--confirm auto` (equivalent to the old silent auto-approve), or click "Auto-allow this session" in the session.

## External MCP config diagnostics (top-bar "MCP" button, P4.19)

If you have MCP servers configured in `<kb>/.agentao/mcp.json` or `~/.agentao/mcp.json`, **those external tools are already being injected into every ingest / query / heal / audit / web chat** — that is agentao's default (with no `mcp_registry=` passed, it discovers from exactly those two files), and until now nothing in guanlan showed it. The "MCP" button adds that **visibility**:

- lists the external servers **this KB actually gets injected with**: name / scope (project ⇄ user) / transport / endpoint / whether `trust` is set;
- click "**Check connections**" to connect once, explicitly, and see which servers answer and what tools + annotations they report.

Three boundaries worth remembering:

- **When it applies**: the panel shows "the **parsed result of the config on disk right now**; a new web session — or the next CLI job — will use it. **An existing session only picks it up after you start a new one**." MCP is loaded once when a session is constructed, so editing `mcp.json` does **not** change the session you're currently in.
- **It is not a gate**: it reflects configuration and connectivity only; it does **not** certify that these servers are safe, read-only or trustworthy. This phase adds no admission / allow-list / policy and **changes no injection behavior**. The check itself only runs `initialize` + `tools/list` and **executes no tool**.
- **No automatic probing**: connecting really spawns stdio subprocesses / makes network requests, so it happens only when you click; only one check runs at a time (a concurrent click gets "a check is already running"). Tokens, `headers`, `env` and URL credentials are never exposed — in endpoints or in error text.

The connection check needs `pip install 'guanlan-wiki[mcp]'` (that extra carries the MCP client stack); without it **only the check button reports the missing dependency** — the config listing still works. Under `--reader` both endpoints are **not registered** and the button is hidden — not because of "KB writes", but because a connection check **has external side effects** (requests, subprocesses).

> Direction check: this diagnoses **other people's MCP servers being injected into guanlan**. The reverse — exposing guanlan's own wiki as a read-only MCP server to Claude Code / Codex / Cursor — is [`guanlan mcp`](06-mcp-host.md).

## Read/write split

- The only write job `ingest` (and heal/backfill/audit/raw-write) reuses the **P2 subprocess + single-writer gate** (one background worker, FIFO).
- All Q&A (one-shot + multi-turn) goes through a **read-only in-process embedded Agentao** (read-only by default, no gate, memory-only).

## Read-only multi-conversation deployment `--reader`

```bash
guanlan -C my-wiki web --reader
```

Opens the single-user host as a **read-only multi-user deployment**:

- **Registers no write routes** (raw/upload/ingest/heal/backfill/audit/workspace-delete/graph-rebuild/undo → 404/405)
- **Internally forces** `session_persist=False` + `mode=read-only` (zero-write for any caller)
- **Zero-byte KB writes by default** (persistence off, agent_log off)
- Conversation isolation rides the existing 122-bit capability UUID (`?c=<conversation_id>`): closing the enumeration endpoint makes others' ids undiscoverable (capability-URL model)
- Comes with reader-only idle reclaim (idle-TTL eviction of stale conversations); `--max-conversations` is tunable

## ⚠️ Security

**Single-user, local only.** Always `workers=1` + listens on `127.0.0.1` only. **Never expose the port to a network** — there is no account/auth; `--reader` isolation is only the capability-URL model (honest threat boundary in the design docs), not access control.

See: repo [`docs/P4-Web宿主.md`](../../P4-Web宿主.md) and the `P4.x` docs ([P4.1](../../P4.1-Web投喂.md) / [P4.5](../../P4.5-可写Web工作会话.md) / [P4.6](../../P4.6-Web上传与晋级.md) / [P4.9](../../P4.9-只读多会话.md) / [P4.13](../../P4.13-Web-mermaid渲染.md) / [P4.14](../../P4.14-Web数学化学代码渲染.md) / [P4.15](../../P4.15-Web工具确认.md) / [P4.19](../../P4.19-Web-MCP诊断.md) / [P4.20](../../P4.20-Web-flint图表渲染.md), etc.).
