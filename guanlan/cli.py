"""`guanlan` CLI —— 薄包装器。

`init` 确定性、零 LLM；`ingest` / `query` 经 `guanlan-wiki` skill 驱动 Agentao 完成并强制
确定性门禁；`check` 是独立的零 LLM 校验。业务智能在 skill 与门禁里，本文件只做 argparse 接线。
"""

from __future__ import annotations

import argparse
import re
import sys

from . import __version__
from .audit import DEFAULT_LIMIT as AUDIT_DEFAULT_LIMIT
from .audit import audit_entrypoint
from .check import check_entrypoint
from .convert import _BACKENDS as _CONVERT_BACKENDS
from .convert import convert_entrypoint
from .errors import EXIT_OK, EXIT_USAGE, GuanlanError
from .gc import gc_entrypoint
from .graph import graph_entrypoint
from .heal import DEFAULT_LIMIT, heal_entrypoint, positive_int
from .health import health_entrypoint
from .ingest import run_ingest
from .init import run_init
from .kblock import needs_kb_lock, run_locked
from .lint import MISSING_ENTITY_MIN_REFS, lint_entrypoint
from .query import run_query
from .quotes import add_quotes_arguments, quotes_entrypoint
from .rawfix import rawfix_entrypoint
from .reindex import SORT_HELP as REINDEX_SORT_HELP
from .reindex import reindex_entrypoint
from .stdlink import ALL_STD_HELP as STDLINK_ALL_STD_HELP
from .stdlink import relink_entrypoint
from .remove import remove_entrypoint
from .trash import add_trash_arguments, trash_entrypoint
from .search import search_entrypoint
from .skill import install_skills
from .zipkb import add_zip_arguments
from .zipkb import run_from_args as _zip_run


def _cmd_init(args: argparse.Namespace) -> int:
    # 目标目录：显式位置参数 path 优先；否则用全局 -C/--dir；都没有则当前目录。
    # 这样 `guanlan -C /kb init` / `guanlan init -C /kb` / `guanlan init /kb` 都生效，
    # 不会出现"给了 -C 却静默初始化当前目录"。
    target = args.path if args.path is not None else getattr(args, "dir", ".")
    result = run_init(target)
    rel = result.target
    if result.created:
        print(f"✓ 已在 {rel} 初始化观澜知识库：")
        for name in result.created:
            print(f"    + {name}")
    if result.skipped:
        print("  以下已存在，跳过（未覆盖）：")
        for name in result.skipped:
            print(f"    = {name}")
    if not result.created and result.skipped:
        print("知识库已存在，无新增文件。")
    print("\n下一步：把 .md 资料放进 raw/，然后 `guanlan ingest raw/<file>.md`。")
    return 0


def _thinking_level(value: str) -> str:
    """`--thinking` 只校验形状（单个词），不校验取值：档位表随模型端而异，归 agentao/提供方裁决。"""
    level = value.strip()
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", level):
        raise argparse.ArgumentTypeError(f"推理档位须是单个词，如 low / high：{value!r}")
    return level


def _cmd_ingest(args: argparse.Namespace) -> int:
    if args.flash:
        from .flash import run_flash_ingest

        return run_flash_ingest(args.target, root=args.dir, model=args.model, thinking=args.thinking)
    return run_ingest(args.target, root=args.dir, model=args.model, thinking=args.thinking)


def _cmd_query(args: argparse.Namespace) -> int:
    return run_query(
        args.question,
        root=args.dir,
        backfill=args.backfill,
        profile=args.profile,
        # P5.5.1：只读、未显式给 --profile / --no-profile 时才认 ~/.guanlan/USER.md（回填不看，决策D5）。
        use_default_profile=not (args.backfill or args.no_profile or args.profile is not None),
        model=args.model,
    )


def _cmd_check(args: argparse.Namespace) -> int:
    return check_entrypoint(args.dir, json_output=args.json)


def _cmd_health(args: argparse.Namespace) -> int:
    return health_entrypoint(args.dir, json_output=args.json, strict=args.strict)


def _cmd_lint(args: argparse.Namespace) -> int:
    return lint_entrypoint(args.dir, json_output=args.json, strict=args.strict)


def _cmd_graph(args: argparse.Namespace) -> int:
    return graph_entrypoint(args.dir, json_only=args.json_only)


def _cmd_heal(args: argparse.Namespace) -> int:
    return heal_entrypoint(
        args.dir,
        limit=args.limit,
        min_refs=args.min_refs,
        model=args.model,
        dry_run=args.dry_run,
        json_output=args.json,
    )


def _cmd_audit(args: argparse.Namespace) -> int:
    return audit_entrypoint(
        args.dir,
        limit=args.limit,
        model=args.model,
        dry_run=args.dry_run,
        json_output=args.json,
    )


def _cmd_reindex(args: argparse.Namespace) -> int:
    return reindex_entrypoint(
        args.dir, prune=args.prune, dry_run=args.dry_run, json_output=args.json, sort=args.sort
    )


def _cmd_repair(args: argparse.Namespace) -> int:
    # argparse 已保证 repair_action 必填且合法。
    if args.repair_action == "links":
        return relink_entrypoint(args.dir, yes=args.yes, json_output=args.json, all_std=args.all_std)
    return rawfix_entrypoint(
        args.dir, src=args.src, yes=args.yes, json_output=args.json, accept_quotes=args.accept_quotes
    )


def _cmd_gc(args: argparse.Namespace) -> int:
    return gc_entrypoint(args.dir, yes=args.yes, json_output=args.json)


def _cmd_remove(args: argparse.Namespace) -> int:
    return remove_entrypoint(args.dir, src=args.src, yes=args.yes, json_output=args.json)


def _cmd_trash(args: argparse.Namespace) -> int:
    return trash_entrypoint(
        args.dir,
        action=args.trash_action,
        name=getattr(args, "name", None),
        yes=getattr(args, "yes", False),
        json_output=args.json,
    )


def _cmd_search(args: argparse.Namespace) -> int:
    return search_entrypoint(
        args.dir, query=args.query, limit=args.limit, json_output=args.json
    )


def _cmd_convert(args: argparse.Namespace) -> int:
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


def _cmd_import(args: argparse.Namespace) -> int:
    from .oneclick import import_entrypoint

    return import_entrypoint(
        args.dir,
        src=args.src,
        dry_run=args.dry_run,
        yes=args.yes,
        overwrite=args.overwrite,
        do_resume=args.resume,
        skip_failed=args.skip_failed,
        status=args.status,
        do_cancel=args.cancel,
        json_output=args.json,
        model=args.model,
        thinking=args.thinking,
        backend=args.backend,
        toc_review=args.toc_review,
        flash=args.flash,
        task_id=args.task_id,
    )


