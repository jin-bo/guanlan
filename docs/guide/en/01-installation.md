# Installation

## Requirements

- **Python 3.10+**.
- Core commands (`init` / `check` / `health` / `lint` / `graph` / `reindex` / `search`) are **zero-LLM and run offline** — no model or network needed.
- `ingest` / `query` and Web chat require a **configured model** (via the Agentao runtime).
- `convert` is zero-LLM from GuānLán's side, but it **shells out** to the `pdf-to-markdown` skill's backends (MinerU / marker / pypdf); a real conversion needs at least one backend installed.

## Install the core package

```bash
pip install guanlan-wiki
```

> The PyPI name is `guanlan-wiki` (the bare `guanlan` is taken by an unrelated project); the **CLI and import name are still `guanlan`** after install.

Verify:

```bash
guanlan --version     # prints the current version (e.g. 0.1.9)
guanlan --help
```

### Install with uv

`uv tool` gives GuānLán its own environment and leaves your system Python alone:

```bash
uv tool install --with-executables-from agentao 'guanlan-wiki[web]'
```

Keep `--with-executables-from agentao`: `ingest` / `query` and others call the `agentao` command on `PATH` and can't find it otherwise. Don't install agentao separately; its version may be outside the range GuānLán supports.

> On Windows, see [Installing and using GuānLán on Windows](10-windows-installation.md).

## Configure a model

`ingest` / `query` / `heal` / `audit` and Web chat need a model; the other commands don't. Create a `.env` in the **KB root**:

```dotenv
LLM_PROVIDER=OPENAI
OPENAI_API_KEY=your-key
OPENAI_BASE_URL=https://api.openai.com/v1
OPENAI_MODEL=model-name
```

- The key, the URL and the model name are **all required**.
- For another provider, change `LLM_PROVIDER` and the variable prefix together, e.g. `LLM_PROVIDER=DEEPSEEK` with `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL`. The service must be OpenAI-compatible.
- With DeepSeek's official `DEEPSEEK_BASE_URL` (`https://api.deepseek.com`), the Agent can also search the web.
- **Lookup order**: existing environment variables → the KB's `.env` → `~/.env` in your home directory; the first one found wins. A `.env` in a folder above the KB is not read.
- The file must be UTF-8. It holds your key, so don't commit it to git or send it along with the KB ([`guanlan zip`](03-cli-commands.md#guanlan-zip) leaves it out).

Then try it:

```bash
guanlan -C my-wiki query "What is in this knowledge base?"
```

## Optional hosts (add-on layers, install on demand)

The core is the CLI; the Web, MCP and IM hosts are all **optional add-on layers** — every CLI command works without them.

### Web host

```bash
pip install 'guanlan-wiki[web]'
```

Pulls in `fastapi` / `uvicorn` / `markdown` / `python-multipart` / `anyio`. Enables `guanlan web` — see [Web host](05-web-host.md).

### MCP host

```bash
pip install 'guanlan-wiki[mcp]'
```

Pulls in the official `mcp` SDK (`mcp>=2,<3`) and `anyio`. Enables `guanlan mcp` — see [MCP host](06-mcp-host.md).

> SDK **1.x is no longer supported** (P4.18 cut over to v2 / protocol `2026-07-28`). If your environment still pins 1.x, `guanlan mcp` says so explicitly. MCP clients pinned to older revisions are unaffected — a v2 server still serves the handshake-era revisions.

### IM host

```bash
pip install 'guanlan-wiki[im-weixin]'   # personal WeChat
pip install 'guanlan-wiki[im-feishu]'   # Feishu / Lark
pip install 'guanlan-wiki[im]'          # both
```

**Splitting this into two extras is deliberate**: someone who only uses WeChat should not have `lark-oapi` dragged in. The WeChat side pulls in `httpx` and `qrcode` (it draws the login QR code in your terminal); the Feishu side pulls in `lark-oapi>=1.6.8`. Enables `guanlan im` / `im-login` / `im-identify` — see [IM host](08-im-host.md).

> The Feishu floor of `1.6.8` is pinned hard: it is the first version whose long-connection client accepts `extra_ua_tags`, and **without that tag the server never pushes group @-mention events**. On an older version the adapter refuses to start and tells you to upgrade — better than connecting and silently receiving no group messages.

> Every extra **degrades gracefully**: without the dependency, `guanlan web` / `guanlan mcp` / `guanlan im` print a clear `pip install 'guanlan-wiki[...]'` hint instead of crashing. The IM probe checks **only the platform you asked for** — having `[im-weixin]` but not `lark-oapi` never blocks the WeChat route.

## Upgrade

```bash
uv tool upgrade guanlan-wiki          # installed with pip: pip install -U guanlan-wiki
guanlan install-skill --force
```

Don't skip the second command: on first use GuānLán copies its maintenance skills to `~/.agentao/skills/`, and upgrading doesn't update that copy. Skills you edited are backed up to `~/.guanlan/skill-backups/` first.

When upgrading from v0.1.47 or earlier, also check:

- **`AGENTAO.md` in older KBs**: if its memory section (「记忆」) still asks for `save_memory`, replace it with the same section from the [current template](../../../examples/AGENTAO.md). Upgrading doesn't change existing KB files.
- **Where `.env` is**: one in a folder above the KB is no longer read. Move it to the KB root or `~/.env`.

## Develop from source

The repo uses [`uv`](https://github.com/astral-sh/uv) for dependencies:

```bash
git clone <repo-url>
cd guanlan
uv run guanlan --help     # run the CLI in the project env
uv run pytest             # run tests
```

In dev mode the **repo root itself is a sample wiki**, and the maintenance engine `skills/guanlan-wiki/` is found via Agentao's repo-root skill discovery (`<working-dir>/skills/`) with **no install**. See "Two run modes" in the repo's [`CLAUDE.md`](../../../CLAUDE.md).

## Next

Once installed, see [Quickstart](02-quickstart.md) to build a knowledge base in a handful of commands.
