# Convert

`guanlan convert` fills a CLI gap: `ingest` accepts `.md` only, but many sources are PDF/DOCX/PPTX/XLSX/HTML/images. `convert` turns them — via the **`pdf-to-markdown` skill** (MinerU → marker → pypdf tiered fallback; `.docx` tries pandoc first) — into a `raw/<slug>.md` source, then the unchanged `.md` ingest takes over.

> It is **not a new main flow** and **not a replacement** for the Web upload → parse → review → promote path (which is stronger). It fills the CLI user's official "PDF/DOCX → raw → ingest" entry.

## Usage

```bash
guanlan -C my-wiki convert report.pdf                 # convert and land raw/report.md
guanlan -C my-wiki convert report.pdf --dry-run        # print to stdout only, zero raw/ write (review)
guanlan -C my-wiki convert report.pdf --ingest         # chain ingest after a successful convert
guanlan -C my-wiki convert report.pdf --name notes     # override the slug → raw/notes.md
guanlan -C my-wiki convert a.pdf --backend marker      # pick a backend
```

| Arg | Default | Meaning |
|---|---|---|
| `src` | — | The file to convert (PDF/DOCX/PPTX/XLSX/HTML/image…) |
| `--name` | source stem | Override the target slug |
| `--origin` | the pre-conversion `src` path | Explicit provenance (written as `origin`) |
| `--overwrite` | off | Explicitly overwrite an existing same-name `raw/` file (off by default) |
| `--dry-run` | off | Print the result to stdout only; zero `raw/` write |
| `--ingest` | off | Chain `ingest raw/<slug>.md` after a successful convert |
| `--backend` | `auto` | Conversion backend: `auto`/`pandoc`/`mineru`/`marker`/`python` (passed through to the skill's `convert.py`) |

## Behavior contract

- **Two-step by default, no auto-ingest**: `convert` only does "convert + land source" (deterministic host write to `raw/`, no Agentao, no gate, no snapshot, no `log.md`). Page building is a separate `guanlan ingest` (or chain with `--ingest`).
- **Script is zero-LLM**: GuānLán carries no LLM client/key, only shells out to the converter. Whether marker uses Gemini is the **user environment's** choice (no `--model`, no env scrub, no model pass-through).
- **Records which backend parsed it** (decision P5.2-13): landing a source adds a `parsed_by` frontmatter key holding the backend that **actually ran** (`pandoc` / `mineru` / `marker` / `python`; MinerU 4 adds the tier actually used, e.g. `mineru/standard` — see "Checking the tier actually used" below). `--backend auto` is a tiered fallback whose three tiers differ by an order of magnitude in quality, and since `raw/` is immutable and the wiki layer grows out of it, without this there is no field that can answer "which pages in this base were built on degraded text". It sits alongside `origin` (which file it came from) as provenance: one records where from, the other how. Only the final backend is recorded (not the fallback chain), and if no backend marker can be read the key is simply omitted. The Web "parse → promote" path records it too, and it survives promotion.
- **Images land with the source** (P5.2.1): images extracted by the converter land at `raw/images/<slug>/<slug>-N.ext`, and markdown image references are rewritten to the new relative paths so `raw/<slug>.md` is **self-consistent**. Three capacity gates: 20 MiB per image / 200 MiB cumulative / 500 images — exceeding any errors out (no silent image dropping). `--dry-run` writes zero images too.
- **No new runtime deps, no new extra**: reuses the skill's tiered backends; any one available is enough; if all are unavailable it degrades gracefully with an error (exit code `1`).

> A real conversion needs at least one backend installed (MinerU / marker / pypdf). MCP **does not do convert** (writing `raw/` conflicts with the read-only posture).

## Word documents (.docx) use pandoc

A `.docx` is structured XML and needs no layout analysis, so `--backend auto` **tries pandoc first** for it: Word heading styles become `#`/`##`/`###` (splitting cuts chapters at these headings), and tables, footnotes and images are kept. It takes seconds and needs no models. `parsed_by` records `pandoc`.

- Install pandoc yourself (`brew install pandoc` / `apt install pandoc`, or see [pandoc.org](https://pandoc.org/installing.html)); if it is missing or fails, conversion falls back to MinerU.
- Tables with merged cells stay HTML tables; images a browser cannot show (EMF/WMF and the like) become their alt text.
- Only `.docx` goes this way. Legacy `.doc`, `.pptx`, `.xlsx` and the rest still use MinerU.

## MinerU parse tiers

`convert`, `import` and the Web "Import" parse all run the same skill script, so this section applies to all three. The tier and hardware data come from the MinerU 4.0.12 package description (`mineru-4.0.12.dist-info/METADATA`), the 4.2.3 source (the managed-tier paragraph) and the official [Tiers and runtimes](https://opendatalab.github.io/MinerU/usage/tiers/) page; after a MinerU upgrade, the official docs win.

### How GuānLán relates to MinerU

- Installing GuānLán does **not** install MinerU. MinerU is an external CLI you install yourself (`uv tool install -U mineru`); with no `mineru` on `PATH`, `--backend auto` goes straight to marker, then pypdf.
- MinerU 4's own default install ships ONNX + llama.cpp, but **its local parse engine is off by default** (`parse_server.local.mode = disabled`). Then only `flash` runs locally: PDFs give their text layer only, and scanned pages give no text.
- `basic`/`standard`/`advanced` need the models downloaded and the managed engine turned on (below). GuānLán never downloads models or changes MinerU config for you.

### The four tiers

| Tier | Quality and speed | Use for |
|---|---|---|
| `flash` | Lowest quality, fastest; no models | Preview and indexing. Office/HTML/EPUB/CSV and other non-PDF formats always use it |
| `basic` | Basic quality, moderate speed | Local parsing on limited resources |
| `standard` | Standard high quality; about as fast as `basic` on suitable hardware | Default for normal reading and complex documents |
| `advanced` | Same as `standard` on ordinary documents, better on difficult ones; slowest | Difficult documents when a longer wait is acceptable |

With no `--tier`, MinerU picks `standard`, then `basic`; it never picks `advanced` on its own.

### Hardware and models

| Tier | Model engines | Model download | Min RAM | Accelerator |
|---|---|---|---|---|
| `basic` | ONNX | ~0.8 GB | 2 GB | None (CPU works) |
| `basic` | PyTorch | ~0.8 GB | 8 GB | GPU/MPS recommended |
| `standard`/`advanced` | ONNX + llama.cpp | ~2 GB | 8 GB | CPU works, Vulkan recommended |
| `standard`/`advanced` | PyTorch + llama.cpp | ~2 GB | 16 GB | GPU/MPS required, 8 GB+ VRAM |
| `standard`/`advanced` | PyTorch + vLLM/lmdeploy/mlx | ~3 GB | 16 GB | GPU/MPS required, 8 GB+ VRAM |

MinerU's recommended managed tier by hardware: macOS on Apple Silicon → `standard` (the default install already has PyTorch); macOS on Intel → `basic`; NVIDIA with 8 GB+ VRAM → `standard` with `mineru[full]`; NVIDIA with 4 GB+ VRAM → `basic` with `mineru[torch]`; Linux/Windows with a modern iGPU → `standard`; no accelerator → `basic`. Since MinerU 4.2 there are three managed tiers (`parse_server.local.managed_tier`): `basic`, `standard` and `advanced`, and a managed engine serves only request tiers up to its own: a `standard` engine serves `flash`/`basic`/`standard`; for `advanced`, set the managed tier to `advanced` (it reuses the `standard` models, so download with `--tier standard`). A `standard` setup asked for `--tier advanced` answers `quality_tier_unavailable` and fails (an explicit tier never falls back, see below). MinerU 4.0.x has only the `basic` and `standard` managed tiers, and a `standard` engine also serves `advanced`.

### Turning on the managed engine

```bash
mineru-kit models download --tier standard      # download the models first (basic or standard)
mineru-kit models verify --tier standard
mineru config set parse_server.local.managed_tier standard   # set the tier first (advanced for advanced, 4.2+)
mineru config set parse_server.local.mode managed            # then turn on managed mode
mineru server status --json                                  # parse only once the engine is healthy
```

Remote parsing (mineru.net) needs an explicit `--remote` and **uploads the file**; GuānLán's `convert`/`import`/Web parse never pass `--remote`.

### Using your own MinerU service

GuānLán and MinerU can run on different machines. The GuānLán machine still needs the `mineru` command (4.x), but no models:

```bash
mineru server start                                                       # config set talks to it; skip if already running
mineru config set parse_server.local.self_hosted_url http://<host>:<port>  # without /v1
mineru config set parse_server.local.self_hosted_api_key <key>             # skip if the service has no key
mineru config set parse_server.local.mode self_hosted                      # set last: it triggers a probe at once
mineru server status --json                                                # parse_server.local.healthy should be true
```

- This is MinerU's machine-wide configuration. It cannot go in a knowledge base's `.env` or differ per knowledge base.
- **If the service is unavailable, the conversion fails instead of falling back**: when a PDF or image cannot be parsed by your service (unreachable, wrong key, overloaded), the conversion stops with the reason and does not use `flash`, marker or pypdf. An unreachable service is retried for about a minute at most; a wrong key fails at once. In a directory import, one such failure keeps the whole batch out of `raw/`.
- When the mode is already `self_hosted`, changing only the URL or key does not trigger a probe; wait about a minute before you try again.
- To do without the service for a while, pass another backend such as `--backend marker` to `guanlan convert` / `guanlan import`, or change `parse_server.local.mode`.
- Office, HTML, CSV and similar formats are always parsed locally and never go through this service.

### Parse timeout

One MinerU parse waits 1800 s at most by default. For large files or a slow service, raise it in `<kb>/.env`, `~/.env` or the environment (the environment wins):

```bash
GUANLAN_MINERU_TIMEOUT=7200   # seconds, a positive integer
```

It applies to `convert`, `import` and Web parsing, and only to MinerU 4.x. After a timeout MinerU keeps parsing in the background; import the same file again later to use the cached result. This is separate from the engine startup wait (180 s) below.

### Startup wait and fallback

`mineru parse` needs a background server. When it is not running, the skill script runs `mineru server start`. After the server is up, the managed engine still has to load its models, and a parse submitted meanwhile gets `quality_tier_unavailable`. So the script waits for the engine before parsing:

- It polls `mineru server status --json` and reads `mode`, `healthy`, `starting`, `supported_tiers` and `error_code`/`error_msg` under `parse_server.local`.
- Engine healthy: logs `[mineru] engine ready: supported tiers=…` and parses at the requested tier.
- Local engine off (`mode=disabled`): no wait; the log says only flash can run.
- Timeout (180 s by default, skill script flag `--engine-wait`, `0` = don't wait) or a managed engine out of restart attempts: logs `[mineru] engine not ready (reason)`.
- With no tier given, an unavailable engine (other than your own service, see above) falls back to `flash` and logs `[mineru] fallback: retrying with --tier flash`; an explicit `basic`/`standard`/`advanced` never falls back and fails instead.
- If the server was already running but the engine is still loading, the script also waits once and retries.
- After upgrading MinerU from 4.0.x to 4.2+, a background server started before the upgrade is refused by the new CLI (error code `doclib_upgrade_required`; since 4.2 the server requires token authentication). The script does not restart it for you: it logs `[mineru] the running mineru server predates this CLI; restart it: mineru server stop && mineru server start` and fails the MinerU tier, so `auto` falls through to marker/pypdf, an order of magnitude lower in quality. When you see that line, restart the server and convert again. If the new CLI cannot stop the old server, stop it with the pre-upgrade CLI or end the process that the old version reports. This happens once per machine.

### Checking the tier actually used

- After a successful parse the script logs `[mineru] tier=<tier>`; it shows in the `import` task log and in the Web parse progress.
- The landed source records `parsed_by: mineru/<tier>`, e.g. `mineru/standard` or `mineru/flash`. Sources landed by older versions say just `mineru`. To find flash-parsed sources: `grep -l "parsed_by: mineru/flash" raw/*.md`.
- MinerU's own view: `mineru server status` (human) or `mineru server status --json` (machine).

### Office files that come back with page 1 only

The first time MinerU 4.0.12 parses an Office file it has not seen before, it returns page 1 only, although the page markers already say `page 1 of N`; a second parse of the same file is served from the cache and covers every page. MinerU 4.2 fixes this upstream (for non-PDF input it no longer filters the output by the page count estimated at scheduling time), but 4.0.x still has the problem, so the check below stays; on 4.2+ it never fires. For formats other than PDF the script compares the page markers: when pages are missing it logs `[mineru] output covers k of N pages; asking again` and parses once more; if the output is still incomplete, the MinerU tier fails rather than returning half a document. `.docx` now goes to pandoc by default, so this mainly protects `.pptx` and the other formats.

See: repo [`docs/P5.2-多格式摄入.md`](../../P5.2-多格式摄入.md), [`docs/P5.2.1-图片落盘.md`](../../P5.2.1-图片落盘.md), [CLI commands → ingest](03-cli-commands.md#guanlan-ingest-target).
