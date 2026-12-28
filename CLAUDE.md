# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

观澜 (GuānLán) is an implementation of the [Karpathy LLM Wiki pattern](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f): an Agent incrementally builds and maintains a structured, cross-linked markdown knowledge wiki instead of doing fresh RAG retrieval on every query. The full design (in Chinese) is the authoritative spec — read [`docs/DESIGN.md`](docs/DESIGN.md) before any non-trivial change.

**Current status:** released through v0.1.50; the roadmap is implemented — P2 minimal closed loop, P3 health/graph family, P4 optional host layer (Web + MCP + IM), P5 retrieval + multi-format ingest, and every half-phase P2.1–P5.5. P4.33 (Web background task center, `docs/P4.33-Web后台任务.md`) is complete: T1, and T2 parts 1–3 — running-task cancel with rollback, interrupted-task rollback/keep (preimages live outside the KB under `~/.guanlan/jobs/`), and §4.6 leftover-process write block (each Agentao child's process group is recorded in the task envelope through `stopscope.SpawnHook`; a group that outlives its main process, or one found alive at Web startup, blocks every write in that Web process until the user rechecks or confirms). P4.30.3 standard-KB maintenance (`docs/P4.30.3-标准库维护.md`) has phase 1 implemented (`guanlan repair links` for `[[GA/T 122]]`-style links, the `check` wording, heal/lint skipping them); phase 2 too (`guanlan repair raw` rewrites citation line numbers after re-normalizing raw; `quotes` also matches a standard raw's `standard:` / `title` cover fields); phase 3 too (`guanlan stdcheck`: report-only structure checks of standard raw — chapter/clause numbering, 「式中」 symbol lines, formula images; one-click import records the counts in the task manifest). P5.6 flash ingest (`docs/P5.6-快速收录.md`) has phases 1–2 implemented (CLI `ingest --flash`, deepening, `health` pending list; `import --flash` with the mode fixed at confirm, Web one-click checkbox); phase 3 lists pending pages in the Web checkup with a per-page deepen button. Per-phase flags, behavior, and red lines live in the `docs/P*.md` file for that phase, not here. P4.22's main path passed real-machine acceptance on 2026-08-17 (click → toast → the page comes back), but several items are still open — which WS frame type Feishu delivers card callbacks on (the code handles both, so the shim stays), the unauthorized-click and forwarded-card paths — so read `docs/P4.22-IM可点引用.md` §9 for what was actually observed before claiming any individual item is verified. P4.23 moved the runtime to agentao 0.5.3; the floor is now `agentao[cli]>=0.6.3,<0.7` (0.5.20 carries the compaction and token-estimate fixes that real GuanLan heal runs exposed; 0.5.21 stops `TAVILY_API_KEY`/`JINA_API_KEY` reaching the agent's shell/MCP/hook children; 0.5.22 adds the `deepseek` `web_fetch` fallback, which URL import follows like `jina` — P4.31 decision 14; 0.5.23 lets a cancel interrupt a model request stuck on the network, so Web stop / task cancel / SIGTERM no longer wait for the request timeout; 0.5.24 fails a turn whose response ends with `finish_reason: "error"` instead of taking the fragment as the answer; 0.5.27 adds the project trust gate — a project's `.env`, `skills/` and `.agentao/mcp.json` load only when the project is trusted, and `.env` is no longer searched upward. GuanLan treats the KB named by `-C` as trusted for that run with the KB directory itself as the project root, never writing the trust record: every agentao entry point goes through `guanlan/kbtrust.py`; 0.6.0 moved long-term memory to Markdown files under `~/.agentao/memory/`, on by default and writable by the model outside the KB — GuanLan turns it off everywhere: `--no-memory` (new in 0.6.1) on every `agentao run`, `memory_dir=None` for Web/IM sessions; personalization goes only through the P5.5 profile; 0.6.2 adds the public `get_context_usage()`, which Web `/context` and `/status` read; 0.6.3 sends every `system` message after the first as `user` on the OpenAI-compatible wire, so a session no longer fails after compaction on servers that accept `system` only at the start — #293). Since 0.5.10, a confirmation where `agentao.transport.gate_note()` is set (remote MCP skill consent) must be asked every time, never auto-allowed, and must not flip `confirm_mode` — `Conversation._confirm_tool_cb` / `resolve_confirm` enforce it, and IM (`confirm_ui=False`) denies at once (`docs/P4.24-MCP技能发布.md` appendix B). Before touching the embedded path, know that **`arun` returning normally means neither "the model answered" nor "the turn wasn't stopped"**: agentao returns LLM errors, empty/truncated output *and user stops* (`[Cancelled: …]`) as ordinary strings. `Conversation.turn()` tells them apart via `agent.last_turn` — an incomplete turn stays a structured return, a cancelled one is re-raised as `AgentCancelledError`. Rationale in `docs/P4.23-Agentao0.5.3接入.md`.