def _web_profile_source(args: argparse.Namespace):
    """`guanlan web` 的画像来源（P5.5.2 决策W1/W2）：reader 与 --no-profile 不带；否则显式路径或默认路径。"""
    from pathlib import Path

    from .web.profile import ProfileSource

    if args.reader or args.no_profile:
        return None
    return ProfileSource(Path(args.profile).expanduser() if args.profile is not None else None)


def _cmd_web(args: argparse.Namespace) -> int:
    # web 是可选叠加层：缺 `guanlan-wiki[web]`（fastapi/uvicorn 导入失败）时优雅降级、引导安装，
    # 不让 CLI 抛 traceback（决策P4-2）。导入收在函数内，核心命令不为 Web 背 import 成本。
    try:
        from .web import serve
    except ImportError:
        print(
            "`guanlan web` 需要可选依赖：请先 `pip install 'guanlan-wiki[web]'`。",
            file=sys.stderr,
        )
        return EXIT_USAGE
    # agent_log 三态**透传**（决策P4.9-15）：BooleanOptionalAction 给 True/False/None（未指定）；
    # 「省略→按 reader 取默认」的解析归口在 serve（评审 codex P2，公开 API 自洽），CLI 只透传原值。
    try:
        return serve(
            args.dir,
            port=args.port,
            open_browser=not args.no_browser,
            model=args.model,
            agent_log=args.agent_log,
            session_persist=not args.no_session_persist,
            mode=args.mode,
            reader=args.reader,
            max_conversations=args.max_conversations,
            confirm=args.confirm,
            confirm_timeout=args.confirm_timeout,
            goal_enabled=args.goal != "off",
            profile=_web_profile_source(args),
            background_agents=args.background_agents,
        )
    except GuanlanError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code


def _cmd_mcp(args: argparse.Namespace) -> int:
    # mcp 是可选叠加层：缺 `guanlan-wiki[mcp]`（mcp SDK 导入失败）时优雅降级、引导安装，
    # 不让 CLI 抛 traceback（决策P4.10-2，镜像 web）。导入收在函数内，核心命令不背 import 成本。
    # 守卫只探 **SDK 本身**（`mcp.server.mcpserver` 是 v2 才有的模块：缺 mcp → ImportError，装了 1.x →
    # ModuleNotFoundError，两种都是「装错依赖」）。刻意不把 `from .mcp import serve_mcp` 一起裹进来：
    # 那样 guanlan 自己模块链上的任何 ImportError（重构改名、半装的间接依赖）都会被冒充成「缺 extra」，
    # 用户重装 + 升级 mcp 后仍失败、且真正的 ImportError 从头到尾不露面（决策P4.18-9 要的是诚实诊断）。
    try:
        import mcp.server.mcpserver  # noqa: F401
    except ImportError:
        # 版本口径必须明示（决策P4.18-9）：只说"请装 extra"会让装着 1.x 的人重装一遍仍失败、无从自救
        # ——pip 认为 extra 已满足。
        print(
            "`guanlan mcp` 需要可选依赖：请先 `pip install 'guanlan-wiki[mcp]'`"
            "（需要官方 SDK `mcp>=2`；v1.x 已不支持，装了旧版请一并升级：`pip install -U 'mcp>=2,<3'`）。",
            file=sys.stderr,
        )
        return EXIT_USAGE
    from .mcp import serve_mcp
    # 注：本命令把 guanlan 作 MCP **服务端**（把 wiki 只读暴露给外部 Agent），
    # 与「Agentao 作 MCP 客户端的 Tool 注入」方向相反（决策P4.10-6）。
    try:
        return serve_mcp(
            args.dir,
            transport=args.transport,
            host=args.host,
            port=args.port,
            auth_token_env=args.auth_token_env,
            allowed_host=args.allowed_host,
            allow_ask=args.allow_ask,
            kbs=args.kb,
            model=args.model,
        )
    except GuanlanError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code


def _cmd_im(args: argparse.Namespace) -> int:
    # im 是可选叠加层（决策P4.21-27，镜像 web/mcp）：**探针只探该平台的 SDK**——装了
    # `[im-weixin]` 的人不该因为没装 lark-oapi 就跑不了微信。故这里不做统一探针，
    # 由 `adapters/__init__.py` 的工厂在建**那一个**适配器时按需探测并优雅引导。
    from .im import serve_im

    try:
        return serve_im(
            args.dir,
            platform=args.platform,
            allow_user=args.allow_user,
            allow_user_env=args.allow_user_env,
            allow_chat=args.allow_chat,
            allow_all_users=args.allow_all_users,
            web_base_url=args.web_base_url,
            model=args.model,
            max_conversations=args.max_conversations,
            idle_ttl=args.idle_ttl,
            mcp_request_timeout=args.mcp_request_timeout,
            no_mcp=args.no_mcp,
            log_level=args.log_level,
        )
    except GuanlanError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code


def _cmd_im_login(args: argparse.Namespace) -> int:
    from .im import run_login

    try:
        return run_login(platform=args.platform)
    except GuanlanError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:  # 见 `_cmd_im_identify` 的说明：Ctrl-C 是**文档化的正常出口**
        print("\n已取消登录。", file=sys.stderr)
        return EXIT_USAGE


def _cmd_im_identify(args: argparse.Namespace) -> int:
    from .im import run_identify

    try:
        return run_identify(platform=args.platform, seconds=args.seconds)
    except GuanlanError as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        # 这两个命令**没有**装 `serve_im` 那套信号处理器（它把首个 SIGINT 变成优雅停机事件），
        # 故 Ctrl-C 会一路冒到顶层。而 im-identify 自己打的提示里就写着「Ctrl-C 提前结束」——
        # 一条**文档化的正常出口**不该以一屏 traceback 收场。`run_*` 的 `finally` 已经关掉适配器、
        # 释放了凭据锁，这里只补最后一行人话。
        print("\n已结束收集。", file=sys.stderr)
        return EXIT_OK


def _cmd_install_skill(args: argparse.Namespace) -> int:
    dest, backups = install_skills(force=args.force)
    print(f"✓ guanlan-wiki skill 已就位：{dest}")
    for b in backups:
        print(f"  原有版本与随包版本不同，已备份到：{b}")
    print("  （ingest/query 在安装态下也会按需自动装入此处。)")
    return 0


