# Windows 演练：照 docs/guide/zh/10-windows-安装.md 装一遍，再建库、入库、提问、打包、解压、起 Web。
# 真的 agentao 连本地假模型（fake_llm.py）。会往用户目录装技能，只在一次性机器上跑：$env:GUANLAN_DRILL='disposable-vm'。
# 用法：windows.ps1 <wheel>。本文件须存成带 BOM 的 UTF-8，否则 PowerShell 5.1 会把中文读坏。
param([Parameter(Mandatory)][string]$Wheel)
$ErrorActionPreference = 'Stop'
if ($env:GUANLAN_DRILL -ne 'disposable-vm') { throw '只在一次性机器上运行' }
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false

function Step($name) { Write-Host "`n── $name" }
function Ok($name) { Write-Host "✓ $name" }
function Run([string]$exe) {
    & $exe @args | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "退出码 $LASTEXITCODE：$exe $args" }
}
function WaitFor($name, [scriptblock]$test) {
    foreach ($i in 1..60) {
        try { if (& $test) { Ok $name; return } } catch { }
        Start-Sleep -Milliseconds 500
    }
    throw "等不到：$name"
}
function Get-Page($url) { (Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 $url).StatusCode }

$here = $PSScriptRoot
$state = Join-Path $env:RUNNER_TEMP 'fake-llm'
$kbs = 'C:\kbs'
$kb = "$kbs\food"
$started = @()

try {
    Step "安装（PowerShell $($PSVersionTable.PSVersion)）"
    Run uv tool install --python 3.12 --with-executables-from agentao "$((Resolve-Path $Wheel).Path)[web]"
    Run uv tool update-shell
    $env:Path = "$(uv tool dir --bin);$env:Path"   # 等于指南里的「重新打开 PowerShell」
    Run guanlan --version
    Run where.exe guanlan
    Run where.exe agentao

    Step '建库、配置模型'
    New-Item -ItemType Directory -Force $kbs, $state | Out-Null
    Set-Location $kbs
    Run guanlan init food
    Set-Location $kb
    $utf8 = New-Object System.Text.UTF8Encoding $false
    $dotenv = "LLM_PROVIDER=DEEPSEEK`r`nDEEPSEEK_API_KEY=x`r`nDEEPSEEK_BASE_URL=http://127.0.0.1:18999/v1`r`nDEEPSEEK_MODEL=fake`r`n# 中文注释`r`n"
    [IO.File]::WriteAllText("$kb\.env", $dotenv, $utf8)
    $python = "$(uv tool dir)\guanlan-wiki\Scripts\python.exe"
    $started += Start-Process $python -ArgumentList "`"$here\fake_llm.py`"", 18999, "`"$state`"" -PassThru
    WaitFor '假模型起来了' { (New-Object Net.Sockets.TcpClient('127.0.0.1', 18999)).Connected }

    Step '入库、提问'
    [IO.File]::WriteAllText("$kb\raw\食品标签.md", "# 食品标签`n`n标签须标明配料。`n", $utf8)
    Run guanlan ingest 'raw\食品标签.md'
    if (-not (Test-Path "$kb\wiki\sources\食品标签.md")) { throw '没有写出摘要页' }
    $src = "$env:RUNNER_TEMP\资料 目录"
    New-Item -ItemType Directory -Force $src | Out-Null
    [IO.File]::WriteAllText("$src\安全 读本.md", "# 安全读本`n`n生熟分开。`n", $utf8)
    Run guanlan import "$src\安全 读本.md" --yes
    Run guanlan import --status
    if (@(Get-ChildItem "$kb\wiki\sources\*.md").Count -ne 2) { throw '摘要页应有 2 张' }
    Run guanlan query '这个知识库里有什么?'
    Run agentao run --trust-project --no-memory --prompt '请只回复 OK'
    Run guanlan check
    Run guanlan health
    Run guanlan search 标签
    Run guanlan gc --yes

    Step '打包，在别处解压'
    Run guanlan zip -o "$env:RUNNER_TEMP\food.zip"
    Expand-Archive -LiteralPath "$env:RUNNER_TEMP\food.zip" -DestinationPath C:\kbs2
    if (-not (Test-Path C:\kbs2\food\wiki\sources\食品标签.md)) { throw '解压后中文文件名不对' }
    if (Test-Path C:\kbs2\food\.env) { throw '包里不该有 .env' }
    Run guanlan -C C:\kbs2\food check

    Step 'Web'
    $started += Start-Process guanlan -ArgumentList '-C', $kb, 'web', '--no-browser' -PassThru
    WaitFor '首页可访问' { (Get-Page http://127.0.0.1:8765/) -eq 200 }
    if ((Get-Page http://127.0.0.1:8765/api/doctor) -ne 200) { throw '体检接口不可用' }
    Ok '体检接口可用'

    Step '停掉 Web 后升级'
    foreach ($p in $started) { & taskkill /F /T /PID $p.Id | Out-Host }
    $started = @()
    Run uv tool upgrade guanlan-wiki
    Run guanlan install-skill --force
    Run guanlan -C $kb check
    Write-Host "`n✓ 演练通过"
}
finally {
    foreach ($p in $started) { & taskkill /F /T /PID $p.Id | Out-Host }
}
