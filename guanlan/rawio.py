"""写 `raw/` 的 transport-neutral 归口（P5.2，从 `web/rawfeed.py` 抽出）。

「投喂 / 晋级 / CLI convert」三条入口必须共用**同一套** slug / 文本准入 / provenance /
原子写规则，否则两处漂移（安全敏感 + provenance 不一致）。故把这些**无状态原语**沉到本
模块，**两类契约分明**（决策P5.2-6，关键）：

- **校验 / 变换纯函数 → `raise ValueError`**（非 HTTPException）：`raw_slug` /
  `normalize_basename` / `safe_raw_target` / `check_text_admission` / `apply_origin`。
  它们都在**入队之前**跑——web 薄壳（`web/rawfeed.py`）把 `ValueError` 包成
  `HTTPException(400)`，CLI（`convert.py`）映射 `EXIT_USAGE`，**不经 JobQueue worker 的
  退出码归一**。
- **`atomic_write_raw(target, content, overwrite) -> int` → 仍返回退出码、绝不抛
  `ValueError`**（决策P5.2-6 关键）：它在**串行 worker turn 内**复检覆盖语义——同名已
  存在且无 `overwrite` → 返回 `EXIT_USAGE`；落盘 IO 异常（`OSError`）**继续向上抛**。
  为何独不 raise：web 把它当 JobQueue 作业 thunk 跑，worker 只认**返回的 exit_code**
  （`EXIT_USAGE`→409「已存在」、`EXIT_AGENT_ERROR`→500「写盘失败」）；若也改成 raise，
  worker 会把异常归一成 agent error，409 退化成 500，破 P4.6「零行为变更」硬门。

`atomic_write_raw` 的 tmp+`os.replace` 落盘骨架抽成两支公共原语（无门禁、允许覆盖、覆盖保留原权限位、
只避免半写、不 raise `ValueError`）：**`atomic_write_bytes(target, data)`** 逐字节底座、
**`atomic_write_text(target, content)`** 是其 UTF-8 文本外壳。既是 `atomic_write_raw` 的底座，也供
`wiki/` + `.trash/` 的确定性写复用——`remove`/`reindex`/`provenance` 走文本壳，`fmrepair`（CRLF 保真）
与 `gate` 回滚（原字节）走字节底座——单一实现，杜绝多处落盘规则漂移。

写是逐字节的，读也必须逐字节，否则"读→改→写"会静默改用户行尾。故本模块另备读侧与重组原语：
**`read_text_verbatim`**（`atomic_write_text` 的对偶，不做换行归一）、**`detect_eol` / `split_eol_lines`**
（拆行改行再拼回时保原 EOL）、**`dump_frontmatter`**（重序列化 frontmatter 的单一归口，块按原 EOL 出、
body 逐字不动）。三支合起来保证 CRLF 页过一遍 `reindex`/`remove`/`audit` 后仍是 CRLF。

本模块不含任何路由 / 可变状态，故可独立单测、与 web 解耦；`web/rawfeed.py` 保留薄壳
re-export 旧名（`_raw_slug` / `_normalize_basename` / …）并把校验 `ValueError` 包成
`HTTPException(400)`，字节行为不变。
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import tempfile
import unicodedata
from pathlib import Path, PurePosixPath

import yaml

from .errors import EXIT_OK, EXIT_USAGE
from .pages import is_link, is_wiki_file, split_frontmatter

# 文件名 stem 的 UTF-8 字节上限：Linux 文件名按字节计 255，还要留出 `-<序号>`、`.<名>.source.json`、
# 任务清单 `<时间戳>-…json` 的余量。下载命名与一键入库的 sample 共用（`cap_utf8`）。
NAME_STEM_MAX_BYTES = 180


def cap_utf8(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节截短、不切坏字符，去掉截断处留下的 `-` / `.`。"""
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    return data[:max_bytes].decode("utf-8", errors="ignore").rstrip("-.")


def sha256_file(path: Path) -> str | None:
    """分块读、流式哈希（文件可达 256 MiB，不整读进内存）；读不到 → None。下载器与一键入库共用。"""
    h = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


MAX_RAW_BYTES = 5 * 1024 * 1024  # 投喂正文大小上限（默认 5 MiB），防误粘巨量文本。