# —— 子命令解析器构建 ——
# 每个子命令一个 `_add_<cmd>_parser(sub, dir_parent)`：build_parser 只负责创建 root parser
# 与共享父解析器、再依次调用这些 adder。纯机械拆分、零行为变更（与对应 _cmd_* handler 配对）。


def _add_init_parser(sub, dir_parent) -> None:
    p = sub.add_parser(
        "init", parents=[dir_parent], help="在目录生成最小知识库模板（确定性，零 LLM）"
    )
    p.add_argument(
        "path", nargs="?", default=None, help="目标目录（默认 -C/--dir 或当前目录）"
    )
    p.set_defaults(func=_cmd_init)


def _add_ingest_parser(sub, dir_parent) -> None:
    p = sub.add_parser("ingest", parents=[dir_parent], help="摄入一篇 .md 资料")
    p.add_argument("target", help="raw/ 下的 .md 文件，如 raw/x.md")
    p.add_argument("--model", default=None, help="覆盖 Agentao 模型")
    p.add_argument(
        "--thinking",
        type=_thinking_level,
        default=None,
        metavar="LEVEL",
        help="推理档位，透传 agentao run --thinking（如 low / high；off 用模型端默认）。"
        "可选值由模型端决定；不指定则不改变现有行为。low 通常更快、产出更简略",
    )
    p.add_argument(
        "--flash",
        action="store_true",
        help="快速收录（原型）：只建本篇 source 页，index/log 由 wrapper 登记，不整合实体/概念页；"
        "页上标 ingest_depth: flash，之后不带 --flash 再跑一次即加深",
    )
    p.set_defaults(func=_cmd_ingest)


def _add_query_parser(sub, dir_parent) -> None:
    p = sub.add_parser("query", parents=[dir_parent], help="对知识库提问（默认只读）")
    p.add_argument("question", help="问题文本")
    # 互斥在解析时拦（P5.5 决策D4）：--backfill 会先取库级写锁，晚拦会让锁冲突提示抢在前面。
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--backfill", action="store_true", help="把好答案回填 wiki/syntheses/（走完整门禁）"
    )
    mode.add_argument(
        "--profile",
        default=None,
        metavar="路径",
        help="附上库外的提问者画像（UTF-8 markdown，≤1500 字），放进系统提示，回答按画像调整角度、"
        "详略和术语；不参与检索。不给时若 ~/.guanlan/USER.md 存在则自动带上（不合格只警告、不带画像）。"
        "画像会发给配置的模型提供方，并以明文记入库根 agentao.log"
        "（写不进时记入 ~/.agentao/agentao.log）。不能与 --backfill 同用；--backfill 一律不带画像",
    )
    # 不进上面的互斥组（P5.5.1 决策D1）：--no-profile 可与 --backfill 同用，只与 --profile 冲突，
    # argparse 互斥组表达不了，由 main 在解析后立刻检查（仍早于取锁）。
    p.add_argument(
        "--no-profile",
        action="store_true",
        help="本次不带画像（包括 ~/.guanlan/USER.md）",
    )
    p.add_argument("--model", default=None, help="覆盖 Agentao 模型")
    p.set_defaults(func=_cmd_query)


def _add_check_parser(sub, dir_parent) -> None:
    p = sub.add_parser(
        "check", parents=[dir_parent], help="确定性基础校验：frontmatter + 断链 + sources（零 LLM）"
    )
    p.add_argument("--json", action="store_true", help="输出 JSON 契约")
    p.set_defaults(func=_cmd_check)


def _add_health_parser(sub, dir_parent) -> None:
    p = sub.add_parser(
        "health", parents=[dir_parent], help="文件级结构体检：桩页 + index↔磁盘同步 + source 页原文（零 LLM，建议非门禁）"
    )
    p.add_argument("--json", action="store_true", help="输出 JSON 契约")
    p.add_argument("--strict", action="store_true", help="有建议则以退出码 6 失败（供 CI/nightly）")
    p.set_defaults(func=_cmd_health)


def _add_lint_parser(sub, dir_parent) -> None:
    p = sub.add_parser(
        "lint", parents=[dir_parent], help="图感知结构 lint：孤儿 / 断链 / 缺失实体（零 LLM，建议非门禁）"
    )
    p.add_argument("--json", action="store_true", help="输出 JSON 契约")
    p.add_argument("--strict", action="store_true", help="有建议则以退出码 6 失败（供 CI/nightly）")
    p.set_defaults(func=_cmd_lint)


def _cmd_quotes(args: argparse.Namespace) -> int:
    return quotes_entrypoint(
        args.dir,
        json_output=args.json,
        strict=args.strict,
        page=args.page,
        min_len=args.min_len,
        include_corner=args.include_corner,
        show_misattributed=args.show_misattributed,
    )


def _cmd_conflicts(args: argparse.Namespace) -> int:
    from .conflicts import conflicts_entrypoint

    return conflicts_entrypoint(args.dir, json_output=args.json)


def _cmd_stdcheck(args: argparse.Namespace) -> int:
    from .stdcheck import stdcheck_entrypoint

    return stdcheck_entrypoint(args.dir, json_output=args.json)


def _add_stdcheck_parser(sub, dir_parent) -> None:
    # stdcheck（P4.30.3 三期 D）：标准 raw 的结构体检——章条编号、「式中」符号、图片公式；零 LLM、只读、只报告。
    p = sub.add_parser(
        "stdcheck",
        parents=[dir_parent],
        help="标准 raw 结构体检：章条编号、「式中」符号、图片公式（零 LLM，只读，只报告；须对照原件判断）",
    )
    p.add_argument("--json", action="store_true", help="输出 JSON 契约")
    p.set_defaults(func=_cmd_stdcheck)


def _add_conflicts_parser(sub, dir_parent) -> None:
    # conflicts：零 LLM 冲突清单——读各页「资料冲突与待核」节，只认约定格式；只读、建议非门禁。
    p = sub.add_parser(
        "conflicts",
        parents=[dir_parent],
        help="冲突清单：列双边未决冲突、单边待核计数、写法不合格式的条目（零 LLM，只读）",
    )
    p.add_argument("--json", action="store_true", help="输出 JSON（含全部双边 open 与无法识别条目）")
    p.set_defaults(func=_cmd_conflicts)


def _add_quotes_parser(sub, dir_parent) -> None:
    # quotes（P3.14）：零 LLM 引语核对——引号内文字是否逐字出自所引 raw 原文；只读、建议非门禁。
    p = sub.add_parser(
        "quotes",
        parents=[dir_parent],
        help="引语核对：引号内文字是否逐字出自所引 raw 原文（零 LLM，只读，建议非门禁）",
    )
    add_quotes_arguments(p)
    p.set_defaults(func=_cmd_quotes)