CLAUDE.md does **not** restate phase history or per-decision detail — authoritative sources:
- Per-version change detail → [`CHANGELOG.md`](CHANGELOG.md)
- Milestone table → [`docs/DESIGN.md`](docs/DESIGN.md) §7
- Single-phase design/decisions → `docs/P*.md` (one file per phase)

When adding features, match the phase boundaries in DESIGN §4.4 / §7 and preserve the Invariants below.

## Commands

```bash
uv run guanlan init /tmp/demo            # scaffold a knowledge base (deterministic, zero-LLM)
uv run guanlan -C /tmp/demo check        # deterministic validation (frontmatter / broken links / sources)
uv run guanlan -C /tmp/demo ingest --flash raw/x.md  # P5.6: quick capture — the Agent writes only a staged candidate source page; the wrapper validates, commits it, registers index/log (marks `ingest_depth: flash`; a later plain `ingest` deepens it)
uv run guanlan -C /tmp/demo health       # P3: stub pages + index↔disk sync (advisory; --strict → exit 6)
uv run guanlan -C /tmp/demo lint         # P3: orphans / broken links / missing entities (advisory)
uv run guanlan -C /tmp/demo quotes       # P3.14: are quoted passages verbatim in the cited raw? (zero-LLM, read-only; --page / --json / --strict counts only altered ∧ no OCR hint ∧ not label-like)
uv run guanlan -C /tmp/demo conflicts    # open conflicts across the KB: reads the `## ⚠️ 资料冲突与待核` sections, only the conventions format; malformed entries are counted, never dropped (zero-LLM, read-only; --json). Also in the Web checkup (status group)
uv run guanlan -C /tmp/demo graph        # P3: write graph/graph.json + graph.html (--json-only skips html)
uv run guanlan -C /tmp/demo reindex      # P3.4: register disk pages missing from index.md (zero-LLM; --dry-run / --prune / --sort = sections in template order, entries in natural order)
uv run guanlan -C /tmp/demo repair links # P4.30.3: fix broken standard-number links like [[GA/T 122]] (the "/" makes them resolve to "t 122") → [[source page|GA/T 122]] or plain text (zero-LLM; previews by default, --yes to write; --all-std also fixes slash-less ones like [[GA-T 5001]] / [[GB 7001]] / ISO; in table rows it writes [[page\|text]], which split_wikilink reads as an alias)
uv run guanlan -C /tmp/demo repair raw --from <新raw树>  # P4.30.3: swap in re-normalized raw files and rewrite wiki citation line numbers ([[src]]:N, raw/x.md:N, raw/…:N, bare :N, range ends) + restamp raw_digest on undrifted source pages; after writing, check/health/drift getting worse → roll back, quotes getting worse → roll back unless --accept-quotes (zero-LLM; previews by default, --yes to write; preimage under ~/.guanlan/jobs/)
uv run guanlan -C /tmp/demo stdcheck     # P4.30.3 phase 3: structure checks of standard raw — chapter numbering gaps, clause prefix vs chapter, lost numbers, 「式中」 lines missing their symbol, formula images (zero-LLM, read-only, report-only; split parts joined by split.parent; --json)
uv run guanlan -C /tmp/demo search 关键词 # P5.0: BM25 + CJK 2-gram whole-page recall, top-N (zero-LLM; --limit / --json)
# (P4.22 adds no CLI subcommand — `/page <name>` is an in-chat slash command of the IM host, zero-LLM,
#  resolving through the same P3.8 owner index as check/graph; on Feishu the `[[links]]` in an answer also
#  come back as tappable card buttons whose taps are normalized into synthesized inbound messages.)
uv run guanlan -C /tmp/demo remove <slug> # P3.9: retract a source → .trash/ + strip refs + fix index (zero-LLM; previews by default, --yes to write)
uv run guanlan -C /tmp/demo trash list   # P4.36: browse .trash/ (zero-LLM; show <entry> / restore <entry> [--yes] / purge <entry> [--yes] — restore and purge need an exclusive KB lock; purge refuses protected entries)
uv run guanlan -C /tmp/demo gc          # reclaim workspace/: parsed/ outputs of done import tasks + leftover flash/ candidates; never uploads/ or unfinished tasks; refuses parsed/ if a task manifest is unreadable (zero-LLM; previews by default, --yes to delete under the KB lock)
uv run guanlan -C /tmp/demo zip --dry-run  # P3.12: pack the KB into a shareable zip — allowlist AGENTAO.md/SCHEMA.md/wiki/raw/skills (graph opt-in); never .env/logs/.agentao/workspace/.trash/hidden files (zero-LLM; -o / --no-raw / --no-skills / --with-graph)
uv run guanlan -C /tmp/demo heal --dry-run   # P3.2: materialize high-frequency missing entities (LLM via the P2 write gate; --dry-run = zero-LLM worklist)
uv run guanlan -C /tmp/demo audit --dry-run  # P3.7: semantic audit of drifted sources (LLM via the P2 write gate; --dry-run = zero-LLM)
uv run guanlan -C /tmp/demo convert 报告.pdf  # P5.2: multi-format → raw/<slug>.md via pdf-to-markdown skill (zero-LLM host write; --dry-run / --overwrite / --ingest / --backend)
uv run guanlan -C /tmp/demo import 书.pdf    # P4.30 (P4.32: a directory = one batch task, confirmed once): one-click import — parse → normalize → split → confirm → land raw/ → serial ingest (task manifest in workspace/tasks/; --dry-run / --yes / --overwrite / --resume / --status / --cancel / --json / --flash (P5.6: quick-capture every part, mode fixed at confirm); when the book has a TOC, heading levels follow it, and the TOC is reviewed once by the model via a read-only Agentao run — --dry-run included — unless --no-toc-review; P4.40: --task-id names the task for query/resume/cancel, same id again = replay only; the --json receipt and error codes are a public contract, derived in importreceipt.py)
uv run guanlan -C /tmp/demo web --no-browser   # P4: optional local Web host (needs guanlan-wiki[web]; 127.0.0.1 only)
uv run guanlan -C /tmp/demo mcp          # P4.10/P4.17: optional read-only MCP server (stdio; --transport http for Streamable HTTP) (needs guanlan-wiki[mcp])
uv run guanlan mcp --kb a=/tmp/kb1 --kb b=/tmp/kb2  # P4.38: one MCP server over several KBs (exclusive with -C); search or ask across them, read by kb_id
uv run guanlan -C /tmp/demo im --platform weixin --allow-user <id>   # P4.21: optional IM host (read-only, no listening port; needs guanlan-wiki[im-weixin] or [im-feishu])
#   └─ P4.21.1: --log-level {warning,info,debug} scopes to guanlan's own loggers only (cannot enable third-party SDK DEBUG, which would print message bodies)
uv run guanlan im-identify --platform feishu    # P4.21: zero-LLM, NEVER replies, time-boxed — prints the full inbound IDs you need for --allow-user
uv run guanlan im-login --platform weixin       # P4.21: WeChat QR login → ~/.guanlan/im/weixin/account.json
uv run guanlan install-skill             # copy the bundled skills (guanlan-wiki + the pdf-to-markdown / flint-chart-author aux pair) into ~/.agentao/skills/ (external-base mode)
uv run pytest                            # run all tests
uv run pytest tests/test_web.py          # P4 Web host tests (skipped if guanlan-wiki[web] absent)
uv run pytest tests/test_mcp.py          # P4.10 MCP host tests (skipped if guanlan-wiki[mcp] absent)
uv run pytest tests/test_mcp_multikb.py  # P4.38 several KBs in one MCP server (kb_id selection, grouped search, partial failure, cross-KB ask: citation check, fallback, timeout)
uv run pytest tests/test_mcp_ops.py       # #300 MCP health check (GET /healthz) and failure log (categories, partial failure, nothing sensitive, start line only after listening)
# tests/deploy/drill.sh                    # #300 Linux deployment drill: systemd, kill mid-import, backup, wipe, restore, resume; real agentao + fake model. Only on a disposable VM — runs in CI (.github/workflows/deploy-drill.yml)
# tests/deploy/windows.ps1 <wheel>        # Windows guide drill: install with uv, init, ingest, import, query, zip/unzip, Web, upgrade; real agentao + fake model. Only on a disposable machine — runs in CI under PowerShell 5.1 and 7 (.github/workflows/windows-drill.yml); keep the file UTF-8 with BOM
uv run pytest tests/test_citations.py  # P4.39 structured citations (ref parsing, version status, raw location, MCP fields; end-to-end: ref in the answer → original file hash → PDF page)
uv run pytest tests/test_web_tasks.py    # P4.33 background task center (TaskStore, /api/tasks, restart recovery, retention, cancel + rollback)
uv run pytest tests/test_pgroup.py tests/test_web_writeblock.py  # P4.33 §4.6 leftover Agent process groups (real `sleep` groups; POSIX only): probe, runtime spawn hook, startup probe, write block / recheck / release
uv run pytest tests/test_doctor.py        # P4.34 Web checkup aggregation (/api/doctor: grouping, broken-link dedup, counts; §6.1 quote deep check /api/doctor/quotes; §6.2 index fix = `reindex` task kind)
uv run pytest tests/test_trash.py tests/test_restore.py tests/test_web_trash.py  # P4.36 trash: scan / recognition / state / delete protection / strict lock; restore (eligibility, conflicts, resume); Web list, detail, purge, restore task
uv run pytest tests/test_web_remove.py tests/test_remove_batch.py  # P4.35 Web remove: preview / digest check / no-preimage `remove` task kind; batch removal of all split parts of one original
uv run pytest tests/test_web_profile.py  # P5.5.2 Web asker profile (source rules, per-session snapshot, /profile on|off, reader/IM never carry it)
uv run pytest tests/test_web_mcpdiag.py  # P4.19 Web MCP diagnostics (the reverse direction: external servers injected *into* this KB)
uv run --extra web python scripts/smoke_p420.py  # P4.20 flint chart rendering — real-browser smoke (Playwright; not in pytest)
uv run pytest tests/test_im.py           # P4.21 IM host core (FakeAdapter; zero network, zero SDK — never skipped)
uv run pytest tests/test_im_weixin.py    # P4.21 WeChat adapter (httpx.MockTransport)
uv run pytest tests/test_im_feishu.py    # P4.21 Feishu adapter (fake lark-oapi; the real-SDK `extra_ua_tags` probe skips only without the extra)
uv run pytest tests/test_conflicts.py    # conflict list (only the agreed format, malformed entries counted, overview scanned, checkup wiring)
uv run pytest tests/test_rawfix.py       # P4.30.3 rawfix: line map, citation forms (bare/plain/abbr/range), multi-raw disambiguation, digest restamp, preimage, rollback / --accept-quotes
uv run pytest tests/test_stdlink.py      # P4.30.3 standard-number links ([[GA/T 122]]): recognition, check wording, heal/lint skip, repair links plan/apply/rollback
uv run pytest tests/test_stdcheck.py     # P4.30.3 phase 3 stdcheck: each check + the false-positive guards seen on a real KB, split-part joining, CLI, one-click manifest record
uv run pytest tests/test_import_contract.py  # P4.40 import contract for external apps (--task-id, replay, receipt fields, error codes, duplicates)
uv run pytest tests/test_flash.py        # P5.6 flash ingest (staged candidate, stray-write restore, idempotent index/log, deepening, health pending list)
uv run pytest tests/test_convert.py      # P5.2 convert tests (mock skill backend; zero-LLM)
uv run pytest tests/test_agentao_contract.py  # P4.23 agentao seam contracts — the only tests on a *real* Agentao (offline: dead LLM endpoint); the rest fake the factory and can't see upstream behavior
uv run pytest tests/test_init.py::test_init_is_idempotent_and_non_destructive  # single test
```

(`ingest` / `query` / `heal` / `audit` and the Web host's chat drive Agentao + the skill and need a configured model; `init` / `check` / `health` / `lint` / `quotes` / `conflicts` / `stdcheck` / `graph` / `reindex` / `repair` / `search` / `remove` / `trash` / `gc` / `zip` are the zero-LLM ones runnable offline (`convert` is also zero-LLM from guanlan's side, but shells out to the `pdf-to-markdown` skill's external backends — MinerU/marker/pypdf — so a real conversion needs at least one installed). `guanlan web` needs the optional `web` extra: `pip install 'guanlan-wiki[web]'` (dev: `uv pip install -e '.[web]'`) — don't hand-pick the packages: the extra also carries `python-multipart`/`anyio`, without which the P4.6 upload endpoint makes FastAPI fail at startup. `guanlan mcp` needs the optional `mcp` extra: `pip install 'guanlan-wiki[mcp]'` (official SDK v2 only — see `guanlan/mcp/CLAUDE.md`). `guanlan im` needs a **per-platform** extra — `pip install 'guanlan-wiki[im-weixin]'` or `'[im-feishu]'` (`[im]` = both; see `guanlan/im/CLAUDE.md`).)

Python 3.10+ (`pyproject.toml`: `requires-python = ">=3.10"`), dependencies managed by `uv` (see `uv.lock`). The package depends on `agentao` (the governed Agent runtime executing the LLM-driven commands via subprocess, and — in P4 — embedded read-only for Web chat). The `web` extra (fastapi/uvicorn/markdown/python-multipart/anyio) and `mcp` extra are optional and not part of the core install.

## Architecture

The project deliberately separates three concerns. Internalize this split before editing — most design decisions follow from it.

1. **`guanlan/` — the thin CLI wrapper (this package).** It carries *no wiki-maintenance intelligence* — judgment about content lives in the skill and runs under Agentao. The wrapper owns exactly three kinds of code: deterministic zero-LLM operations (`init`/`check`/`health`/`lint`/`quotes`/`conflicts`/`stdcheck`/`graph`/`reindex`/`repair`/`search`/`remove`/`trash`/`zip`/`convert` — roughly one module per subcommand; `zip` lives in `zipkb.py`, `repair links` in `stdlink.py`, `repair raw` in `rawfix.py`), orchestration of Agentao + the skill for the LLM operations (`ingest`/`query`/`heal`/`audit`) with the deterministic write gate (`gate.py`) wrapped around every write run, and the optional hosts (`web/`, `mcp/`, `im/`). `cli.py` is argparse-only.

2. **`skills/guanlan-wiki/` — the maintenance engine.** This is where the actual wiki-maintenance workflows live (`SKILL.md` = shared rules plus the ingest/query workflows, which agentao (since 0.5.18) appends once to history as a `Skill loaded` user message when the skill is activated and then serves from the prompt cache — so a `SKILL.md` edit only takes effect after reactivation or in a new session, and host code reading `agent.messages` (e.g. Web session restore) must skip that message (`_message_text`); the rarer heal/audit workflows live in `references/heal.md` / `references/audit.md`, which their wrapper prompts tell the Agent to read first; `references/conventions.md` = default page/frontmatter/naming conventions — the deterministic checks live in the `guanlan/` package, not in skill scripts). The engine is shipped/installed *once* and is **not** copied into each knowledge base. It is intended to run under Agentao's skill discovery. Alongside it `skills/` also carries two **auxiliary** skills that are deliberately *not* part of the maintenance engine, because their subject matter is orthogonal to wiki conventions: `pdf-to-markdown` (P4.6, parse uploads into `workspace/parsed/`) and `flint-chart-author` (P4.20, turn structured data into a renderable ` ```flint ` chart-spec block). All three are enumerated in `guanlan/skill.py`'s `BUNDLED_SKILL_NAMES`; adding one costs a `force-include` line plus a tuple entry, and `tests/test_skill.py` covers it automatically.