# 已知非-md 扩展名拒绝列表（命中即 400，挡多格式误投，与 P5 边界一致）。判定用
# `Path(规范化 basename).suffix.lower() in _RAW_REJECT_EXTENSIONS`——**不**用朴素
# `suffix != ".md"`，以免误杀 `GPT-4.5 笔记`（suffix `.5 笔记`）、`v1.2` 等带点标题（决策P4.1-4）。
_RAW_REJECT_EXTENSIONS = frozenset(
    {".txt", ".pdf", ".docx", ".doc", ".html", ".htm", ".rtf", ".epub"}
)

# 混淆字符规范化映射表（决策P4.1-4）：大模型常给文件名夹带 ASCII 外的同形/排版字符，直接
# 交给 slug 的"其余→`-`"会劣化成 `-` 串（`"X"` → `-X-`）。故先 NFKC 折全角/兼容字符，再过本表
# 处理 NFKC 不覆盖的排版符号。键是 unicode 序数（str.translate 要求），值为替换串或 None（删除）。
# 只作用于**文件名**；正文 `content` 永远按 UTF-8 原样写盘（未加工源保真）。
_RAW_NAME_FOLDMAP: dict[int, str | None] = {
    # 各类引号 → 删除（不留 `-`，避免 `"X"` 变 `-X-`）。
    **{ord(c): None for c in '"\'“”‟„«»‘’‚‛‹›「」『』`'},
    # 各类破折号 / 连接号 / 波浪号 → 单个 `-`（`～` 已被 NFKC 折成 `~`，一并收）。
    **{ord(c): "-" for c in "—–―‒~"},
    # 省略号 → 删除（注：NFKC 已把 `…` 展成 `...`，本项仅兜未展开者）。
    ord("…"): None,
    # NFKC 不覆盖的零宽空白 → 普通空格（随后 slug 收敛成 `-`；NBSP/全角空格已由 NFKC 折成空格）。
    **{ord(c): " " for c in "​﻿"},
}

# slug：保留 CJK/字母/数字/`-`/`_`/`.`（`\w` 在 str 正则下含 CJK），其余（含空格）成 `-`；折叠连续 `-`。
_RAW_SLUG_STRIP = re.compile(r"[^\w.\-]+")
_RAW_SLUG_DASHES = re.compile(r"-{2,}")


def raw_slug(stem: str) -> str:
    """把 basename（去后缀）收敛为安全 slug；首尾 `-`/`.`/空白剥净。

    首尾 `.` 一并剥净：杜绝盘上落出隐藏文件（`.foo` → `foo`）或双点（`notes.` → `notes`）；
    内部点保留（`v1.2` 不变），故带点标题仍保真。

    先做 NFC（#201）：NFD 写法里的组合符号（重音、浊点，类别 Mn）不算词字符，不先合成就会被换成 `-`——
    `résumé` 落成 `re-sume`、`がっこう` 落成 `か-っこう`，同一个名字按两种写法得到两个页名。已有库里按旧算法
    建的页由 `source_page_stems` 的兼容候选认回（`legacy_raw_slug`），不批量改名。
    """
    return legacy_raw_slug(unicodedata.normalize("NFC", stem))


def legacy_raw_slug(stem: str) -> str:
    """#201 之前的 `raw_slug`（不做 NFC）。**只用于认回旧页**：NFD 文件名在旧算法下得到的页名。"""
    return _RAW_SLUG_DASHES.sub("-", _RAW_SLUG_STRIP.sub("-", stem)).strip("-.")


def same_name_key(name: str) -> str:
    """判断两个 slug / 文件名「是不是同一个」时用的比较键：Unicode NFC 规范化（#197）。

    只用于比较，**不改盘上名字**：已有库的 `raw/` 与 source 页名照旧。`é` 可写成一个码位（NFC）或
    `e` + 组合重音两个码位（NFD）；macOS 文件系统把两种写法当同一个文件，Linux 当两个——不规范化就比，
    原件来自 Linux / 网络盘时，同一个名字会被判成两个，撞车与 slug 冲突都查不出来。
    用 NFC 而非 NFKC：文件系统只认标准等价，全角 `Ａ` 与半角 `A` 在盘上是两个文件，不该判成同一个。
    """
    return unicodedata.normalize("NFC", name)