def _add_graph_parser(sub, dir_parent) -> None:
    # allow_abbrev=False：graph 无 stdout JSON 概念，故不让 `--json` 前缀静默命中 `--json-only`
    # （在 health/lint 里 `--json` 是"机器输出"，语义不同；与其静默别名不如直接报未知参数）。
    p = sub.add_parser(
        "graph",
        parents=[dir_parent],
        allow_abbrev=False,
        help="确定性建图：[[wikilink]] → graph/graph.json + graph.html（零 LLM）",
    )
    p.add_argument(
        "--json-only", action="store_true", help="只写 graph.json，跳过 graph.html"
    )
    p.set_defaults(func=_cmd_graph)


def _add_heal_parser(sub, dir_parent) -> None:
    p = sub.add_parser(
        "heal",
        parents=[dir_parent],
        help="缺失实体物化：把高频断链按需 LLM 建成 entity 页（走 P2 写门禁）",
    )
    p.add_argument(
        "--limit",
        type=positive_int,
        default=DEFAULT_LIMIT,
        help=f"本批最多物化几个（默认 {DEFAULT_LIMIT}，按引用频次降序；须 ≥ 1）",
    )
    p.add_argument(
        "--min-refs",
        type=positive_int,
        default=MISSING_ENTITY_MIN_REFS,
        help=f"入选阈值：被 ≥ 此数页引用才物化（默认 {MISSING_ENTITY_MIN_REFS}，对齐 lint；须 ≥ 1）",
    )
    p.add_argument(
        "--dry-run", action="store_true", help="仅打印 worklist（纯读、零 LLM、不触 Agentao）"
    )
    p.add_argument("--model", default=None, help="覆盖 Agentao 模型")
    p.add_argument("--json", action="store_true", help="输出 worklist/receipt 的结构化 JSON")
    p.set_defaults(func=_cmd_heal)


def _add_audit_parser(sub, dir_parent) -> None:
    p = sub.add_parser(
        "audit",
        parents=[dir_parent],
        help="语义审计：确定性粗筛漂移源（raw 已变但 wiki 未重综合）→ LLM 复核过期论断（走 P2 写门禁）",
    )
    p.add_argument(
        "--limit",
        type=positive_int,
        default=AUDIT_DEFAULT_LIMIT,
        help=f"本批复核的**漂移源组**上限（默认 {AUDIT_DEFAULT_LIMIT}，按 slug 升序；整组原子复核+刷新；须 ≥ 1）",
    )
    p.add_argument(
        "--dry-run", action="store_true", help="仅打印漂移源组（纯读、零 LLM、不触 Agentao）"
    )
    p.add_argument("--model", default=None, help="覆盖 Agentao 模型")
    p.add_argument("--json", action="store_true", help="输出漂移源组 / 回执的结构化 JSON")
    p.set_defaults(func=_cmd_audit)


def _add_reindex_parser(sub, dir_parent) -> None:
    p = sub.add_parser(
        "reindex",
        parents=[dir_parent],
        help="索引回填：把磁盘已存在但未收录的内容页登记进 index.md（零 LLM，修 health.index_missing_page）",
    )
    p.add_argument(
        "--dry-run", action="store_true", help="只打印 worklist，不写盘（纯读、零 LLM）"
    )
    p.add_argument(
        "--prune", action="store_true", help="额外删除 index 里指向不存在文件的悬空行（index_dangling）"
    )
    p.add_argument("--sort", action="store_true", help=REINDEX_SORT_HELP)
    p.add_argument("--json", action="store_true", help="输出 JSON 契约")
    p.set_defaults(func=_cmd_reindex)


def _add_repair_parser(sub, dir_parent) -> None:
    # repair（P4.30.3）：零 LLM 修已入库数据，按对象分子命令（同 trash 的形状）；默认预览、--yes 才写。
    #   links：含「/」的标准号断链（[[GA/T 122]] 按路径解析成「t 122」），一期 A。
    #   raw：换入重新整理过的 raw，改 wiki 引文行号、重写 raw_digest；写后核对变差即整批还原，二期 B。
    p = sub.add_parser(
        "repair",
        parents=[dir_parent],
        help="修已入库数据（零 LLM，默认预览、--yes 才写）：links 修标准号断链，raw 换入重整的 raw 并改引文行号",
    )
    rs = p.add_subparsers(dest="repair_action", required=True, metavar="{links,raw}")
    links = rs.add_parser("links", help="修含「/」的标准号断链：库内有的改链 source 页，没有的改纯文字")
    links.add_argument("--yes", action="store_true", help="确认写盘（不带则只预览、零写盘）")
    links.add_argument("--json", action="store_true", help="输出 JSON 契约")
    links.add_argument("--all-std", action="store_true", help=STDLINK_ALL_STD_HELP)
    raw = rs.add_parser(
        "raw",
        help="换入重新整理过的 raw：改写 wiki 引文行号、重写未漂移页的 raw_digest，写后核对",
    )
    raw.add_argument("--from", dest="src", required=True, help="与 raw/ 同结构的目录（新 raw 树），只处理其中与 raw/ 不同的 .md")
    raw.add_argument("--yes", action="store_true", help="确认写盘（不带则只预览、零写盘）")
    raw.add_argument(
        "--accept-quotes", action="store_true",
        help="写后引语不符增多时仍保留写入（raw 原文改了时属正常；check/health/漂移源变差仍一律还原）",
    )
    raw.add_argument("--json", action="store_true", help="输出 JSON 契约")
    p.set_defaults(func=_cmd_repair)


def _add_gc_parser(sub, dir_parent) -> None:
    # gc：回收 workspace/ 里已完成入库任务的准备产物与快速收录残留候选（零 LLM）。默认预览、--yes 才删；
    # 不碰 uploads/（原件）与未完成任务的产物。
    p = sub.add_parser(
        "gc",
        parents=[dir_parent],
        help="回收 workspace/ 中间产物：已完成入库任务的 parsed/ 准备产物、flash/ 残留候选（零 LLM，默认预览、--yes 才删）",
    )
    p.add_argument("--yes", action="store_true", help="确认删除（不带则只预览、零写盘）")
    p.add_argument("--json", action="store_true", help="输出 JSON 契约")
    p.set_defaults(func=_cmd_gc)


