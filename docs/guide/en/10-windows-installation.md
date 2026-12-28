# Installing and using GuānLán on Windows

Install GuānLán on Windows with native PowerShell and [uv](https://docs.astral.sh/uv/). You don't need WSL, Docker or a virtual machine. This page covers only what differs on Windows; the other pages explain the commands themselves.

> For 64-bit Windows 10 (22H2 recommended) and Windows 11, with Windows PowerShell 5.1 or PowerShell 7. The main steps here (install, create a KB, ingest, ask, pack and extract, start the Web host) are tested automatically on Windows Server; the full test suite runs only on Linux. If something breaks, please [open an issue](https://github.com/jin-bo/guanlan/issues).

## Shortest path

You normally don't need administrator rights. Install uv first:

```powershell
powershell -ExecutionPolicy Bypass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

**Close and reopen PowerShell**, then install GuānLán:

```powershell
uv tool install --python 3.12 --with-executables-from agentao "guanlan-wiki[web]"
uv tool update-shell
```

Reopen PowerShell once more, create a KB and start it:

```powershell
New-Item -ItemType Directory -Force C:\kbs
cd C:\kbs
guanlan init food
cd food
New-Item -ItemType File .env
notepad .env          # model settings, see below
guanlan query "What is in this knowledge base?"
guanlan web
```

The sections below explain each step.

## Install

### uv and Python

uv downloads a suitable Python by itself. If the install script can't be downloaded, use `winget install --id=astral-sh.uv -e`, or download uv from [GitHub Releases](https://github.com/astral-sh/uv/releases) and add its folder to PATH.

### PyPI mirror (mainland China)

If downloads are slow or time out, create a user-level config:

```powershell
New-Item -ItemType Directory -Force "$env:APPDATA\uv"
notepad "$env:APPDATA\uv\uv.toml"
```

```toml
[[index]]
url = "https://pypi.tuna.tsinghua.edu.cn/simple"
default = true
```

- It is separate from pip's mirror setting.
- It speeds up Python packages only; uv downloads Python itself from another site.
- A new release may not have reached the mirror yet. To use the official index once, add `--default-index https://pypi.org/simple` to the install command.

### GuānLán

```powershell
uv tool install --python 3.12 --with-executables-from agentao "guanlan-wiki[web]"
```

- **The package is `guanlan-wiki`.** `guanlan` on PyPI is an unrelated project.
- **Keep `--with-executables-from agentao`.** `ingest`, `query` and others call the `agentao` command on PATH and fail without it.
- **Don't install agentao separately.** A separate install lives in another environment, and its version may be outside the range GuānLán supports. If you already have one, run `uv tool uninstall agentao` first.
- For MCP or IM, use `[web,mcp]` or `[web,mcp,im]` in the brackets.

Verify. Both `where.exe` commands should print a path:

```powershell
guanlan --version
where.exe guanlan
where.exe agentao
```

## Create a KB

**Keep the path short**, such as `C:\kbs\food`. Windows limits full paths to 260 characters by default. Long file names deep inside your user folder can exceed that, which shows up as failed extraction or "path not found". You can also turn on long paths from an administrator PowerShell; it takes effect after a restart:

```powershell
New-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem" `
    -Name LongPathsEnabled -Value 1 -PropertyType DWORD -Force
```

Don't put the KB in a synced folder such as OneDrive: the sync client may lock or change files during an ingest.

### Configure a model

Create `.env` in the KB root:

```powershell
cd C:\kbs\food
New-Item -ItemType File .env
notepad .env
```

For its content and rules, see [Installation · Configure a model](01-installation.md#configure-a-model). On Windows, note that:

- **The encoding must be UTF-8 without a BOM.** In Notepad's Save As dialog choose "UTF-8", not "UTF-8 with BOM"; with a BOM the first line is ignored without any error. Don't create the file with `>`, `Out-File` or `Set-Content` in PowerShell 5.1; they write other encodings by default.
- **The name is `.env`, not `.env.txt`.** Check with `Get-ChildItem -Force -Name .env*`.
- The `.env` in your home folder is `%USERPROFILE%\.env`.

### Use a KB someone packed for you

A zip made with [`guanlan zip`](03-cli-commands.md#guanlan-zip) already contains a top-level folder named after the KB. Extract it into the **parent** folder; there is no need to run `init` or ingest again:

```powershell
Expand-Archive -LiteralPath "$HOME\Downloads\food-20260101.zip" -DestinationPath C:\kbs
cd C:\kbs\food
guanlan check
```

- Not sure whether the zip has a top-level folder? Look first: `tar -tf food.zip | Select-Object -First 20`. If it has none, extract into `C:\kbs\food`.
- If the target folder has content, move it away first. Don't overwrite with `-Force`: old and new files would mix.
- Garbled Chinese file names usually mean the zip was made in macOS Finder. Delete the extracted files, then ask the sender to use `guanlan zip`, or extract with 7-Zip.
- The zip has no `.env`. Browsing, checking and searching don't need one; add it before you ask questions or ingest.

## Start the Web host

```powershell
guanlan -C C:\kbs\food web
```

The browser opens `http://127.0.0.1:8765`; use `--port 9000` for another port. It listens on this machine only. Don't expose the port to a network. See [Web host](05-web-host.md) for features.

**Keep this PowerShell window open while you use it.** Closing it stops the service and interrupts a running import.

## Import documents

See [`guanlan import`](03-cli-commands.md#guanlan-import-src) for usage. Quote paths that contain spaces:

```powershell
guanlan -C C:\kbs\food import "D:\docs\Food safety.pdf" --dry-run
guanlan -C C:\kbs\food import "D:\docs\Food safety.pdf"
```

- A book can take several hours. First set sleep to "Never" in Settings → System → Power.
- During ingest, one `Ctrl+C` pauses after the current part; a second one stops at once. Continue later with `import --resume`.
- Closing the window interrupts the part being ingested. Check with `guanlan import --status`, then resume.

### Word documents: install Pandoc

Pandoc converts `.docx` quickly and keeps the structure. Without it, GuānLán falls back to MinerU:

```powershell
winget install --id JohnMacFarlane.Pandoc -e
```

If winget isn't available, install the `.msi` from [Pandoc Releases](https://github.com/jgm/pandoc/releases/latest). Reopen PowerShell afterwards and restart any running `guanlan web`, or they won't find it.

To check, run `guanlan convert report.docx --dry-run`: the output should start with metadata containing `parsed_by: pandoc`.

For PDF backends, see [Convert](07-convert.md).

## Upgrade

Stop `guanlan web` and any other running GuānLán process first, because Windows doesn't allow replacing program files in use. Then run:

```powershell
uv tool upgrade guanlan-wiki
guanlan install-skill --force
```

Don't skip the second command. [Installation · Upgrade](01-installation.md#upgrade) explains why and lists what to check in older KBs. Upgrading doesn't touch your KB files.

## Troubleshooting

**`uv`, `guanlan` or `agentao` not found**
Run `uv tool update-shell` and reopen PowerShell. If `uv` itself is missing, check that your user PATH contains `%USERPROFILE%\.local\bin`. If only `agentao` is missing, run the full install command above again with `--force`.

**`api_key, base_url, and model are required`**
The model settings are missing or incomplete. Follow [Configure a model](01-installation.md#configure-a-model) and check that all three values are set, that `.env` is in the KB root, that its name is right, and that it is UTF-8 without a BOM.

**Changes to `.env` have no effect**
A Windows user environment variable with the same name takes precedence over `.env`. `[bool]$env:OPENAI_API_KEY` tells you whether one is set without printing the key. Restart `guanlan web` after changing `.env`.

**Running `agentao` directly prints `Project .env withheld`**
`agentao` doesn't load `.env` from a folder it doesn't trust. Add `--trust-project` to trust it once, or run `agentao trust allow` in that folder to trust it permanently. Trust only folders from a reliable source. `guanlan` commands aren't affected.

**The KB is in use by another write operation**
A KB allows one write at a time. Wait for the one named in the message. Don't delete `.guanlan.lock`: the lock is released when the program exits.

**There is an unfinished import task**
Run `guanlan import --status`, then `--resume` to continue or `--cancel` to abandon it.
