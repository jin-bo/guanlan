"""只读问答的可读范围：Web 只读会话、IM 会话与 MCP `ask` 共用这一份。

提问的人未必该看到服务器上的其他文件。Web / IM 由 `web/policy_fs.py` 执行限制；MCP `ask` 走子进程，由
`agentao run` 的 `read_paths` 执行（agentao ≥0.6.4）。两边都按解析后的真实路径判断。
"""

from __future__ import annotations

import os
from pathlib import Path

from .pages import is_link
from .skill import SKILL_NAME, _candidate_skill_roots

# 只读问答会去读参考文件的技能：维护引擎，和答案里画图用的 flint。不放行整个 skills/，也不放行
# `.agentao/tool-outputs/`：后者全库共用，会读到其他会话留下的内容。
_READABLE_SKILLS = (SKILL_NAME, "flint-chart-author")


def real_path(path) -> Path:
    """解析后的真实路径。不用 `Path.resolve`：Python 3.12 及以前它遇到链接环会抛 `RuntimeError`，库里有一个
    环就会让整次搜索 / 列目录失败。"""
    return Path(os.path.realpath(path))


def readable_paths(kb: Path) -> tuple[Path, ...]:
    """只读问答可读的目录（含其下全部内容）与文件。

    `raw/` 或技能目录自身可以是链接（指向库外存储 / 开发目录），按真实位置放行，目标盘暂时没挂上也一样。`wiki/`
    与两份配置是链接就不列入：agentao 会放行条目所指的目标，不能借它读到别处。`require_kb_root` 只在启动时拒绝链接的
    `wiki/`，长驻服务运行中被换掉的靠这里挡。
    """
    skills = (root / name for root in _candidate_skill_roots(kb) for name in _READABLE_SKILLS)
    real_kb = real_path(kb)
    own = (real_kb / "wiki", real_kb / "AGENTAO.md", real_kb / "SCHEMA.md")
    return (
        *(real_path(d) for d in (kb / "raw", *skills)),
        *(p for p in own if not is_link(p)),
    )