def _add_zip_parser(sub, dir_parent) -> None:
    # zip（P3.12）：零 LLM 打包分享。白名单只收 AGENTAO.md / SCHEMA.md / wiki/ / raw/ / skills/（可选 graph/），
    # 私有配置、日志、会话与工作数据一律不收。
    p = sub.add_parser(
        "zip",
        parents=[dir_parent],
        help="把知识库打包成可分享的 zip（零 LLM；排除 .env、日志、会话、workspace/ 等私有数据与隐藏文件）",
    )
    add_zip_arguments(p)
    p.set_defaults(func=_zip_run)


def _add_remove_parser(sub, dir_parent) -> None:
    # remove（P3.9）：人发起的零-LLM 源撤回——移源自身落盘物入 .trash/ + 摘多源页引用 + 修 index。
    # 默认预览、显式 --yes 才写（比 reindex/convert 默认即写更保守，因删内容页破坏性更大）。
    p = sub.add_parser(
        "remove",
        parents=[dir_parent],
        help="源撤回：把误摄/已撤稿源移入 .trash/ + 摘多源页引用 + 修 index（零 LLM、人发起，默认预览）",
    )
    p.add_argument("src", help="源标识：<slug> / raw/<slug>.md / wiki/sources/<slug>.md")
    p.add_argument(
        "--yes", action="store_true", help="确认执行（不带则只打印 worklist、零写盘）"
    )
    p.add_argument("--json", action="store_true", help="输出 JSON 契约")
    p.set_defaults(func=_cmd_remove)


def _add_trash_parser(sub, dir_parent) -> None:
    # trash（P4.36 T1）：回收区浏览与单条彻底删除。purge 自己独占库级锁（不接受退化与嵌套放行），
    # 故不进 needs_kb_lock（run_locked 在锁文件建不出时会退化放行）。
    p = sub.add_parser(
        "trash",
        parents=[dir_parent],
        help="回收区管理：list 列出 / show 详情 / restore 恢复撤回条目 / purge 彻底删除一个条目（零 LLM；restore 与 purge 默认预览，--yes 才执行）",
    )
    add_trash_arguments(p)
    p.set_defaults(func=_cmd_trash)


def _add_search_parser(sub, dir_parent) -> None:
    p = sub.add_parser(
        "search",
        parents=[dir_parent],
        help="确定性整页召回：BM25 + CJK 2-gram，按分数降序打印 top-N 页（零 LLM）",
    )
    p.add_argument("query", help="检索词")
    p.add_argument(
        "--limit",
        type=positive_int,
        default=10,
        help="召回条数（默认 10，须 ≥ 1）",
    )
    p.add_argument("--json", action="store_true", help="输出 JSON 契约")
    p.set_defaults(func=_cmd_search)


def _add_convert_parser(sub, dir_parent) -> None:
    # convert（P5.2）：多格式 → raw/<slug>.md（复用 pdf-to-markdown skill，脚本零 LLM）。
    # 刻意**不设 `--model`**：转换的 LLM 用法由 `--backend` + 用户环境决定，guanlan 不代为指定
    # （决策P5.2-4）。`--backend` 透传 skill convert.py。
    p = sub.add_parser(
        "convert",
        parents=[dir_parent],
        help="多格式（PDF/DOCX/…）转 markdown 落 raw/<slug>.md（零 LLM，复用 pdf-to-markdown skill）",
    )
    p.add_argument("src", help="待转换的文件（PDF/DOCX/PPTX/XLSX/HTML/图片…）")
    p.add_argument("--name", default=None, help="覆盖目标 slug（默认取原件 stem）")
    p.add_argument(
        "--origin", default=None, help="显式出处（默认 = 转换前原始 src 路径）"
    )
    p.add_argument(
        "--overwrite", action="store_true", help="同名 raw/ 已存在时显式覆盖（默认不覆盖）"
    )
    p.add_argument(
        "--dry-run", action="store_true", help="只把转换结果打到 stdout，raw/ 零写（人审预览）"
    )
    p.add_argument(
        "--ingest", action="store_true", help="转换成功后串联 `ingest raw/<slug>.md`（默认关）"
    )
    p.add_argument(
        "--backend",
        choices=_CONVERT_BACKENDS,
        default="auto",
        help="转换后端（透传 skill convert.py：auto/pandoc/mineru/marker/python，默认 auto；auto 对 .docx 先用 pandoc）",
    )
    p.set_defaults(func=_cmd_convert)


def _add_import_parser(sub, dir_parent) -> None:
    """P4.30：一键入库（解析 → 整理 → 拆分 → 确认 → 落 raw/ → 依次 ingest）。"""
    p = sub.add_parser(
        "import",
        parents=[dir_parent],
        help="一键入库：解析、整理、拆分后落 raw/ 并依次 ingest（确认后执行；可暂停、可续跑）",
    )
    p.add_argument("src", nargs="?", default=None, help="待导入的文件（PDF/DOCX/…/.md），或一个目录（第一层的这些文件排成一个任务，统一确认、逐篇入库）")
    p.add_argument("--dry-run", action="store_true", help="只跑解析/整理/拆分并打印确认摘要；不写 raw/、不建任务、不 ingest（有目录时仍交模型审校一次）")
    p.add_argument("--yes", action="store_true", help="跳过交互确认（非交互终端必须给）")
    p.add_argument("--overwrite", action="store_true", help="允许覆盖旧一键入库任务写入的同一组 raw/ 文件")
    p.add_argument("--resume", action="store_true", help="继续本库未完成的入库任务（Web 发起的也可以）")
    p.add_argument("--skip-failed", action="store_true", help="与 --resume 同用：跳过入库失败的那篇，接着入后面的")
    p.add_argument("--status", action="store_true", help="打印未完成任务的清单与进度（零 LLM）；加 --task-id 可查已完成的")
    p.add_argument("--cancel", action="store_true", help="放弃本库等待确认或已暂停的入库任务（parsed/ 产物保留）")
    p.add_argument("--json", action="store_true", help="结构化输出确认摘要/回执")
    p.add_argument(
        "--task-id",
        default=None,
        metavar="ID",
        help="提交时指定任务号（英文字母、数字、_、-）；与 --status / --resume / --cancel 同用时只针对该任务。"
        "同号再次提交只返回已有任务的状态",
    )
    p.add_argument("--model", default=None, help="覆盖 Agentao 模型（透传每篇 ingest）")
    p.add_argument(
        "--thinking",
        type=_thinking_level,
        default=None,
        metavar="LEVEL",
        help="推理档位（透传每篇 ingest）",
    )
    p.add_argument("--backend", choices=_CONVERT_BACKENDS, default="auto", help="转换后端（透传 skill，默认 auto）")
    p.add_argument(
        "--no-toc-review",
        dest="toc_review",
        action="store_false",
        help="整理时目录只用规则解析，不交模型审校（默认有目录时审校一次，含 --dry-run）",
    )
    p.add_argument(
        "--flash",
        action="store_true",
        help="逐篇走快速收录（P5.6）：只建摘要页、index/log 由 wrapper 登记，以后不带 --flash 再 ingest 即加深；"
        "模式在确认时写进任务，续跑沿用",
    )
    p.set_defaults(func=_cmd_import)