def find_source_page(sources_dir: Path, raw_stem: str, raw_rel: str | None = None) -> Path | None:
    """按 raw 文件名 stem 定位其 source 摘要页路径；容忍 `.`/`-` 归一分歧，无则 None。

    `raw_slug` **保留内部点**（`1.示例报告` 原样），而 ingest Agent 按「kebab-case（同源文件名）」
    命名摘要页时，常把开头枚举序号的点写成横杠（落成 `1-示例报告`）。两边对这个点处理不一致，会让
    「同名 source 页存在 = 已收录」的纯读判定（`web._list_raw`）与 `raw_digest` stamp 定位
    （`ingest._stamp_source_digest`）都认不出**其实已建好**的页——表现为长期「未收录」+ 无指纹。
    故：① 先按确定性 `raw_slug` 精确命中（保点形）；② 未命中再把点折成横杠退一步认 kebab 形；
    ③ 再未命中就按 **raw 文件名逐字**认——批量导入建的桩页常直接用原文件名（保留 `“”`、空格等
    `raw_slug` 会折掉的字符），前两步都认不出，实测一个千页级库有 145 篇因此被误判「未收录」、摄入后
    `raw_digest` 也 stamp 不上。回退都仍按文件名精确 stat、不扫目录，把误配面压到最小；逐字形以 `.`
    开头时不认（不把隐藏文件当页）。
    """
    for stem, legacy in _claim_candidates(raw_stem):
        page = sources_dir / f"{stem}.md"
        if is_wiki_file(sources_dir.parent, page) and (not legacy or _digest_names_raw(page, raw_stem, raw_rel)):
            return page
    return None


def linked_source_page(sources_dir: Path, raw_stem: str) -> Path | None:
    """`find_source_page` 因链接而认不到的摘要页：`wiki/sources/` 自身或某个候选页是链接 → 返回它，否则 None。

    撤回用：只移走原文会留下没有原文的链接页，须先让人换成普通文件。旧算法形要读内容才能确证，不算。
    """
    if is_link(sources_dir):
        return sources_dir
    pages = (sources_dir / f"{stem}.md" for stem, legacy in _claim_candidates(raw_stem) if not legacy)
    return next((p for p in pages if is_link(p)), None)


def raw_ingest_status(root: Path) -> list[tuple[Path, bool]]:
    """列 `root/raw/*.md`（顶层普通文件、按名排序）及其是否「已收录」（有对应 source 页，判据 `find_source_page`）。

    Web 补录列表（`web.helpers._list_raw`）与 Web 体检的「待入库」（P4.34）共用此一处判据，免两边分叉。
    """
    sources = Path(root) / "wiki" / "sources"
    return [
        (path, find_source_page(sources, path.stem, f"raw/{path.name}") is not None)
        for path in sorted((Path(root) / "raw").glob("*.md"))
        if path.is_file()
    ]


def _claim_candidates(raw_stem: str) -> list[tuple[str, bool]]:
    """`find_source_page` / `source_identity` 认领用的候选：`_page_stem_candidates` 再加按 NFD 推的旧算法形。

    调用方给的 stem 未必是盘上的写法：macOS 上用户按 NFC 键入 `raw/x/résumé.md`，盘上存的却是 NFD，
    旧算法当年按 NFD 建的页叫 `re-sume`，只按键入形推不出来。按 NFD 再推一遍、照样要 `raw_digest` 确证。
    health 反查用盘上真名，不需要这一步，所以不进 `source_page_stems`。
    """
    out = _page_stem_candidates(raw_stem)
    seen = {stem for stem, _legacy in out}
    old = legacy_raw_slug(unicodedata.normalize("NFD", raw_stem))
    if old:
        out += [(f, True) for f in _slug_forms(old) if f not in seen]
    return out


def source_page_stems(raw_stem: str) -> tuple[str, ...]:
    """一篇 raw 的 source 页可能叫的 stem，按 `find_source_page` 的认领优先序：精确 slug → kebab 形 → 逐字
    → 旧算法形（#201）。

    正反两向的**单一归口**：`find_source_page`（raw → 页）按序 stat；`health.source_without_raw`
    （页 → raw）拿全体 raw 的这组 stem 反查。两边若各写一套容错，就会出现「ingest 认它已收录、
    health 却说它没原文」的口径漂移。slug 为空 → 空元组。

    旧算法形只在 NFD 文件名上与新形不同（`re-sume` ↔ `résumé`）。它丢了组合符号，可能与**别的**资料的新页名
    相同（NFD `café` 的旧形 `cafe` 恰是 `cafe.md` 的页），所以 `find_source_page` 认领它时还要求该页的
    `raw_digest` 指向的就是这一篇（`_digest_names_raw`；给了完整路径就比路径）；health 只问「这张页有没有原文」，不判归属，照单全收。
    """
    return tuple(stem for stem, _legacy in _page_stem_candidates(raw_stem))


