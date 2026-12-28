# Windows 安装与使用

在 Windows 上用原生 PowerShell 和 [uv](https://docs.astral.sh/uv/) 安装观澜,不需要 WSL、Docker 或虚拟机。本页只讲 Windows 上不一样的地方,命令本身的用法见其他各篇。

> 适用于 64 位 Windows 10(建议 22H2)和 Windows 11,Windows PowerShell 5.1 或 PowerShell 7 均可。本页的主要步骤(安装、建库、入库、提问、打包解压、启动 Web)在 Windows Server 上自动演练;完整测试只在 Linux 上运行。遇到问题请[提 issue](https://github.com/jin-bo/guanlan/issues)。

## 最短路径

一般不需要管理员权限。先装 uv:

```powershell
powershell -ExecutionPolicy Bypass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

**关闭并重新打开 PowerShell**,安装观澜:

```powershell
uv tool install --python 3.12 --with-executables-from agentao "guanlan-wiki[web]"
uv tool update-shell
```

再次重新打开 PowerShell,建库并启动:

```powershell
New-Item -ItemType Directory -Force C:\kbs
cd C:\kbs
guanlan init food
cd food
New-Item -ItemType File .env
notepad .env          # 填模型配置,见下文
guanlan query "这个知识库里有什么?"
guanlan web
```

下面逐步说明。

## 安装

### uv 与 Python

uv 会自动下载合适的 Python,不用另装。安装脚本下载不动时,可用 `winget install --id=astral-sh.uv -e`,或从 [GitHub Releases](https://github.com/astral-sh/uv/releases) 下载后把所在目录加入 PATH。

### 国内 PyPI 镜像

下载慢或超时时,写一份用户级配置:

```powershell
New-Item -ItemType Directory -Force "$env:APPDATA\uv"
notepad "$env:APPDATA\uv\uv.toml"
```

```toml
[[index]]
url = "https://pypi.tuna.tsinghua.edu.cn/simple"
default = true
```

- 它与 pip 的镜像配置互不相干。
- 它只加速 Python 包;uv 下载 Python 本身时走的是别的站点。
- 刚发布的版本可能还没同步到镜像。这时临时改用官方源:在安装命令里加 `--default-index https://pypi.org/simple`。

### 观澜

```powershell
uv tool install --python 3.12 --with-executables-from agentao "guanlan-wiki[web]"
```

- **包名是 `guanlan-wiki`**,PyPI 上的 `guanlan` 是另一个无关项目。
- **别漏掉 `--with-executables-from agentao`**。`ingest`、`query` 等命令要调用 PATH 上的 `agentao`,漏了就会报找不到。
- **别另外单独安装 agentao**。单独装的在另一个环境里,版本可能超出观澜支持的范围。已经装过的,先 `uv tool uninstall agentao`。
- 还要 MCP 或 IM 时,把方括号里换成 `[web,mcp]`、`[web,mcp,im]`。

验证,两条命令都应显示路径:

```powershell
guanlan --version
where.exe guanlan
where.exe agentao
```

## 建库

**路径尽量短**,例如 `C:\kbs\food`。Windows 默认限制完整路径不超过 260 个字符,中文资料的文件名往往很长,放在用户目录深处容易超限,表现为解压失败或「找不到路径」。也可以用管理员 PowerShell 打开长路径支持,重启后生效:

```powershell
New-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem" `
    -Name LongPathsEnabled -Value 1 -PropertyType DWORD -Force
```

别把知识库放在 OneDrive 等同步目录里:同步程序可能在入库途中占用或改动文件。

### 配置模型

在知识库根目录建 `.env`:

```powershell
cd C:\kbs\food
New-Item -ItemType File .env
notepad .env
```

内容和规则见 [安装 · 配置模型](01-安装.md#配置模型)。Windows 上要注意:

- **编码用 UTF-8,不要带 BOM**。在记事本「另存为」里选「UTF-8」,不要选「带有 BOM 的 UTF-8」,否则第一行会失效,而且不报错。别用 PowerShell 5.1 的 `>`、`Out-File` 或 `Set-Content` 生成,它们默认写成别的编码。
- **文件名是 `.env`,不是 `.env.txt`**。用 `Get-ChildItem -Force -Name .env*` 核对。
- 用户目录下的 `.env` 指 `%USERPROFILE%\.env`。

### 使用别人打包好的库

对方用 [`guanlan zip`](03-cli-命令.md#guanlan-zip) 打的包,里面已有一层库名目录,解压到**上级目录**即可,不用再 `init`,也不用重新入库:

```powershell
Expand-Archive -LiteralPath "$HOME\Downloads\food-20260101.zip" -DestinationPath C:\kbs
cd C:\kbs\food
guanlan check
```

- 不确定包里有没有顶层目录时,先看一眼:`tar -tf food.zip | Select-Object -First 20`。没有的话,解压到 `C:\kbs\food`。
- 目标目录已有内容时先移走,别用 `-Force` 覆盖,新旧文件会混在一起。
- 中文文件名成了乱码,多半是用 macOS 访达压缩的。删掉解压结果,请对方改用 `guanlan zip`,或自己用 7-Zip 解压。
- 包里不含 `.env`。只浏览、检查和搜索不需要它,提问和入库前再配。

## 启动 Web

```powershell
guanlan -C C:\kbs\food web
```

浏览器会自动打开 `http://127.0.0.1:8765`,换端口加 `--port 9000`。只监听本机,别把端口开放到网络。功能见 [Web 宿主](05-web-宿主.md)。

**使用期间别关这个 PowerShell 窗口**,关了服务就停,正在进行的导入也会中断。

## 导入资料

用法见 [`guanlan import`](03-cli-命令.md#guanlan-import-src)。路径含空格时加引号:

```powershell
guanlan -C C:\kbs\food import "D:\资料\食品安全 读本.pdf" --dry-run
guanlan -C C:\kbs\food import "D:\资料\食品安全 读本.pdf"
```

- 一本书可能要连续跑几个小时。先在「设置 → 系统 → 电源」里把睡眠设为「从不」。
- 入库阶段按一次 `Ctrl+C`,入完当前这篇后暂停;再按一次立即中止。之后用 `import --resume` 继续。
- 直接关窗口会打断正在入库的那篇,先用 `guanlan import --status` 看状态,再续跑。

### Word 文档:装 Pandoc

`.docx` 用 Pandoc 转换又快又完整,没装则退回 MinerU:

```powershell
winget install --id JohnMacFarlane.Pandoc -e
```

winget 不可用时,从 [Pandoc Releases](https://github.com/jgm/pandoc/releases/latest) 下载 `.msi` 安装。装完要重新打开 PowerShell,正在运行的 `guanlan web` 也要重启,否则找不到它。

用 `guanlan convert 报告.docx --dry-run` 检查:开头出现 `parsed_by: pandoc` 就对了。

PDF 的解析后端见 [多格式转换](07-多格式转换.md#mineru-解析档位)。

## 升级

先停掉 `guanlan web` 等正在运行的观澜进程(Windows 不允许替换正在使用的程序文件),再执行:

```powershell
uv tool upgrade guanlan-wiki
guanlan install-skill --force
```

第二条不能省,原因与旧库的注意事项见 [安装 · 升级](01-安装.md#升级)。知识库文件不受升级影响。

## 常见问题

**找不到 `uv`、`guanlan` 或 `agentao`**
运行 `uv tool update-shell`,然后重新打开 PowerShell。连 `uv` 都找不到时,检查用户 PATH 里有没有 `%USERPROFILE%\.local\bin`。只缺 `agentao` 时,按上文的完整命令重装,加上 `--force`。

**`api_key, base_url, and model are required`**
模型配置没读到或不完整。按 [配置模型](01-安装.md#配置模型) 核对三项是否齐全、`.env` 是否在库的根目录、文件名是否正确、编码是不是不带 BOM 的 UTF-8。

**改了 `.env` 没有效果**
Windows 用户环境变量里的同名变量优先于 `.env`。用 `[bool]$env:OPENAI_API_KEY` 查看有没有设置,不会显示密钥。改完后重启 `guanlan web`。

**直接运行 `agentao`,提示 `Project .env withheld`**
`agentao` 默认不加载未信任目录里的 `.env`。本次信任加 `--trust-project`,长期信任在该目录运行 `agentao trust allow`。只信任来源可靠的目录。`guanlan` 命令不受影响。

**知识库正在被另一个写操作占用**
同一个库同时只能有一个写操作,等提示里的那个结束即可。不用删 `.guanlan.lock`,程序退出后锁会自动释放。

**有未完成的入库任务**
用 `guanlan import --status` 查看,再用 `--resume` 继续或 `--cancel` 放弃。