def _add_web_parser(sub, dir_parent) -> None:
    # 默认值与合法取值一律取 `guanlan/web/defaults.py`（零依赖叶子，**不会**拉起 fastapi——
    # 缺 `[web]` extra 时 `guanlan web --help` 仍须可用）。同 heal/audit 的既有惯例：
    # `default=` 与 help 文案共用一个常量，文案便不可能与实际默认漂开。
    from .web.defaults import (
        CONFIRM_MODES,
        DEFAULT_BACKGROUND_AGENTS,
        DEFAULT_CONFIRM,
        DEFAULT_CONFIRM_TIMEOUT,
        DEFAULT_MAX_CONVERSATIONS,
        DEFAULT_MODE,
        DEFAULT_PORT,
        WEB_MODES,
    )

    p = sub.add_parser(
        "web",
        parents=[dir_parent],
        help="起本地 Web 宿主（可选叠加层，需 `pip install 'guanlan-wiki[web]'`）",
    )
    p.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"监听端口（默认 {DEFAULT_PORT}，仅 127.0.0.1）",
    )
    p.add_argument("--no-browser", action="store_true", help="起服后不自动打开浏览器")
    p.add_argument("--model", default=None, help="覆盖 Agentao 模型（透传写作业与会话）")
    p.add_argument(
        "--reader",
        action="store_true",
        help="只读多会话部署（P4.9）：裁掉全部写端点与会话枚举、强制只读姿态、默认 KB 零字节写入；"
        "多用户各持自己的 ?c= 会话 UUID 各聊各的、互不可见（无账号、无用户管理）",
    )
    # 三态日志旗标（决策P4.9-15）：BooleanOptionalAction 给 --agent-log / --no-agent-log，default=None
    # （未指定）。_cmd_web 按 reader 解析默认：非 reader 默认开 / reader 默认关 / 显式旗标覆盖。
    p.add_argument(
        "--agent-log",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="是否把会话 agent 日志写入 <库>/agentao.log（未指定：非 reader 默认开、reader 默认关；"
        "ingest 子进程日志不受影响）",
    )
    p.add_argument(
        "--max-conversations",
        type=int,
        default=DEFAULT_MAX_CONVERSATIONS,
        help=f"内存会话硬上限（默认 {DEFAULT_MAX_CONVERSATIONS}；须 ≥ 1，多用户部署可调高，P4.9-18）",
    )
    p.add_argument(
        "--no-session-persist",
        action="store_true",
        help="不把只读问答会话落盘 <库>/.agentao/sessions/（默认落盘+跨重启恢复；关时等价纯内存，隐私/临时场景用）",
    )
    p.add_argument(
        "--mode",
        choices=WEB_MODES,
        default=DEFAULT_MODE,
        help=f"新会话开局姿态（默认 {DEFAULT_MODE}；workspace-write 起即可让 Agent 写 wiki/workspace，浏览器内可 /mode 切换）",
    )
    p.add_argument(
        "--confirm",
        choices=CONFIRM_MODES,
        default=DEFAULT_CONFIRM,
        help=f"workspace-write 下 ASK 决策（带操作符 shell / 需确认工具）的处置（P4.15，默认 {DEFAULT_CONFIRM}）："
        "ask=经浏览器弹给人确认（允许/本会话起自动放行/拒绝）；auto=沿用 P4.5 静默放行逃生舱。"
        "会话内可点气泡②或经 UI 翻 auto↔ask",
    )
    p.add_argument(
        "--confirm-timeout",
        type=float,
        default=DEFAULT_CONFIRM_TIMEOUT,
        help=f"confirm/ask 等待用户应答的超时秒数（P4.15，默认 {DEFAULT_CONFIRM_TIMEOUT:g}）；"
        "无人应答即默认拒绝，兜「人走开 → 写锁永占」",
    )
    p.add_argument(
        "--goal",
        choices=["on", "off"],
        default="on",
        help="`/goal` 长任务自动续跑总开关（P4.16，默认 on）：浏览器内设一个长任务目标，由宿主反复"
        "驱动多轮直至 Agent 自报完成/阻塞、撞时间/轮数预算、或用户暂停；off 关闭该入口（reader 强制关）",
    )
    # P4.37：默认关；只给旗标 = 上限 DEFAULT_BACKGROUND_AGENTS；给值 = 自定上限（≥1 由 serve/create_app 校验）。
    p.add_argument(
        "--background-agents",
        type=int,
        nargs="?",
        const=DEFAULT_BACKGROUND_AGENTS,
        default=None,
        metavar="N",
        help=f"打开后台子 Agent（P4.37，默认关）：同一轮派出的多个子 Agent 同时运行，N 为同时运行上限"
        f"（只给旗标为 {DEFAULT_BACKGROUND_AGENTS}）。每轮收尾前等它们全部结束，期间一直持库写锁，"
        "其他会话与后台任务要排队（workspace-write 下；只读轮不取写锁）。不能与 --reader 同用",
    )
    # P5.5.2 问答画像：规则同 `guanlan query`（P5.5.1 决策D1）。与 --reader 冲突由 main 在解析后检查。
    prof = p.add_mutually_exclusive_group()
    prof.add_argument(
        "--profile",
        default=None,
        metavar="路径",
        help="对话会话附上库外的提问者画像（UTF-8 markdown，≤1500 字），放进系统提示。不给时若 "
        "~/.guanlan/USER.md 存在则自动带上；每个新会话重读一次，会话内 /profile 查看或关闭。画像会发给"
        "模型提供方并以明文记入库根 agentao.log；按画像写的回答随会话快照存进库内 .agentao/sessions/。"
        "回填、入库等作业不带画像。不能与 --reader 同用",
    )
    prof.add_argument(
        "--no-profile",
        action="store_true",
        help="对话会话不带画像（包括 ~/.guanlan/USER.md）",
    )
    p.set_defaults(func=_cmd_web)