def _slug_forms(slug: str) -> list[str]:
    """slug 与其 kebab 形（`.` 折成 `-`，Agent 常把枚举序号的点写成横杠）。"""
    forms = [slug]
    dashed = _RAW_SLUG_DASHES.sub("-", slug.replace(".", "-")).strip("-.")
    if dashed and dashed != slug:
        forms.append(dashed)
    return forms


def _page_stem_candidates(raw_stem: str) -> list[tuple[str, bool]]:
    """(stem, 是否旧算法形)，按认领优先序、去重。"""
    slug = raw_slug(raw_stem)
    if not slug:
        return []
    out: list[tuple[str, bool]] = [(f, False) for f in _slug_forms(slug)]
    if not raw_stem.startswith("."):
        out.append((raw_stem, False))
    old = legacy_raw_slug(raw_stem)
    if old:
        out += [(f, True) for f in _slug_forms(old)]
    seen: set[str] = set()
    uniq = []
    for stem, legacy in out:
        if stem not in seen:
            seen.add(stem)
            uniq.append((stem, legacy))
    return uniq


def _digest_names_raw(page: Path, raw_stem: str, raw_rel: str | None = None) -> bool:
    """页的 `raw_digest` 是否指向这一篇——旧算法形认领的归属确证（按 NFC 比）。

    给了 `raw_rel`（相对库根，`raw/…`）就比完整路径：不同目录里同名的两篇 NFD 文件不会认领彼此的旧页（#203）；
    只有 stem 的调用方退回比文件名。没有或读不出 `raw_digest` → False（宁可认不出、显示未收录，也不认错页）。
    """
    from .pages import load_page
    from .provenance import RAW_DIGEST_KEY, parse_digest_value

    try:
        meta, _body = load_page(page)
    except OSError:
        return False
    parsed = parse_digest_value((meta or {}).get(RAW_DIGEST_KEY))
    if parsed is None:
        return False
    # 按 `same_name_key` 比：macOS 上按 NFC 键入的路径与盘上 NFD 名是同一个文件，指纹里记的可能是另一种写法
    if raw_rel is not None:
        return same_name_key(parsed[0]) == same_name_key(raw_rel)
    return same_name_key(PurePosixPath(parsed[0]).stem) == same_name_key(raw_stem)


def source_identity(sources_dir: Path, raw_stem: str, raw_rel: str | None = None) -> str:
    """这篇 raw 的 source 页身份（slug）：通常就是 `raw_slug`；新名页还不存在、而旧算法形的页确证属于它时，
    是那个旧名（#201）。撞名检查用它比，旧页被另一篇资料的新名命中时才查得出来。"""
    slug = raw_slug(raw_stem)
    legacy = [stem for stem, is_legacy in _claim_candidates(raw_stem) if is_legacy]
    if not legacy:  # 文件名里没有可分解字符：没有旧算法形，身份就是新名，不必 stat（撞名检查对全部 raw 逐篇调）
        return slug
    wiki = sources_dir.parent
    if any(is_wiki_file(wiki, sources_dir / f"{f}.md") for f in _slug_forms(slug)):
        return slug
    for stem in legacy:
        page = sources_dir / f"{stem}.md"
        if is_wiki_file(wiki, page) and _digest_names_raw(page, raw_stem, raw_rel):
            return stem
    return slug


def source_identity_keys(sources_dir: Path, raw_stem: str, raw_rel: str | None = None) -> frozenset[str]:
    """撞名比较用的键集（`same_name_key` 后、去空）：`raw_slug` 与 `source_identity` 两个都算。

    只比 `source_identity` 不够：NFD `café` 的身份是旧名 `cafe` 时，另一篇 NFC `café` 的新名 `café` 与它的
    `raw_slug` 相同、`find_source_page` 也会先认新名页——两篇其实会抢同一张页，单比身份就漏报。"""
    return frozenset(
        same_name_key(s) for s in (raw_slug(raw_stem), source_identity(sources_dir, raw_stem, raw_rel)) if s
    )


def normalize_basename(name: str) -> str:
    """剥目录成分 → NFKC + 混淆字符映射 + 剥首尾空白（投喂 raw/ 与上传 workspace/ 同一归口）。

    单一来源杜绝两处文件名清洗规则漂移（安全敏感）：`safe_raw_target` / `_safe_workspace_target`
    都先调它再各自处理后缀（raw 强制 `.md`、workspace 保留原扩展名）。
    """
    base = Path(name).name  # 剥掉任何目录成分，杜绝 ../、绝对路径、子目录穿越。
    return unicodedata.normalize("NFKC", base).translate(_RAW_NAME_FOLDMAP).strip()


