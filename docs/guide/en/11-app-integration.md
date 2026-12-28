# 11. Integrating an application: importing from the command line

When your application runs on the same machine as GuanLan, it can call `guanlan import` to submit files and to read progress and results. For search and questions, use the [MCP host](06-mcp-host.md).

The Web `/api/*` endpoints serve the built-in pages. They have no authentication and no compatibility promise, so do not call them from another application.

## Basic use

```bash
# 1. Submit: your application generates the task ID and stores it before running this
guanlan -C /srv/kb import /srv/uploads/batch1 --task-id batch-0001 --yes --json

# 2. Query: works while the task runs and after it finishes
guanlan -C /srv/kb import --status --task-id batch-0001 --json

# 3. Retry after an ingest failure; skip the part if it keeps failing
guanlan -C /srv/kb import --resume --task-id batch-0001 --yes --json
guanlan -C /srv/kb import --resume --skip-failed --task-id batch-0001 --yes --json

# 4. Abandon a task that is awaiting confirmation or paused
guanlan -C /srv/kb import --cancel --task-id batch-0001 --json
```

- **Use one directory per batch**, and finish writing the files before the call. Only the top level is read, up to 50 files.
- **The submit command runs until the ingest ends**, which can take hours. Run it in the background and poll with `--status`.
- **A KB has at most one unfinished task**, so your application must queue. Different KBs can run in parallel.
- A task ID may use ASCII letters, digits, `_` and `-`, up to 64 characters, and is case-insensitive. A used ID cannot be reused for another submission.
- stdout is exactly one JSON document; progress and messages go to stderr. The one exception is a mistyped option: stdout is empty and the exit code is 2.

## When you are not sure a submission went through

Submit again with the **same task ID**. If the files and options are the same, you get the task's status (`"replayed": true`) and nothing runs twice. If they differ, you get `task_id_conflict`.

- File names, contents, `--backend`, `--no-toc-review`, `--flash` and `--overwrite` are compared. A different directory or model does not count as a difference.
- This never resumes the task; use `--resume` for that.
- Right after the first submission starts you may get `kb_busy`; try again shortly.
- If the original files are gone they cannot be compared; use `--status`. GuanLan stops reading the originals once the state leaves `preparing`.

## Reading the receipt

| Field | Meaning |
|---|---|
| `ok` | Whether this command was accepted, **not whether everything was ingested** |
| `error_code` `error` | Why this command was refused |
| `state` | Task state, see below |
| `result` | Only when `state` is `done`: `success`, or `partial` if parts were skipped |
| `task_error_code` `reason` | Why the task failed, paused or was abandoned automatically |
| `counts` | Number of parts in each state, and of duplicate originals |
| `docs` | State and error of each original |
| `items` | State, `raw` path and `source_page` of each part. A long file is split into several; `doc` is its index in `docs` |
| `duplicates` | Originals not ingested again because their content is a duplicate |
| `ignored` | Directory entries that were ignored, such as empty or unsupported files |

`source_page` is the source page that still matches this version of the material at query time; it is null after the source is removed or replaced.

`kind` in `duplicates`: `already_ingested`; `already_flash` (quick-captured only); `same_batch` (same content as `same_as` in this batch).

| `state` | What to do |
|---|---|
| `preparing` `running` | Wait |
| `awaiting_confirm` | Wait while the submit command is still running. If it has exited, `--resume --yes`, repeating the original `--overwrite`, `--model` and `--thinking` |
| `paused` | Check `task_error_code`, then `--resume` or `--cancel` |
| `failed` | Preparation failed and nothing was written to `raw/`. Fix the cause and submit with a **new task ID** |
| `done` `cancelled` | Finished |

Within one `schema_version`, fields and error codes are only added. Ignore fields you do not know, and treat an unknown error code as a general failure.

## Error codes

`error_code` and `task_error_code` share one set of values. Decide by code; do not parse the messages or rely on the exit code alone.

| Code | Meaning | What to do |
|---|---|---|
| `kb_busy` | Another write holds the KB | Retry the same command later |
| `task_active` | Another task is unfinished, see `active_task_id` | Wait for it or deal with it first |
| `task_id_conflict` | The ID belongs to another submission | Use another ID |
| `task_not_found` | No such task | You may submit |
| `invalid_state` | Not possible in the current state | Check `state` |
| `invalid_request` | Bad arguments, or not a KB | Fix the call |
| `input_not_found` | File missing or unreadable | Check path and permissions |
| `input_rejected` | Nothing to import, over 50 files, or clashing names | Change the files |
| `prepare_failed` | Parsing, cleaning or splitting failed | Fix it and submit with a new ID; if the task is `paused`, `--cancel` it first |
| `raw_conflict` | A conflict in `raw/` that cannot be overwritten | Clean up by hand, then see below |
| `overwrite_required` | Can be overwritten, but `--overwrite` was not given | Decide to overwrite, then see below |
| `agent_error` | The model or Agentao failed | `--resume` |
| `check_failed` | Validation failed after ingest | `--resume`, or add `--skip-failed` |
| `raw_mutated` | `raw/` changed during ingest | Check by hand |
| `interrupted` | The process was interrupted | `--resume` if `paused`, otherwise submit with a new ID |
| `internal` | Anything else | See stderr and `workspace/tasks/<task ID>.log` |

For `raw_conflict` and `overwrite_required`, look at `state`: in `awaiting_confirm` or `paused`, use `--resume --yes` (with `--overwrite` to overwrite); in `cancelled`, submit with a new task ID.

## Other notes

- **Pausing a running ingest**: send `SIGINT` to the main process once; it pauses after the current part. During parsing, this drops the whole task.
- **A skipped part may leave partial writes**; run `guanlan check` first. Ingesting it later on its own does not change the task's `partial` result.
- **Submitting an ingested file again succeeds at once** without ingesting it twice. To force it, submit that file alone with `--overwrite`.
- A Markdown file whose images changed but whose text did not also counts as ingested; use `--overwrite`.
- **`--overwrite` is not a general way to replace a version**: the file name and the split must be unchanged, and the old files must come from an import task and be unmodified. Otherwise you get `raw_conflict`.