def _add_mcp_parser(sub, dir_parent) -> None:
    # 同 web/im：默认值取零依赖叶子 `guanlan/mcp/defaults.py`（`guanlan/mcp/__init__.py` 已惰性化，
    # 故这行**不会**拉起官方 mcp SDK——缺 `[mcp]` extra 时 `guanlan mcp --help` 仍须可用）。
    from .mcp.defaults import DEFAULT_HOST, DEFAULT_PORT, DEFAULT_TRANSPORT, TRANSPORTS
    # web 的端口也从常量取：help 里「与 web 8765 错开」若抄成字面量，就是 8765 的第四份拷贝，
    # 改 web 的默认端口它会立刻开始说假话。
    from .web.defaults import DEFAULT_PORT as WEB_DEFAULT_PORT

    p = sub.add_parser(
        "mcp",
        parents=[dir_parent],
        help="起只读 MCP 服务端（默认 stdio；--transport http 为 Streamable HTTP，可选叠加层，需 "
        "`pip install 'guanlan-wiki[mcp]'`）：把 wiki 检索/读页/图谱/体检暴露给任意 MCP 客户端"
        "（与『Agentao 作客户端的 Tool 注入』方向相反）",
    )
    p.add_argument("--model", default=None, help="覆盖 ask 工具的 Agentao 模型（仅 ask 用）")
    p.add_argument(
        "--kb",
        action="append",
        default=None,
        metavar="ID=DIR",
        help="一个服务挂多个知识库（可重复）：`--kb 制度=/srv/kb/a --kb 标准=/srv/kb/b`；不能与 -C 同用",
    )
    # ── P4.17 Streamable HTTP 传输（默认 stdio，向后兼容硬约束，决策P4.17-1）──
    p.add_argument(
        "--transport",
        choices=TRANSPORTS,
        default=DEFAULT_TRANSPORT,
        help=f"传输：{DEFAULT_TRANSPORT}（默认，与既有行为字节等价）或 http"
        f"（Streamable HTTP，默认绑 {DEFAULT_HOST}:{DEFAULT_PORT}）",
    )
    p.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"http 绑定地址（默认 {DEFAULT_HOST}；非环回须配 --auth-token-env，决策P4.17-2）",
    )
    p.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"http 监听端口（默认 {DEFAULT_PORT}，与 web {WEB_DEFAULT_PORT} 错开）",
    )
    p.add_argument(
        "--auth-token-env",
        default=None,
        metavar="ENVVAR",
        help="从该环境变量读 bearer token 作 http 鉴权（绝不命令行明文/落盘）；非环回绑定时必填",
    )
    p.add_argument(
        "--allowed-host",
        action="append",
        default=None,
        metavar="HOST[:PORT]",
        help="额外放行的 Host 头（可重复）：反代对外域名须显式补入，否则被 DNS-rebinding 防护拒（决策P4.17-5）",
    )
    p.add_argument(
        "--allow-ask",
        action="store_true",
        help="http 下显式暴露昂贵的 ask（LLM）工具（默认关；stdio 恒暴露，决策P4.17-6）",
    )
    p.set_defaults(func=_cmd_mcp)


def _im_platforms() -> tuple[str, ...]:
    """`--platform` 的合法取值**从注册表读**，不在 cli 里再抄一份（决策P4.21-3 的同一条判据）。

    抄一份的代价不是抽象的：`tests/test_im.py::test_core_has_no_platform_branch` 只扫
    `guanlan/im/*.py`，**扫不到 cli.py**——于是"新增平台 = 注册一行、核心零改"这条对外承诺
    （CLAUDE.md 也这么写）会在这里悄悄失效：注册了却仍被 argparse 挡在门外，且没有任何测试报警。
    `adapters/__init__.py` 本身零第三方依赖（平台 SDK 都在工厂里按需 import），故这次导入
    对 `guanlan check` 之类的核心命令不构成成本。
    """
    from .im.adapters import ADAPTERS

    return tuple(sorted(ADAPTERS))


def _im_login_platforms() -> tuple[str, ...]:
    """同上，取自 `LOGIN_FLOWS`——`run_login` 已经查这张表，解析期不该再写死一份。"""
    from .im.adapters import LOGIN_FLOWS

    return tuple(sorted(LOGIN_FLOWS))


def _add_im_parser(sub, dir_parent) -> None:
    # 同 `_add_web_parser`：默认值取零依赖叶子 `guanlan/im/defaults.py`，**不碰** `im.server`
    # （它拉 agentao + anyio，实测模块数 177 → 242，核心命令没理由为 IM 付这笔钱）。
    from .im.defaults import (
        DEFAULT_IDLE_TTL,
        DEFAULT_LOG_LEVEL,
        DEFAULT_MAX_CONVERSATIONS,
        DEFAULT_MCP_REQUEST_TIMEOUT,
    )
    from .im.logsink import LOG_LEVELS

    p = sub.add_parser(
        "im",
        parents=[dir_parent],
        help="起 IM 宿主（个人微信 / 飞书；只读、无监听端口，见 docs/P4.21-IM宿主.md）",
    )
    # --platform 必填、无默认（决策P4.21-5）：两家能力差别大到没有合理默认值。
    p.add_argument("--platform", required=True, choices=_im_platforms(), help="IM 平台")
    p.add_argument(
        "--allow-user",
        action="append",
        default=None,
        metavar="ID",
        help="放行的用户 ID（可重复）。ID 从 `guanlan im-identify` 拿",
    )
    p.add_argument(
        "--allow-user-env",
        default=None,
        metavar="VAR",
        help="从环境变量 VAR 读用户白名单（逗号分隔）；改完仍需重启，不做热重载",
    )
    p.add_argument(
        "--allow-chat",
        action="append",
        default=None,
        metavar="ID",
        help="放行的群 ID（可重复）。群聊放行 = 群 AND 人 AND @我（决策P4.21-33）",
    )
    p.add_argument(
        "--allow-all-users",
        action="store_true",
        help="不逐个列人（**只**旁路用户名单，**永不**旁路群名单，决策P4.21-39）；启动会大声告警",
    )
    p.add_argument(
        "--web-base-url",
        default=None,
        metavar="URL",
        help=(
            "Web **站点入口**，附在截断告示里。**不会**把 [[wikilink]] 转成链接"
            "——Web 宿主没有按页面名开页的路由，拼出来的都是死链（决策P4.21-76）"
        ),
    )
    p.add_argument("--model", default=None, help="覆盖 Agentao 模型")
    p.add_argument(
        "--max-conversations",
        type=int,
        default=DEFAULT_MAX_CONVERSATIONS,
        help=f"内存会话硬上限（默认 {DEFAULT_MAX_CONVERSATIONS}）",
    )
    p.add_argument(
        "--idle-ttl",
        type=float,
        default=DEFAULT_IDLE_TTL,
        help=f"会话闲置多久算过期（秒，默认 {DEFAULT_IDLE_TTL:g}）",
    )
    p.add_argument(
        "--mcp-request-timeout",
        type=float,
        default=DEFAULT_MCP_REQUEST_TIMEOUT,
        help=(
            f"外部 MCP 工具**等一次 tools/call 回话**的秒数上界（默认 "
            f"{DEFAULT_MCP_REQUEST_TIMEOUT:g}，须为有限正数）。"
            "它是宿主级天花板：盘上配了更长的显式值也会被收紧到它。"
            "**它不是一次工具执行、也不是一次完整请求的总上界**（§4.7）"
        ),
    )
    p.add_argument(
        "--no-mcp", action="store_true", help="彻底不加载外部 MCP server（连文件发现都关掉）"
    )
    p.add_argument(
        "--log-level",
        choices=LOG_LEVELS,
        default=DEFAULT_LOG_LEVEL,
        help=(
            f"日志级别（默认 {DEFAULT_LOG_LEVEL}）。**只作用于 guanlan 自己的日志**——"
            "`debug` 打不开第三方 SDK 的 DEBUG（那会把消息正文打出来）。真机排障看"
            "「丢弃未授权消息」「卡片回调走哪种帧」这类记录时开 debug"
        ),
    )
    p.set_defaults(func=_cmd_im)