def safe_raw_target(root: Path, name: str) -> Path:
    """把用户给的文件名/标题解析为 `<kb>/raw/<安全名>.md`（决策P4.1-4，与 `_safe_wiki_file` 并列）。

    判定顺序须钉死：① 剥目录 → ② NFKC + 映射表规范化 + **剥首尾空白** → ③ 基于**规范化 basename**
    取 `suffix.lower()`（命中拒绝列表即 `ValueError`；`.md` 视作已带后缀、归一小写）→ ④ slug → ⑤ 强制 `.md`
    → ⑥ resolve 越界校验。规范化在取 suffix **之前**：否则全角点 `x．PDF` 会漏成 `x.PDF.md`。
    步骤 ② 必须 `.strip()`：尾随空白会让 `Path("foo.MD ").suffix == ".MD "`（带空格）逃过 `.md`
    归一、落成 `foo.MD.md`（大写双后缀）；剥净后 `foo.MD` → `.md` 归一 → `foo.md`。

    校验失败一律 `raise ValueError`（薄壳/命令层各自映射 HTTP 400 / EXIT_USAGE，决策P5.2-6）。
    """
    normalized = normalize_basename(name)  # ①剥目录 + ②NFKC + 映射 + 剥空白（共用归口）
    suffix = Path(normalized).suffix.lower()  # ③ 基于规范化 basename
    if suffix in _RAW_REJECT_EXTENSIONS:
        raise ValueError(f"投喂只收 .md 文本；拒绝扩展名 {suffix}。")
    # `.md`（大小写不敏感）视作已带后缀，剥掉再补归一的小写 `.md`（免盘上混入 .MD）。
    stem = normalized[: -len(suffix)] if suffix == ".md" else normalized
    slug = raw_slug(stem)  # ④
    if not slug:
        raise ValueError("文件名经规范化后为空，请改名。")
    safe = f"{slug}.md"  # ⑤
    raw = (root / "raw").resolve()
    target = (raw / safe).resolve()  # ⑥ 纵深防御：理论上 ① 已挡住，仍校验落点。
    try:
        target.relative_to(raw)
    except ValueError:
        raise ValueError(f"路径越界（须在 raw/ 内）：{name}") from None
    return target


def check_text_admission(content: str) -> None:
    """投喂 / 晋级 / convert 共用的文本闸（决策P4.1-5 / P4.6-4）：空 / 超限 / NUL / 控制字符 → `ValueError`。

    三条入口过**同一道闸**，杜绝二进制 / 超大 / 含控制字符的 `.md` 混进 `raw/`。
    """
    if not content.strip():  # 空正文
        raise ValueError("正文不能为空。")
    if len(content.encode("utf-8")) > MAX_RAW_BYTES:
        raise ValueError(f"正文超过 {MAX_RAW_BYTES} 字节上限。")
    # 拒 NUL / `\t\n\r` 以外的 C0 控制字符（判二进制 / 垃圾）。
    if "\x00" in content or any(c < " " and c not in "\t\n\r" for c in content):
        raise ValueError("raw/ 只收文本素材；检测到 NUL/控制字符。")


PARSED_BY_KEY = "parsed_by"  # 解析后端留痕键（P5.2 §B′，见 docs/backlog/notes/sag-2026-09-反向评审.md §1.B）


def _insert_meta_key(text: str, key: str, value: str, *, bad_block: str) -> str:
    """把 `key: value` 按 provenance 规则注入 frontmatter 的**单一归口**。返回归一后的内容。

    `apply_origin` / `apply_parsed_by` 两处共用，杜绝四分支逻辑两处漂移；`bad_block` 是各自的
    报错文案（同一种损坏，两条调用路径对用户说的话不同）。四分支见 `apply_origin` 的 docstring。

    **块按原 EOL 重出**（`eol=detect_eol(text)`，同 `remove._drop_slug_from_page` /
    `provenance.stamp_raw_digest`）：不传则 CRLF 源会被切成「块 LF + 正文 CRLF」的混合体，且**已有
    的 CRLF frontmatter 块会被静默改成 LF**——正是本模块开篇「读→改→写不许静默改用户行尾」要挡的。
    """
    eol = detect_eol(text)
    block, body = split_frontmatter(text)
    if block is None:  # ① 无块（含未闭合）→ 新建块、原文作 body
        return dump_frontmatter({key: value}, text, eol=eol)
    try:
        meta = yaml.safe_load(block)
    except yaml.YAMLError:
        raise ValueError(bad_block) from None
    if meta is None:
        meta = {}  # 空块（`---\n---` / 纯空白 / `null`）→ 视作空映射、插入键（非坏块）
    elif not isinstance(meta, dict):  # ④ 非 mapping（list / 标量）
        raise ValueError(bad_block)
    if key in meta:  # ③ 已有该键 → 永久保留、忽略传入值
        return text
    meta[key] = value  # ② 缺键 → 插入、重序列化（body 逐字保留）
    return dump_frontmatter(meta, body, eol=eol)


