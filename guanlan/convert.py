"""多格式摄入 `guanlan convert`（P5.2，见 docs/P5.2-多格式摄入.md）。**脚本零 LLM、宿主写 `raw/`。**

`guanlan convert path/to/报告.pdf`：把 PDF/DOCX/PPTX/XLSX/HTML/图片… 经**既有
`pdf-to-markdown` skill 的 `convert.py`**（MinerU→marker→pypdf 分层兜底、已随 wheel 全局安装）
转成 markdown，落成 `raw/<slug>.md` 源（含 `origin` provenance），**复用 `.md` 单格式 ingest
不动、复用 P4.6 的 raw 写入规则**（`rawio` 归口）。这补的是 CLI 那个洞——当前 `ingest` 仍硬拒
非 `.md`，命令行用户没有官方的 `PDF/DOCX → raw/*.md → ingest` 路径（决策P5.2-1）。

要点：
- **两步默认、不自动 ingest**（决策P5.2-1/8）：`convert` 只做「转换 + 落源」；建页那步仍由
  独立的 `guanlan ingest raw/<slug>.md`（走 Agentao + gate）完成。`--ingest` 是可选便利串联。
- **纯宿主写 `raw/`、零 LLM、不起 Agentao、不取 raw 快照**（决策P5.2-3）：是「人投喂源」（与
  P4.1 投喂同性质），不走 ingest 的 `run_guarded_write` 子进程 + 快照门禁。
- **「脚本零 LLM」管 guanlan 自身**（决策P5.2-4）：本模块**不内嵌 LLM 客户端/密钥**，只 shell
  out 到外部转换进程；该进程（如 marker）是否用 LLM 增强、用谁的 key，由**用户环境**决定，
  与 guanlan 正交——故**不做 env-scrub、不暴露 `--model`、不向 skill 透传 model**。
- **无新依赖、无新 extra**（决策P5.2-5）：转换后端复用 skill 既有分层兜底与 graceful degrade。
- **内核 / 命令壳分立**（决策P5.2-9）：`convert_to_markdown`（内核）与 `run_convert`（命令壳）
  分立，供将来 Web 机会性优化直接复用内核（仿 P5.0 `search_pages` 被 P5.1 复用，不单列阶段）。
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from . import stopscope
from .errors import EXIT_OK, EXIT_USAGE, GuanlanError
from .imageio import (
    IMAGE_EXTS,  # noqa: F401 — 历史 re-export（测试 / 文档对齐口径）
    MAX_IMAGE_BYTES,  # noqa: F401
    MAX_IMAGE_COUNT,  # noqa: F401
    MAX_IMAGES_TOTAL_BYTES,  # noqa: F401
    ConvertedImage,  # noqa: F401 — 历史 re-export（tests/test_convert 直接 import）
    ConvertError,
    ConvertResult,
    _admit_image_ref,  # noqa: F401 — 历史 re-export（tests 直接 import）
    _images_dir,  # noqa: F401
    _rollback_images,
    _stage_and_swap_images,
    collect_and_rewrite,
)
from .ingest import run_ingest
from .paths import require_kb_root
from .rawio import (
    apply_origin,
    apply_parsed_by,
    atomic_write_raw,
    check_text_admission,
    safe_raw_target,
)
from .skill import bundled_skill_dir

# skill `convert.py` 支持的后端（透传给 skill；格式白名单归口在 skill，不在此重复，决策P5.2-2/5）。
_BACKENDS = ("auto", "pandoc", "mineru", "marker", "python")

# 同名已存在文案归口（早预检 + atomic_write_raw TOCTOU 回退两处共用，免改一处漏一处）。
_RAW_EXISTS_MSG = "raw/{name} 已存在；改名（`--name`）或加 `--overwrite` 覆盖。"

# skill 子进程管道的编码：两端一起钉死（见 `_run_converter`）。
_PIPE_ENCODING = "utf-8"

# skill `convert.py` 成功收尾时打在 **stderr** 的后端标记（`log(f"[done] backend={name}")`）。
_DONE_BACKEND_RE = re.compile(r"^\[done\] backend=(\S+)[ \t]*$", re.MULTILINE)
# MinerU 4 解析成功时 skill 另打一行实际档位（`log(f"[mineru] tier={tier}")`，#171）。
_MINERU_TIER_RE = re.compile(r"^\[mineru\] tier=([a-z]+)[ \t]*$", re.MULTILINE)
# HTML 公共预处理的正文提取结果（`log(f"[html] extract={status}")`，P4.31 §4.5）。
_HTML_EXTRACT_RE = re.compile(r"^\[html\] extract=([a-z]+)[ \t]*$", re.MULTILINE)


def parse_backend_marker(stderr: str) -> str | None:
    """从 skill stderr 读回**实际生效的转换后端**；读不到 → `None`（不猜、调用方就不写该字段）。

    为什么要读：`--backend auto` 是 mineru→marker→python 的**分层兜底**，质量差一个数量级，而
    stdout 只留产物路径、分级日志全在 stderr——不读回来，"这份源是被谁解析出来的"就**永久丢失**
    （见 docs/backlog/notes/sag-2026-09-反向评审.md §1.B）。

    **这不是跨仓契约**：`_skill_convert_script()` 只解析安装态 `guanlan/_skill/` 或开发期仓库根
    `skills/`，宿主与该脚本随同一个 wheel 发布；故无需版本兼容机制，按"**读不到就不写**"处理即可。
    取**最后一条**匹配（skill 每次成功只打一条；取末条对将来多段输出也稳）。

    后端是 mineru 且 stderr 有 `[mineru] tier=<档位>` 行时返回 `mineru/<档位>`（#171）：MinerU 4 的 flash
    只取文本层，与 standard 差别不亚于换后端；自动启动时引擎没就绪会被降到 flash，不记下就查不出来。

    HTML 经正文提取（trafilatura）时再加 `+trafilatura`（P4.31 §4.5），如 `pandoc+trafilatura`；
    关闭、未安装或退回整页时不加——一眼可查哪些网页是整页转换的。
    """
    matches = _DONE_BACKEND_RE.findall(stderr or "")
    if not matches:
        return None
    backend = matches[-1]
    if backend == "mineru":  # MinerU 4 的档位差别同样是数量级（flash 只取文本层），一并记成 `mineru/<档位>`（#171）
        tiers = _MINERU_TIER_RE.findall(stderr or "")
        if tiers:
            backend = f"mineru/{tiers[-1]}"
    extract = _HTML_EXTRACT_RE.findall(stderr or "")
    if extract and extract[-1] == "trafilatura":
        backend += "+trafilatura"
    return backend


# P5.2.2：skill 导出 MinerU 4 文档库图片失败时，md 里会残留 `doc:` 定位符引用（按引用次数计）。
# 与「未准入」的远程图分开报：它不是外链，是本该落盘却没导出来的图，重转能补回。
_DOC_REFS_MSG = "有 {n} 处 MinerU 图片引用未能导出（doc:），可用原文件重新转换。"


def _collect_and_rewrite_images(
    markdown: str, *, produced_md: Path, tmp_root: Path, stem: str
) -> ConvertResult:
    """历史名 + 历史签名（`tmp_root=`）的薄壳，委派 `imageio.collect_and_rewrite`（决策P4.6.1-4）。

    P4.6.1 把图片原语抽到 `guanlan/imageio.py` 归口；本壳保留旧名/旧关键字供 `tests/test_convert`
    与转换内核原样调用，行为字节不变。
    """
    return collect_and_rewrite(markdown, produced_md=produced_md, root=tmp_root, stem=stem)


def _skill_convert_script() -> Path:
    """定位 `pdf-to-markdown` skill 的 `scripts/convert.py`（复用 `skill.py` 的归口）。

    `bundled_skill_dir("pdf-to-markdown")` 解析安装态 `guanlan/_skill/` 或开发期仓库根
    `skills/`，取其 `scripts/convert.py`。找不到 → `ConvertError`（命令层 `EXIT_USAGE`，提示重装）。
    """
    try:
        script = bundled_skill_dir("pdf-to-markdown") / "scripts" / "convert.py"
    except FileNotFoundError as exc:
        raise ConvertError(
            f"找不到随包 pdf-to-markdown skill：{exc}。请 `guanlan install-skill --force` 重装。"
        ) from None
    if not script.is_file():
        raise ConvertError(
            f"pdf-to-markdown skill 缺 scripts/convert.py：{script}。"
            "请 `guanlan install-skill --force` 重装。"
        )
    return script


# MinerU 单次解析的最长等待（秒）。不叫 `MINERU_*`：那是 MinerU 自己的环境变量前缀，会被它当成配置读。
MINERU_TIMEOUT_ENV = "GUANLAN_MINERU_TIMEOUT"


def _mineru_timeout(root: Path) -> int | None:
    """`GUANLAN_MINERU_TIMEOUT`（进程环境 → `<库>/.env` → `~/.env`）；没设 → None，用 skill 的默认值。"""
    from .fetch import agentao_setting  # 惰性：fetch 带着 httpx 等，纯 `.md` 流程用不上

    raw = agentao_setting(MINERU_TIMEOUT_ENV, root).strip()
    if not raw:
        return None
    if not (raw.isascii() and raw.isdigit() and int(raw) > 0):
        raise ConvertError(f"{MINERU_TIMEOUT_ENV} 须是正整数（秒），现在是「{raw}」。")
    return int(raw)


def _run_converter(
    cmd: list[str], *, cwd: str, progress: Callable[[str], None] | None
) -> tuple[int, str, str]:
    """跑 skill 转换子进程，返回 `(returncode, stdout, stderr)`（决策P4.6.1-10）。

    `progress` 为 None（CLI convert）时走 `subprocess.run(capture_output=True)`——**与原实现字节
    等价**（决策P5.2-4 向后兼容）。给定时（Web 解析）改 `Popen`：**两条管道各起一条 drain 线程
    并发读**（避免一管道写满阻塞另一管道造成死锁），stderr 行实时回调 `progress(line)`（marker/
    mineru 分级回退日志在 stderr）、同时整体累计，stdout 累计到末行取产物路径。stdout 不回调
    （只末行有用），但仍 drain 以防满管道阻塞。
    """
    # 管道编码**两端一起钉死 UTF-8**（#171 后续 / backlog 审计 note §2.4b，与 `runtime.envelope_child_env` 同理）：
    # 子进程 env 设 `PYTHONIOENCODING=utf-8`，skill 的 `print(产物路径)` 与 stderr 日志都发 UTF-8；mineru 4
    # 本就把自己的 std 流固定成 UTF-8（`configure_standard_streams`）。父端按 UTF-8 解。
    # 以前跟 locale 走，只在父子 locale 一致且编得出文件名时成立：英文版 Windows（cp1252）上任何中文文件名、
    # 中文版（cp936）上 emoji / 生僻字，skill 都在 print 处抛 UnicodeEncodeError，已转好的文件被判失败。
    # 只钉父端会打断 POSIX `LANG=zh_CN.GBK` 那格（曾经回退过一次），所以必须两端一起。
    # `errors="replace"`：钉死后管道里只该有合法 UTF-8，兜的是第三方混入的杂散字节；strict 的解码异常会死在
    # 读管道的线程里（Web 解析会挂住），surrogateescape 会把孤 surrogate 带进 job.output 让端点 500。
    # 产物路径若真被替换坏了，`produced.is_file()` 为假 → ConvertError，照样 fail-closed。
    # env 继承全量环境、只覆盖这一项（决策P5.2-4 不擦环境）；用户手设的 PYTHONIOENCODING 会被覆盖——这条
    # 管道是机器协议，编码不可协商。不用 PYTHONUTF8=1：它还改文件名口径，波及后端对磁盘的读写。
    env = {**os.environ, "PYTHONIOENCODING": _PIPE_ENCODING}
    # 一键入库准备阶段可被「停止」（#173，见 stopscope.py）：有停止标志时子进程自成一组、等待改为轮询，
    # 一停就整组结束（skill 脚本 + mineru 客户端 / marker），抛 StopRequested。
    stoppable = stopscope.current() is not None
    stopscope.check()
    if progress is None and not stoppable:
        proc = subprocess.run(
            cmd, cwd=cwd, capture_output=True, encoding=_PIPE_ENCODING, errors="replace", env=env
        )
        return proc.returncode, proc.stdout, proc.stderr
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding=_PIPE_ENCODING,
        errors="replace",
        env=env,
        **(stopscope.isolate_kwargs() if stoppable else {}),
    )
    out_lines: list[str] = []
    err_lines: list[str] = []

    def _drain_stdout() -> None:
        for line in proc.stdout:  # type: ignore[union-attr]
            out_lines.append(line)

    def _drain_stderr() -> None:
        for line in proc.stderr:  # type: ignore[union-attr]
            err_lines.append(line)
            if progress is not None:
                with contextlib.suppress(Exception):  # 回调失败绝不拖垮 drain / 子进程收尾
                    progress(line.rstrip("\n"))

    t_out = threading.Thread(target=_drain_stdout, daemon=True)
    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_out.start()
    t_err.start()
    try:
        stopscope.wait(proc)
    except stopscope.StopRequested:
        # 整组已结束、管道随之关闭；万一有逃出进程组的孙进程还握着管道，不在这里无限等它（drain 线程是 daemon）
        t_out.join(timeout=2)
        t_err.join(timeout=2)
        raise
    t_out.join()
    t_err.join()
    return proc.returncode, "".join(out_lines), "".join(err_lines)


def convert_to_markdown(
    src: Path,
    *,
    stem: str,
    backend: str = "auto",
    cwd: Path | None = None,
    progress: Callable[[str], None] | None = None,
    html_charset: str | None = None,
    html_base_url: str | None = None,
    html_extract: str = "auto",
) -> ConvertResult:
    """**转换内核**：把一个多格式文件转成 markdown + 随源图片，零 LLM。复用 skill `convert.py` 当引擎。

    `stem` = 最终 raw slug（命令壳传 `target.stem`），用于图片重命名与引用重写口径对齐 md 文件名
    （决策P5.2.1-4）。`cwd` = 子进程工作目录 / skill `.env` 发现锚点（`run_convert` 传 **KB root**；
    None → 回退 `Path.cwd()`）。`progress`（决策P4.6.1-10）：None=CLI，走 `subprocess.run`、行为字节
    不变；给定=Web 解析，走 `Popen` 边读 stderr 行边回调（分级回退日志流式可见，两管道并发 drain
    防死锁）——见 `_run_converter`。

    1. **temp 暂存**：把 src 复制进 `tempfile.TemporaryDirectory`、得**绝对路径** `staged`
       （skill `convert.py` 把产物写在*输入文件同目录*、无 `--output_dir`——`staged` 在 tmpdir 内，
       故产物落 tmpdir、不污染用户目录，决策P5.2-10）；
    2. **子进程调用**：`[sys.executable, convert_py, staged, "--backend", backend]`，
       **cwd 取 KB root、绝不取 tmpdir**（决策P5.2-12）：skill `find_dotenv()` 从 cwd 向上找
       `.env`，cwd=tmpdir 会让它找不到 KB/项目的 `.env`、marker 无法经 `.env` 启用 Gemini。
       `staged` 是绝对路径、产物目录来自 `input.parent`=tmpdir、**与 cwd 无关**，故 cwd≠tmpdir
       **不**重新引入污染。**透传调用方环境**（不做 env-scrub，决策P5.2-4），且**不透传 model**；
    3. **解析产物**：成功（exit 0）→ stdout 末行即产物 `.md` 路径（convert.py 把 backend 日志全
       导 stderr、stdout 只留路径行）→ `read_text(errors="replace")`（容错口径，P5.0-16）；
    4. **收图（P5.2.1）**：在读出产物 md 文本的**同一 with 块内**（temp 销毁前）扫描图片引用、
       按安全闸收集字节、编号、重写引用为 `images/<stem>/<stem>-<n>.<ext>`，返回 `ConvertResult`；
    5. exit≠0（全后端耗尽 / skill 不支持的格式 / 文件不存在）→ raise `ConvertError`（带 skill stderr）。

    `html_charset` / `html_base_url` / `html_extract`（P4.31 §4）：只对 HTML 有意义，透传为 skill 的
    `--html-charset` / `--html-base-url` / `--html-extract`。网址导入的出处记录给出前两项；`html_extract="off"`
    即「保留整页」。其它格式不传，命令行与以前逐字节相同。

    **不**承诺字节确定性（决策P5.2-4）：输出随 mineru/marker/pypdf 版本、输入结构、及外部后端
    是否启用 LLM 增强而变——它是**源**、非可重建派生物。
    """
    script = _skill_convert_script()
    run_cwd = str(cwd or Path.cwd())  # Path 永真，None → Path.cwd()（决策P5.2-12：cwd=KB root）。
    with tempfile.TemporaryDirectory(prefix="guanlan-convert-") as tmp:
        tmp_root = Path(tmp).resolve()
        staged = tmp_root / src.name  # 绝对路径；产物落 tmp（决策P5.2-10）。
        shutil.copyfile(src, staged)
        cmd = [sys.executable, str(script), str(staged), "--backend", backend]
        timeout = _mineru_timeout(Path(run_cwd))
        if timeout is not None:
            cmd += ["--wait", str(timeout)]
        if src.suffix.lower() in (".html", ".htm"):
            if html_charset:
                # `--opt=值` 一个参数：字符集来自服务器响应头，以 `-` 开头的值分开传会被 argparse 当成选项
                cmd.append(f"--html-charset={html_charset}")
            if html_base_url:
                cmd.append(f"--html-base-url={html_base_url}")
            if html_extract != "auto":
                cmd += ["--html-extract", html_extract]
        returncode, stdout, stderr = _run_converter(
            cmd,
            cwd=run_cwd,  # KB root，绝非 tmpdir（决策P5.2-12）；透传环境、不透传 model（决策P5.2-4）。
            progress=progress,
        )
        if returncode != 0:
            raise ConvertError((stderr or "").strip() or "skill convert.py 非零退出。")
        lines = [ln for ln in stdout.splitlines() if ln.strip()]
        if not lines:
            raise ConvertError("skill convert.py 成功退出但未输出产物路径。")
        produced = Path(lines[-1].strip())
        if not produced.is_file():
            raise ConvertError(f"skill 报告的产物路径不存在：{produced}")
        md_text = produced.read_text(encoding="utf-8", errors="replace")
        # 图片字节必须在 TemporaryDirectory 销毁前读入（决策P5.2.1-4）。
        result = _collect_and_rewrite_images(
            md_text, produced_md=produced, tmp_root=tmp_root, stem=stem
        )
        # 实际生效的后端只在 stderr 里（stdout 只留产物路径）；读不到 → None、调用方不写该字段。
        return replace(result, backend=parse_backend_marker(stderr))


def _default_origin(src: Path, root: Path) -> str:
    """默认 origin 口径（决策P5.2-11）：取**转换前**用户原始 `src`，绝不取 temp staged / 产物路径。

    `src` resolve 为绝对路径后：**库内→相对库根 posix 路径**（可移植、随库迁移仍有效）、
    **库外（常态）→resolved 绝对路径字符串**。`--origin` 显式给定时覆盖此默认。
    """
    resolved = src.expanduser().resolve()
    try:
        return resolved.relative_to(root).as_posix()
    except ValueError:
        return str(resolved)


def run_convert(
    src: str | Path,
    *,
    root: Path,
    name: str | None = None,
    origin: str | None = None,
    overwrite: bool = False,
    dry_run: bool = False,
    do_ingest: bool = False,
    backend: str = "auto",
) -> int:
    """命令壳 + 退出码：算 slug → 早存在性预检 → 转换+收图 → 文本准入 → provenance → 落 raw/（md +
    `images/`，或 `--dry-run` 打印）→（可选）串联 ingest。所有用法/转换错误 → `EXIT_USAGE`（决策P5.2-7）。

    落盘顺序「图先换、md 末步提交」（决策P5.2.1-9）：先把图写 staging、rename 换 `raw/images/<slug>/`
    （旧图存 `.bak`），**最后**经 `atomic_write_raw` 提交 md——故任何成功落盘的新 md 永不指向缺失图片；
    md 提交失败则从 `.bak`/`rmtree` 回滚图目录。图片/md 落盘 IO 失败均由本壳转 `EXIT_USAGE`（镜像
    `graph_entrypoint`，不外抛 traceback，决策P5.2.1-10）。
    """
    if dry_run and do_ingest:  # 互斥：dry-run 没落源，无可 ingest（决策P5.2-8）。
        print("`--dry-run` 与 `--ingest` 互斥（dry-run 未落源、无可 ingest）。", file=sys.stderr)
        return EXIT_USAGE

    src_path = Path(src).expanduser()
    if not src_path.is_file():
        print(f"输入文件不存在：{src}", file=sys.stderr)
        return EXIT_USAGE
    if src_path.suffix.lower() == ".md":  # 已是 markdown，不必 convert（决策P5.2-2）。
        print(
            f"{src} 已是 .md——直接 `guanlan ingest`（或 Web 投喂/晋级），不必 convert。",
            file=sys.stderr,
        )
        return EXIT_USAGE

    # provenance 必须在 staging 之前就捕获原始 src（决策P5.2-11）。
    origin_value = (origin or "").strip() or _default_origin(src_path, root)

    # 先算 target/slug（与转换无关，可提前；坏名快失败，决策P5.2.1-6）。
    try:
        target = safe_raw_target(root, name if name is not None else src_path.stem)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    stem = target.stem

    # 早存在性预检（默认不覆盖、非 dry-run → 连转换/收集都不跑，快失败，决策P5.2.1-6）。
    if target.exists() and not overwrite and not dry_run:
        print(
            _RAW_EXISTS_MSG.format(name=target.name),
            file=sys.stderr,
        )
        return EXIT_USAGE

    try:
        result = convert_to_markdown(src_path, stem=stem, backend=backend, cwd=root)
    except ConvertError as exc:
        print(f"转换失败：{exc}", file=sys.stderr)
        print(
            "提示：高保真后端可 `uv tool install -U mineru`（MinerU 4）或 `pip install marker-pdf`；"
            "纯文本兜底 `pip install pypdf`（仅 PDF）。",
            file=sys.stderr,
        )
        return EXIT_USAGE

    try:
        check_text_admission(result.markdown)  # 空/超限/控制字符 → ValueError（决策P5.2-6）。
        content = apply_origin(result.markdown, origin_value)  # provenance（YAML 安全、绝不裸拼）。
        if result.backend:  # 解析出身留痕；读不到标记就不写（P5.2 §B′）。origin 在前、parsed_by 在后。
            content = apply_parsed_by(content, result.backend)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE

    nimg = len(result.images)

    if dry_run:  # 转换 + 收集 + 重写照跑，但 raw/（含图片）零写：打印重写后 md 供人审（决策P5.2.1-7）。
        print(content, end="" if content.endswith("\n") else "\n")
        if nimg:
            print(
                f"含 {nimg} 张图片，--dry-run 未落盘；引用已重写为 images/{stem}/{stem}-N.ext。",
                file=sys.stderr,
            )
        if result.skipped:
            print(f"另有 {result.skipped} 处图片引用未准入、原样保留。", file=sys.stderr)
        if result.doc_refs:
            print(_DOC_REFS_MSG.format(n=result.doc_refs), file=sys.stderr)
        return EXIT_OK

    # 落图（staging-swap），随后 md 末步提交（决策P5.2.1-9）。须动图目录 = 有新图，或 overwrite 且旧图
    # 目录残留——后者是**无图覆盖**：新 md 不再引用本地图，旧 images/<slug>/ 必须一并清掉，否则旧图仍被
    # 服务/进后续快照/ingest（决策P5.2.1-6 整盘替换语义补全）。
    real = _images_dir(target)
    need_swap = bool(result.images) or (overwrite and real.exists())
    bak: Path | None = None
    if need_swap:
        try:
            bak = _stage_and_swap_images(target, result.images)
        except OSError as exc:  # 写 staging 字节失败 → real/旧 md 原封不动（决策P5.2.1-10）。
            print(f"写 raw/images 失败：{exc}", file=sys.stderr)
            return EXIT_USAGE

    try:
        code = atomic_write_raw(target, content, overwrite)  # 末步提交 md（权威写 + 不覆盖门禁）。
    except OSError as exc:  # 落盘 IO 失败 → 回滚图目录、EXIT_USAGE，不外抛 traceback（镜像 graph）。
        if need_swap:
            _rollback_images(target, bak)
        print(f"写 raw/ 失败：{exc}", file=sys.stderr)
        return EXIT_USAGE
    if code != EXIT_OK:  # 罕见 TOCTOU 抢建（早预检已挡常态）→ 回滚图目录，旧态完整复位。
        if need_swap:
            _rollback_images(target, bak)
        if code == EXIT_USAGE:
            print(
                _RAW_EXISTS_MSG.format(name=target.name),
                file=sys.stderr,
            )
        return code
    if bak is not None:  # 提交成功 → 清旧图 .bak。
        shutil.rmtree(bak, ignore_errors=True)
    if need_swap and not result.images:  # 无图覆盖：不留空的 images/<slug>/（仅当确为空才删）。
        with contextlib.suppress(OSError):
            real.rmdir()

    nbytes = target.stat().st_size  # 实际落盘字节（UTF-8），免二次 encode 大字符串。
    receipt = f"✓ 已写 raw/{target.name}（origin: {origin_value}，{nbytes} 字节"
    if nimg:
        receipt += f"，{nimg} 张图片 → raw/images/{stem}/"
    print(receipt + "）。")
    if result.skipped:
        print(
            f"  注：另有 {result.skipped} 处图片引用未准入、原样保留（远程/越界/非图片）。",
            file=sys.stderr,
        )
    if result.doc_refs:
        print("  注：" + _DOC_REFS_MSG.format(n=result.doc_refs), file=sys.stderr)
    if overwrite:
        print(
            "  注：覆盖了已被引用的源可能让 wiki 页失真，建议覆盖后重 `ingest` + `check`。",
            file=sys.stderr,
        )

    if do_ingest:  # 便利串联：用 ingest 自身默认 model（convert 不透传 model，决策P5.2-4）。
        rel = f"raw/{target.name}"
        print(f"→ 串联 ingest {rel}……")
        return run_ingest(rel, root=root)
    return EXIT_OK


def convert_entrypoint(
    root_dir: str | Path,
    *,
    src: str,
    name: str | None,
    origin: str | None,
    overwrite: bool,
    dry_run: bool,
    do_ingest: bool,
    backend: str,
) -> int:
    """`guanlan convert` 的单一落地：校验**可写**库根 → run_convert。零 LLM、宿主写 `raw/`。"""
    try:
        root = require_kb_root(root_dir, writable=True)
    except GuanlanError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code
    return run_convert(
        src,
        root=root,
        name=name,
        origin=origin,
        overwrite=overwrite,
        dry_run=dry_run,
        do_ingest=do_ingest,
        backend=backend,
    )


def main(argv: list[str] | None = None) -> int:
    """`python -m guanlan.convert` 入口（与 `guanlan convert` 共享 convert_entrypoint）。"""
    parser = argparse.ArgumentParser(
        prog="python -m guanlan.convert",
        description="多格式转 markdown 并落 raw/（复用 pdf-to-markdown skill，脚本零 LLM）。",
    )
    parser.add_argument("-C", "--dir", default=".", help="知识库根目录（默认当前目录）")
    parser.add_argument("src", help="待转换的文件（PDF/DOCX/PPTX/XLSX/HTML/图片…）")
    parser.add_argument("--name", default=None, help="覆盖目标 slug（默认取原件 stem）")
    parser.add_argument("--origin", default=None, help="显式出处（默认 = 转换前原始 src 路径）")
    parser.add_argument(
        "--overwrite", action="store_true", help="同名 raw/ 已存在时显式覆盖（默认不覆盖）"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="只把转换结果打到 stdout，raw/ 零写（人审预览）"
    )
    parser.add_argument(
        "--ingest", action="store_true", help="转换成功后串联 `ingest raw/<slug>.md`（默认关）"
    )
    parser.add_argument(
        "--backend", choices=_BACKENDS, default="auto", help="转换后端（透传 skill，默认 auto）"
    )
    args = parser.parse_args(argv)
    return convert_entrypoint(
        args.dir,
        src=args.src,
        name=args.name,
        origin=args.origin,
        overwrite=args.overwrite,
        dry_run=args.dry_run,
        do_ingest=args.ingest,
        backend=args.backend,
    )


if __name__ == "__main__":
    raise SystemExit(main())