def _add_im_login_parser(sub, dir_parent) -> None:
    # im-login / im-identify 与知识库无关，故**不继承 dir_parent**（沿 install-skill 先例）。
    p = sub.add_parser("im-login", help="微信扫码登录，凭据落 ~/.guanlan/im/weixin/")
    # `--platform feishu` 在**解析期**即拒（决策P4.21-42）：不进运行期、不碰凭据锁。
    # 合法值取自 `LOGIN_FLOWS`（同 `_im_login_platforms` 的理由）。
    p.add_argument(
        "--platform",
        required=True,
        choices=_im_login_platforms(),
        help="仅需要扫码登录的平台（飞书凭据走 GUANLAN_IM_FEISHU_APP_ID/_APP_SECRET，无需登录）",
    )
    p.set_defaults(func=_cmd_im_login)


def _add_im_identify_parser(sub, dir_parent) -> None:
    from .im.defaults import DEFAULT_IDENTIFY_SECONDS

    p = sub.add_parser(
        "im-identify",
        help="限时收集入站 ID 并打到终端（零 LLM、**绝不回复**、不读知识库）",
    )
    p.add_argument("--platform", required=True, choices=_im_platforms(), help="IM 平台")
    p.add_argument(
        "--seconds",
        type=float,
        default=DEFAULT_IDENTIFY_SECONDS,
        help=f"收集窗口秒数（默认 {DEFAULT_IDENTIFY_SECONDS:g}，到点自动退出）",
    )
    p.set_defaults(func=_cmd_im_identify)


def _add_install_skill_parser(sub, dir_parent) -> None:
    # install-skill 不接受 -C/--dir（装到 ~/.agentao/skills/，与知识库根无关），故不继承 dir_parent。
    p = sub.add_parser(
        "install-skill", help="把随包 guanlan-wiki skill 装入 ~/.agentao/skills/（外部库用）"
    )
    p.add_argument(
        "--force", action="store_true", help="已存在也覆盖重装（默认保留用户改动；与随包版本不同的旧版先备份到 ~/.guanlan/skill-backups/）"
    )
    p.set_defaults(func=_cmd_install_skill)


# 按当前帮助里的展示顺序登记；新增命令时在此追加一行即可。
_SUBCOMMAND_BUILDERS = (
    _add_init_parser,
    _add_ingest_parser,
    _add_query_parser,
    _add_check_parser,
    _add_health_parser,
    _add_lint_parser,
    _add_quotes_parser,
    _add_conflicts_parser,
    _add_stdcheck_parser,
    _add_graph_parser,
    _add_heal_parser,
    _add_audit_parser,
    _add_reindex_parser,
    _add_repair_parser,
    _add_remove_parser,
    _add_trash_parser,
    _add_search_parser,
    _add_zip_parser,
    _add_gc_parser,
    _add_convert_parser,
    _add_import_parser,
    _add_web_parser,
    _add_mcp_parser,
    _add_im_parser,
    _add_im_login_parser,
    _add_im_identify_parser,
    _add_install_skill_parser,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="guanlan",
        description="观澜 (GuānLán) —— 增量构建并维护结构化、互链的 markdown 知识 wiki。",
    )
    parser.add_argument("--version", action="version", version=f"guanlan {__version__}")

    # -C/--dir 是全局选项，但 argparse 默认只在子命令**前**接受顶层选项。为同时支持
    # `guanlan -C /kb check`（git 风格）与 `guanlan check -C /kb`（更自然），把它放到一个
    # 共享父解析器，顶层与各子命令都继承；默认用 SUPPRESS 避免子解析器覆盖顶层已解析的值，
    # 最终在 main 里统一回落到当前目录。init 也继承，作为 path 之外的目标来源（见 _cmd_init）。
    dir_parent = argparse.ArgumentParser(add_help=False)
    dir_parent.add_argument(
        "-C",
        "--dir",
        default=argparse.SUPPRESS,
        help="知识库根目录（默认当前目录），便于在库外调用。",
    )
    parser.add_argument(
        "-C",
        "--dir",
        default=argparse.SUPPRESS,
        help="知识库根目录（默认当前目录）；亦可置于子命令之后。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    for add in _SUBCOMMAND_BUILDERS:
        add(sub, dir_parent)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "no_profile", False) and getattr(args, "profile", None) is not None:
        parser.error("--no-profile 不能与 --profile 同用")
    if getattr(args, "reader", False) and getattr(args, "profile", None) is not None:
        parser.error("--reader 不带问答画像，不能与 --profile 同用")
    if getattr(args, "kb", None) and hasattr(args, "dir"):
        parser.error("--kb 不能与 -C/--dir 同用：把要挂的库都写成 --kb ID=目录")
    # -C/--dir 用 SUPPRESS 默认（顶层与子命令共享），未给时统一回落到当前目录。
    if not hasattr(args, "dir"):
        args.dir = "."
    if not needs_kb_lock(args):
        return args.func(args)
    # 只由最外层入口取锁（决策P4.30-15）：内核函数（run_ingest 等）一律不取。
    return run_locked(args.dir, f"cli: {args.command}", lambda: args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