def apply_parsed_by(text: str, backend: str) -> str:
    """把**实际生效的转换后端**记进 frontmatter `parsed_by`（P5.2 §B′）。返回归一后的内容。

    为什么要记：`convert` 的分层兜底（mineru→marker→python）质量差一个数量级，而 `raw/` 不可变、
    wiki 层从它长出来——不留痕就**没有任何字段能回答"这库里哪些页建在降级文本上"**。它与 `origin`
    （来自哪个文件）、`raw_digest`（建自哪个版本）同属 provenance 家族，是其中"**怎么来的**"那一格。

    三条边界（评审收敛）：**只记最终 backend**（不记降级链路 / 失败原因 / 状态机）；**读不到标记就
    不写该字段、绝不猜**（见 `convert.parse_backend_marker`）；**对 `check` 不可见**——`check` 只扫
    `wiki/`，`raw/` 上的键本就不参与校验，此处不必额外开口子。已有 `parsed_by` → 保留原值（同
    `apply_origin` ③ 分支：晋级/覆盖不重载它表达"改写解析出身"）。
    """
    return _insert_meta_key(
        text, PARSED_BY_KEY, backend, bad_block="frontmatter 损坏或非键值映射，无法记录解析后端。"
    )


def apply_origin(text: str, origin: str) -> str:
    """按 provenance 规则把 `origin` 注入 frontmatter（决策P4.6-10）。返回归一后的内容。

    确定性、**复用 `split_frontmatter`**（非裸插一行），四分支：① **无块**（含未闭合块——
    `split_frontmatter` 对二者都返回「无块」、不可区分，均按本支处理）→ 新建 `---` 块前置、
    **原文逐字作 body**；② **有闭合块、得 mapping 且缺 `origin`** → 插入 `origin` 键、重序列化；
    ③ **有块且已有 `origin`** → **永远保留 parsed 自带值、忽略传入 origin**（`overwrite` 专表
    「覆盖同名 raw/ 文件」、不重载它表达「覆盖 origin」）；④ **有闭合块但 `yaml.safe_load`
    不可解析 / 非 mapping（list/标量）** → `ValueError`（不静默当 body、不插坏块）。

    `origin` 一律作 YAML 标量经 `yaml.safe_dump` 写入，**绝不裸拼** `origin: <值>`——否则含
    `:`、引号、`#`、换行、前后空白的出处会生成坏 frontmatter（决策P4.6-10）。
    """
    return _insert_meta_key(
        text,
        "origin",
        origin,
        bad_block="parsed frontmatter 损坏或非键值映射，请在可写会话修正后再晋级。",
    )


def _preserve_metadata(tmp: str, target: Path) -> None:
    """覆盖既有文件前，把 tmp 的**权限位 + 属主（uid/gid）**对齐目标现值（best-effort，不阻断写）。

    `os.replace` 换入的是 `mkstemp` 的新 inode（`0600`、属主=写进程），会丢掉被覆盖文件原 inode 的
    元数据，与被替换的就地 `Path.write_bytes`/`write_text`（改原 inode、保 mode+uid/gid）不符：
    - **权限位**：不回填则既有 `0644` 页无声窄化到 owner-only。
    - **属主**：写进程 uid ≠ 目标属主时（如 root 服务更新用户 KB），文件被改成写进程所有，用户反而失去
      编辑权。故覆盖前 `chown` 回目标 uid/gid。

    目标不存在（新建，如 `.trash/manifest.json`）→ `stat` 抛 → 直接返回、保持 `mkstemp` 默认。`chmod`/
    `chown` 各自 `suppress(OSError)`：非 root 无权把 tmp `chown` 成他人属主时静默跳过（此时旧的就地写也
    无法保留他人属主，行为相当）；Windows 无 `os.chown` → 跳过该步。
    """
    try:
        st = os.stat(target)
    except OSError:
        return  # 目标不存在 → 新建，保持 mkstemp 的 0600 + 写进程属主
    with contextlib.suppress(OSError):
        os.chmod(tmp, st.st_mode & 0o777)
    if hasattr(os, "chown"):  # Windows 无 chown
        with contextlib.suppress(OSError):
            os.chown(tmp, st.st_uid, st.st_gid)


