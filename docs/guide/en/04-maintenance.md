# Maintenance

Keeping a knowledge base fresh relies on a set of **zero-LLM deterministic maintenance tools**. `health` / `lint` are **advisory (non-blocking by default)**; `graph` / `reindex` / `remove` write derivatives / fix the index / retract sources deterministically; `heal` / `audit` are LLM-backed writes (gated).

---

## `guanlan health`

File-level structural check: **stub pages + index↔disk sync**, plus advisories for page-type↔directory drift, source pages without raw, overview size and **duplicate page names**.

```bash
guanlan -C my-wiki health
guanlan -C my-wiki health --json
guanlan -C my-wiki health --strict     # fail with exit 6 if there are findings (for CI/nightly)
```

| Arg | Meaning |
|---|---|
| `--json` | JSON contract |
| `--strict` | Exit `6` (`EXIT_LINT_FINDINGS`) on findings, to turn advisories into failures in CI/nightly |

Advisory by default: exits `0` even with findings. `index_missing_page` (a page on disk not in the index) is fixed by [`reindex`](#guanlan-reindex).

**To deepen**: the report ends with the sources that were [quick-captured](03-cli-commands.md#guanlan-ingest-target) (`ingest --flash`) and have only a summary page; run `guanlan ingest raw/<source>` again without `--flash` to integrate each into entity/concept pages. This is a status, not a problem: it is not counted as a finding and does not affect `--strict`. `--json` adds a `flash_pending` field only when such pages exist; otherwise the output is byte-for-byte unchanged.

`duplicate_stem`: when two pages share a file name (case-insensitive, regardless of directory), `[[name]]` can only resolve to the one that sorts first by path; the others are unreachable by name and share one graph node. The finding is reported on each unreachable page. Fix it by merging the pages, or by renaming one and updating the links to it (the old name cannot then be its alias — it would collide with the other page). See [`P3.13`](../../P3.13-同名页检测.md).

---

## `guanlan lint`

Graph-aware structural lint: **orphans / broken links / missing entities**, plus advisory graph-topology findings (hub nodes / thin inter-community links / isolated communities / bridge edges / cut vertices).

```bash
guanlan -C my-wiki lint
guanlan -C my-wiki lint --json
guanlan -C my-wiki lint --strict
```

| Arg | Meaning |
|---|---|
| `--json` | JSON contract |
| `--strict` | Exit `6` on findings |

Advisory by default. `missing_entity` (frequent broken links) is materialized into pages by [`heal`](#guanlan-heal).

---

## `guanlan quotes`

Quote check: is the text a page puts in quotation marks verbatim in the raw source it cites? **Zero-LLM, read-only** — it changes nothing.

```bash
guanlan -C my-wiki quotes                    # KB summary: counts + pages with most mismatches
guanlan -C my-wiki quotes --page SomePage    # one page, listed item by item
guanlan -C my-wiki quotes --json             # machine-readable (with summary)
guanlan -C my-wiki quotes --strict           # exit 6 if any strict-counted mismatch exists
```

| Arg | Meaning |
|---|---|
| `--page <name>` | Check one page and list each finding |
| `--min-len N` | Minimum normalized quote length (default 15; shorter ones are mostly terms) |
| `--no-corner` | Skip text in 「」 (default: check double quotes and 「」) |
| `--show-misattributed` | List quotes that are verbatim but not in the cited source (default: count only) |
| `--json` / `--strict` | As for health |

Reading the result:

- `altered`: mostly from the source, but with changed characters, an unmarked cut (no 「……」), or separate sentences spliced together. **Only this kind counts for `--strict`, and only when the raw carries no OCR hint and the quote does not look like a label** (about 85% precision over two sampled rounds on a real KB).
- `unsupported`: not found in the source — mostly paraphrases, labels or the wiki's own wording put in quotes; advisory only.
- Verbatim but source unverified: the quote exists word for word, just not in the source this line cites. Citation styles vary too much to judge, so the command only counts these.
- Not checked: no source, unreadable source (e.g. a citation to an entity page that has no raw), or an incomplete raw walk — "could not check", not "checked and missing". Under `--strict`, an incomplete raw walk is itself a failure: a partial check must not let CI pass.

Both sides are normalized before comparison: punctuation and whitespace removed, link syntax reduced to its display text, footnote numbers dropped. HTML in the raw (converters often emit tables as `<table><td><p>…`) has common tags stripped and entities such as `&amp;` decoded, so a quote that crosses a line break inside a table cell still matches verbatim.

When the raw is OCR output, a mismatch may come from recognition errors; `ocr_hint` shows the raw's parse info, such findings never count for strict, and should be checked against the scan before editing. Writing rules: the skill's conventions 〈直接引语〉; design and measurement: [`P3.14`](../../P3.14-引语核对.md).

---

## `guanlan graph`

Deterministic graph build: `[[wikilink]]` → `graph/graph.json` + a self-contained zero-JS `graph/graph.html` (with communities, topology hints, bridges/cut-vertices).

```bash
guanlan -C my-wiki graph
guanlan -C my-wiki graph --json-only     # write graph.json only, skip graph.html
```

| Arg | Meaning |
|---|---|
| `--json-only` | Write `graph.json` only, skip `graph.html` |

The graph is an **idempotently rebuildable derivative**, never a source of truth. LLM-inferred edges are deliberately excluded (to preserve rebuildability).

---

## `guanlan reindex`

Index backfill: **register** content pages that exist on disk but are missing from `index.md`. **Zero-LLM**, fixes `health.index_missing_page`.

```bash
guanlan -C my-wiki reindex
guanlan -C my-wiki reindex --dry-run     # print the worklist only, no disk write
guanlan -C my-wiki reindex --prune       # also remove dangling lines pointing at missing files
```

| Arg | Meaning |
|---|---|
| `--dry-run` | Print the worklist only; read-only, no disk write |
| `--prune` | Also remove index lines pointing at non-existent files (`index_dangling`); off by default |
| `--json` | JSON contract |

Applies by default (writes `wiki/index.md`). The one-line summary is left blank for a later `ingest`/human (decision P3.4-1). Writes only `index.md` — no `raw/`, no gate, no `log.md`.

---

## `guanlan heal`

Missing-entity materialization: turn frequent broken links (referenced by many pages via `[[...]]` but having no page) into entity pages **on demand via LLM**. **Goes through the P2 write gate. Needs a model.**

```bash
guanlan -C my-wiki heal --dry-run                 # print the worklist only (read-only, zero-LLM)
guanlan -C my-wiki heal                            # materialize (default limit/threshold)
guanlan -C my-wiki heal --limit 3 --min-refs 2
```

| Arg | Meaning |
|---|---|
| `--limit` | Max to materialize this batch (by descending reference count; must be ≥ 1) |
| `--min-refs` | Selection threshold: materialize only if referenced by ≥ this many pages (aligned with lint; must be ≥ 1) |
| `--dry-run` | Print the worklist only; read-only, zero-LLM, does not touch Agentao |
| `--model` | Override the Agentao model |
| `--json` | Structured JSON for worklist/receipt |

Use `--dry-run` to see what would be built before deciding. Materialization is a governed write (subprocess + `raw/` snapshot, same as ingest).

---

## `guanlan audit`

Semantic audit: deterministically pre-filter **drifted sources** (a `raw/` file was replaced/re-converted, but the wiki pages citing it haven't been re-synthesized) → have the LLM re-review whether those pages' claims are now stale. After review, the host refreshes that source's new fingerprint back into the source page's `raw_digest` (a managed field — don't hand-edit). **Goes through the P2 write gate. Needs a model.**

```bash
guanlan -C my-wiki audit --dry-run           # print the drifted-source groups only (read-only, zero-LLM)
guanlan -C my-wiki audit                      # review (default limit)
guanlan -C my-wiki audit --limit 3
```

| Arg | Meaning |
|---|---|
| `--limit` | Max **drifted-source groups** to review this batch (by ascending slug; each group is reviewed + refreshed atomically; must be ≥ 1) |
| `--dry-run` | Print the drifted-source groups only; read-only, zero-LLM, does not touch Agentao |
| `--model` | Override the Agentao model |
| `--json` | Structured JSON for the groups / receipts |

Typical use: overwrite an old `raw/` with an updated PDF via `convert --overwrite`, then run `audit` to find which wiki pages should be re-ingested. If a base's `raw/` files are never overwritten, `audit` always runs empty — which is **correct** (no drift, no candidates).

---

## `guanlan remove`

Source retraction: move a **mis-ingested / retracted** source's own on-disk artifacts into the recycle area `<base>/.trash/<slug>@timestamp/` (a soft delete, not `rm`, with a `manifest.json` for the record); `[[references]]` to that source in multi-source derived pages are deterministically stripped (provenance only — the body is untouched), and any orphans/broken links left behind are reported as advisories only. **Human-initiated, zero-LLM, no Agentao, no gate.**

```bash
guanlan -C my-wiki remove old-report               # preview the worklist only (no disk write)
guanlan -C my-wiki remove raw/old-report.md --yes  # confirm and execute (move into .trash/)
```

| Arg | Meaning |
|---|---|
| `src` | Source id: `<slug>` / `raw/<slug>.md` / `wiki/sources/<slug>.md`; when the file name has characters such as full-width brackets, give it exactly as on disk (e.g. `报告（2024）`) |
| `--yes` | Confirm and execute (without it, only prints the worklist with zero disk write — more conservative than `reindex`/`convert`) |
| `--json` | JSON contract (includes `backlinks`: the pages linking to this summary page) |

**The preview tells you upfront who will be left dangling**: a `⚠ 入链页` (incoming links) section lists the pages whose body `[[links]]` point at this summary page — retract it and those links dangle. Aliases and case variants count, and `[[…]]` inside code blocks does not (the same scanning chokepoint `check`/`graph` use). It stays advisory: the linking pages are not touched, so run `guanlan lint` after a retraction to re-check broken links base-wide. **Two pages sharing a stem share one graph node**, so on the target side an ambiguity (`sources/foo` and `entities/foo` both existing) falls back to an empty list — in that case the links are still caught by the same-stem page after the retraction and would not dangle anyway; on the source side the rule is inverted and it would rather over-list, because under-listing would hide the one thing this feature exists to say.

A **human-initiated correction path**, symmetric with feeding (a human adding a source) — just the opposite direction. Re-synthesizing a page that lost a source is an LLM job that `remove` does **not** do; it's left to a later `ingest`/human (an advisory is emitted). The recycle area is the audit trail; to undo, put it back with [`guanlan trash restore`](#guanlan-trash).

---

## `guanlan trash`

Browse and manage the recycle area `.trash/`. **Zero-LLM.** Entries come from `remove` (one source or all parts of an original), task rollbacks and checkup page deletions.

```bash
guanlan -C my-wiki trash list                 # list entries (read-only)
guanlan -C my-wiki trash show <entry>         # one entry's details: what was moved, can it be restored, why not
guanlan -C my-wiki trash restore <entry>      # preview a restore; add --yes to run it
guanlan -C my-wiki trash purge <entry>        # preview a permanent delete; add --yes to delete (cannot be undone)
```

- **Restore** puts the raw file, image directory and summary page back where they were, adds the source back to the pages it was stripped from (in place if the page has not changed since, otherwise appended at the end with a note to review), and re-registers the summary page in the index. Only an entry left by the **first** run of a retraction can be restored; entries from a resumed retraction, old-format entries, rollback entries and incomplete ones are view-only, and `show` says why (restore them by hand from `manifest.json`). If anything already occupies an original location, the whole restore is refused and the conflicts are listed — nothing is merged, overwritten or renamed. A restored entry keeps only its records and shows as "restored".
- **Purge** is refused while the entry may still be needed: a retraction or restore that has not finished, or a task rollback that could still resume.
- `restore` and `purge` take the exclusive KB write lock. In the Web host the same features are the "Trash" tab of the task center. Design: [`P4.36-Web回收区.md`](../../P4.36-Web回收区.md).

---

## `guanlan gc`

Cleans up the intermediate files that one-click imports leave in `workspace/`; over time they can outgrow the KB itself. **Zero-LLM.**

```bash
guanlan -C my-wiki gc         # preview only
guanlan -C my-wiki gc --yes   # delete
```

It removes only the parsing output of **finished** import tasks and candidate pages left by failed quick captures. Uploaded originals and unfinished tasks are not touched.

---

## Standards documents: `stdcheck` and `repair`

For KBs that hold national or industry standards. **Zero-LLM.**

```bash
guanlan -C my-wiki stdcheck                      # check the structure of standards; reports only
guanlan -C my-wiki repair links                  # preview fixes to standard-number links; --yes to apply
guanlan -C my-wiki repair raw --from new-raw/    # preview swapping in re-cleaned originals; --yes to apply
```

- **`stdcheck`** lists places to compare with the original: gaps in chapter numbers, clauses that lost their number, formulas turned into images, and so on.
- **`repair links`** fixes links such as `[[GA/T 122]]` that break because of the "/". If the KB has that standard, the link points to its summary page; if not, it becomes plain text. `--all-std` also fixes broken links without a "/", such as `[[GB 7001]]`.
- **`repair raw`** swaps in re-cleaned originals and rewrites the line numbers in wiki citations. The `--from` folder must have the same structure as `raw/`. Results are checked after writing and rolled back if `check`, `health` or similar get worse. More mismatched quotes also cause a rollback; if that is only because the original text changed, add `--accept-quotes`.

---

## Exit codes

| Code | Name | Meaning |
|---|---|---|
| `0` | `EXIT_OK` | Success (advisory commands exit 0 even with findings, unless `--strict`) |
| `1` | `EXIT_USAGE` | Usage/environment error (missing optional dep, bad args, IO failure) |
| `3` | `EXIT_CHECK_FAILED` | `check` validation failed (write-gate gatekeeper) |
| `4` | `EXIT_RAW_MUTATED` | `raw/` was mutated during a write (snapshot mismatch) |
| `5` | `EXIT_AGENT_ERROR` | Agentao runtime / Agent error |
| `6` | `EXIT_LINT_FINDINGS` | `health`/`lint` has findings under `--strict` |

**Advisory-not-gate**: `health`/`lint` exit `0` by default and only fail with `6` under `--strict` — use them to read reports day-to-day, use `--strict` as a gate in CI/nightly.

See: repo [`docs/P3-健康与图谱.md`](../../P3-健康与图谱.md), [`docs/P3.4-索引回填.md`](../../P3.4-索引回填.md), [`docs/P3.5-图谱分析.md`](../../P3.5-图谱分析.md), [`docs/P3.7-语义审计.md`](../../P3.7-语义审计.md), [`docs/P3.9-源撤回.md`](../../P3.9-源撤回.md).