3. **User knowledge base (generated by `guanlan init`).** Holds only data + per-base config: `AGENTAO.md` (Agent behavior hard-constraints + pointers), `SCHEMA.md` (this base's domain/page-types/custom rules), `raw/` (read-only sources), `wiki/` (Agent-owned generated layer: `index.md`, `log.md`, `overview.md`, plus `sources/ entities/ concepts/ syntheses/`).

### Two run modes (do not mix them)

- **Development = repo root *is* a sample wiki.** Set Agentao's `working_directory` to this repo root; `skills/guanlan-wiki/` then hits Agentao's repo-root discovery path (`<wd>/skills/`), so the engine is found with no install. Sample wiki data (`raw/`, `wiki/`, `graph/`, `kbs/`, `workspace/`, `.trash/`) and the dev-copied `AGENTAO.md`/`SCHEMA.md` are `.gitignore`d — they may contain machine-local paths and never get committed.
- **External real wiki = global install.** The skill is installed to `~/.agentao/skills/guanlan-wiki/` (cwd-independent), with the user's base as `working_directory`. There is intentionally no "discover repo skills/ from an external wiki" path.

### init template duality (`guanlan/init.py`)

`init` copies a template tree. `_templates_dir()` resolves two locations by priority: bundled `guanlan/_templates/` (installed wheel) → repo-root `examples/` (development). The wheel's `force-include` in `pyproject.toml` copies `examples/{AGENTAO.md,SCHEMA.md,wiki}` into `guanlan/_templates/` at build time — so **`examples/` is the single source of truth for init templates**; edit templates there, not in `_templates/`. `init` never overwrites existing files (idempotent) and substitutes a `__DATE__` token in `wiki/` seed files.

## Invariants that drive the design

These come up repeatedly in DESIGN and the skill; preserve them in any change:

- **Markdown is the only source of truth.** Any index / graph / cache is a derivative that must be idempotently rebuildable from markdown — it never becomes authoritative.
- **`raw/` is read-only and immutable.** In P2 this is enforced *deterministically by the wrapper* via a before/after snapshot (filename + size + mtime, SHA256 if needed) around the Agentao call — not by permission config, since a snapshot also catches shell `mv`/`rm`/`python` writes that bypass `write_file`.
- **Zero-LLM scripts vs. LLM-only workflows.** Deterministic work (frontmatter/wikilink/structure checks, graph building) is plain Python scripts with no LLM. LLM is used *only* for `ingest` and `query`, and always via the Agentao runtime — scripts must never carry their own LLM client or API keys.
- **`SCHEMA.md` / `AGENTAO.md` / `index.md` / `log.md` / `overview.md` are config, not content** — exclude them from index/graph/lint scans.
- **Data conventions** (frontmatter fields, page naming — source pages take the slug the wrapper's `raw_slug` derives from the raw filename, not kebab-case — `[[wikilink]]` resolution, `index.md`/`log.md` formats, the `## ⚠️ 资料冲突与待核` conflict / pending-verification marking format) are specified in `skills/guanlan-wiki/references/conventions.md` and DESIGN §4.5. A base's `SCHEMA.md` may override defaults.

## Conventions

The codebase (code comments, docstrings, design docs, user-facing CLI output) is written in **Chinese**. Match that when editing existing files. One deliberate exception: `skills/guanlan-wiki/references/heal.md` is written in English following ASD-STE100 (Simplified Technical English) rules — on a real KB this wording measurably raised verbatim-quote rates in heal-created pages (see CHANGELOG). Keep it in STE English when editing; it tells the Agent to write page content in Chinese.