def atomic_write_bytes(target: Path, data: bytes) -> None:
    """字节级原子覆盖写 `target`：同目录临时文件 + `os.replace` 换名。**是本模块所有原子写的字节底座。**

    **只保证「读者永不见半写文件」「写临时文件失败时旧文件原封不动」**——同目录 tmp 落盘、成功后
    `os.replace` 单次换入（同文件系统内原子 rename）；写 tmp 中途 `OSError`（异常 / 磁盘满）→ 清理
    tmp 后**继续上抛**，`target` 原文未触。

    **明确不做**：不 `fsync`（故**不承诺断电后的持久性**）、不加锁、不做 journal / 事务 / 回滚。它
    解决的是「避免部分写入」，**不是**完整 crash recovery（决策见 `docs/backlog/notes/openkb-2026-07-反向评审.md` §1/§2）。

    **atomic-rename 的固有取舍（有意保留，同既有 `atomic_write_raw`）**：`os.replace` 换入的是新 inode，
    故（a）**目标是符号链接时替换的是链接本身、不写穿到 referent**——对本模块所有调用方这更安全：
    `fmrepair`/`provenance` 本就先 `is_symlink()` 拒链接（防写出 KB 外），`remove`/`reindex` 的页/index 若
    为链接，不跟随即杜绝写逃逸（旧的就地 `write_text` 会写穿到 KB 外）；（b）**不保留 ACL / 扩展属性**
    （POSIX ACL 无标准库、`os.*xattr` 在 macOS 本就不可用）——对纯 markdown 页无实义，且原子写通用如此。
    需要写穿链接或保 ACL/xattr 的场景不在本原语职责内。

    **逐字节写入**（`wb`，不做任何编码 / 行尾翻译）：供已自管编码/换行、需字节保真的调用方——
    `fmrepair` 的 CRLF 保真页修复、`gate` 的原字节回滚；`atomic_write_text` 是它按 UTF-8 编码的文本外壳。
    允许覆盖（与 `atomic_write_raw` 的不覆盖门禁语义不同）；`target.parent` 须已存在（`mkstemp` 前置，同
    `Path.write_bytes`）。**覆盖既有文件时保留原权限位 + 属主**（`_preserve_metadata`，best-effort）：否则
    `os.replace` 会把页无声窄化到 `0600` 并改掉 uid/gid；新建文件保持 `mkstemp` 的 `0600` + 写进程属主。
    """
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        _preserve_metadata(tmp, target)  # 覆盖时保留原权限位 + 属主（best-effort）
        os.replace(tmp, target)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def atomic_write_text(target: Path, content: str) -> None:
    """UTF-8 原子覆盖写 `target`（`atomic_write_bytes` 的文本外壳，语义/保证与之相同）。

    `content` 按 UTF-8、**逐字写盘**（不做行尾翻译，等价旧 `newline=""`）：自管 EOL 的调用方（如
    `reindex._join_lines` 按探测 EOL 重组）原样保真，硬编码 `\\n` 的调用方在 POSIX 上字节等同。覆盖保留
    原权限位、写失败旧文件不动、不 fsync/锁/journal——细节见 `atomic_write_bytes`。供 `wiki/` + `.trash/`
    的确定性写（`remove` / `reindex` / `provenance`）替代裸 `Path.write_text`。

    **读回来要改再写回去的调用方必须配 `read_text_verbatim`**，别用 `Path.read_text`——后者做通用换行
    归一，与本函数的逐字写盘不对称，一读一写就把 CRLF 静默抹成 LF（详见 `read_text_verbatim`）。
    """
    atomic_write_bytes(target, content.encode("utf-8"))


def read_text_verbatim(path: Path) -> str:
    """UTF-8 读文本、**不做换行翻译**——`atomic_write_text` 的读侧对偶。

    `Path.read_text` 走通用换行（universal newlines）：`\\r\\n` / 裸 `\\r` 一律归一成 `\\n` 进内存。它自己
    读写成对时无害（`Path.write_text` 又按平台翻译回去），但本模块的写是**逐字节**的——于是
    「`read_text` 读 → 改几行 → `atomic_write_text` 写」这条链净效果是**把整份文件的 CRLF 静默改成 LF**：
    用户在 Windows 上跑一次 `reindex` / `remove` / `audit`，index.md 与内容页会整份改行尾，git 里炸出
    一屏无关 diff。`fmrepair` 早就为此走 `read_bytes` + `atomic_write_bytes`（见其文档 §逐字节 I/O），
    本函数把同一条纪律给到文本层调用方。

    等价于 `path.read_bytes().decode("utf-8")`（`Path.read_text(newline="")` 要 3.13+，本项目 3.10+ 不可用）：
    IO 失败抛 `OSError`、非 UTF-8 抛 `UnicodeDecodeError`，与 `read_text(encoding="utf-8")` 的严格档一致，
    故调用方原有的异常处理无需改动。
    """
    return path.read_bytes().decode("utf-8")


# 真正的行终止符：CRLF / 裸 CR / LF。**刻意不含** `str.splitlines` 额外认的 `\v \f \x1c \x1d \x1e
# \x85 \u2028 \u2029`——那几个在 markdown 里是行内字符，用 `splitlines` 切开再按统一 EOL 拼回去
# 等于把它们静默换成换行（同属"重写时悄悄改用户字节"的一类）。
_EOL_RE = re.compile(r"\r\n|\r|\n")


def detect_eol(text: str) -> str:
    """探测文本行尾，供"拆行→改几行→拼回"的调用方原样重组。无换行 → `"\\n"`。

    取**首个**出现的行尾，而不是"含 `\\r\\n` 即判 CRLF"：后者会让一份 LF 文件里混进的**一个**
    CRLF 把整份文件重写成 CRLF——修 CRLF 丢失反而制造 LF 丢失。首个出现＝"这份文件本来是什么"，
    混合行尾的文件按首行归一（无损保全每行原样需要逐行留 EOL，不在本原语的职责内）。
    """
    match = _EOL_RE.search(text)
    return match.group(0) if match else "\n"


def split_eol_lines(text: str) -> list[str]:
    """按**真实行终止符**切行（不含行尾），空文本 → `[]`。见 `_EOL_RE` 为何不用 `str.splitlines`。"""
    if not text:
        return []
    lines = _EOL_RE.split(text)
    if text.endswith(("\n", "\r")):
        lines.pop()  # 末尾换行切出的那个空串不是一行
    return lines


def dump_frontmatter(meta: dict, body: str, *, eol: str = "\n") -> str:
    """把 `meta` 重序列化为 frontmatter 块 + **逐字原样**的 `body`，块与分隔行按 `eol` 出行尾。

    「绝不裸拼 `key: 值`」的单一归口（决策P4.6-10）：`apply_origin` / `remove._drop_slug_from_page` /
    `provenance.stamp_raw_digest` 三处重写 frontmatter 都过这里，杜绝 YAML 转义规则三处漂移。

    `eol` 只作用于**本函数生成的部分**（两条 `---` 与 `yaml.safe_dump` 的输出，后者恒出 `\\n`）；`body`
    自带原行尾、逐字返回不翻译。CRLF 页因此整份保真——否则重写 frontmatter 会把页面切成"块 LF + 正文
    CRLF"的混合体。YAML 把 `\\r\\n` 视作合法换行，值往返不变。
    """
    dumped = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False)
    head = f"---\n{dumped}---\n"
    return (head.replace("\n", eol) if eol != "\n" else head) + body


def atomic_write_raw(target: Path, content: str, overwrite: bool) -> int:
    """在**串行 worker turn 内**复检覆盖语义并原子落盘（决策P4.1-2/3）。返回退出码。

    两个并发同名投喂时端点的 existence 预检可能都放过；故这里在真正串行的临界区里再查一次
    `overwrite`，第二个返回 `EXIT_USAGE`（端点转 409）。通过后走 `atomic_write_text` 原子落盘
    （同目录 tmp + `os.replace`，UTF-8 原样：不渲染、不重写 `[[wikilink]]`——raw/ 是未加工源）；IO
    异常（`OSError`）向上抛——web 由 worker 归一为 EXIT_AGENT_ERROR（端点转 500），CLI `convert`
    由命令壳 `except OSError` 转 EXIT_USAGE（决策P5.2-6）。**绝不抛 `ValueError`**：否则 worker 把
    同名冲突归一成 agent error，web 的 409 退化成 500。
    """
    if target.exists() and not overwrite:
        print(f"raw/{target.name} 已存在。")  # 经 worker redirect_stdout → job.output（409 detail）
        return EXIT_USAGE
    atomic_write_text(target, content)
    return EXIT_OK
