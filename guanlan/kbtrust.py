"""agentao ≥0.5.27 项目信任门的观澜口径：`-C` 指定的知识库，就是本次会话信任的项目。

agentao 0.5.27 起，项目的 `.env`、`skills/`、`.agentao/mcp.json` 只在项目被信任时加载（设计见 agentao
`docs/design/project-trust-gate.md`）；未信任时 `agentao run` 照跑但扣下这些资源，知识库 `.env` 里的模型
key 读不到，ingest 报「没有 key」。观澜的每条命令都由用户用 `-C`（或当前目录）明确指定知识库，相当于
agentao 设计里「CI 上自己的 checkout」：本次运行信任它，**不写** `~/.agentao/trusted_projects.json`。

项目根取知识库目录本身（`explicit=True`），不按 agentao 的规则向上找 `.git` / `.agentao`：知识库嵌在别的
git 仓库里时（开发态的 `kbs/<库>`），读的仍是 `<库>/.env`，与升级前一致。

`agentao run` 子进程只有不带路径的 `--trust-project`，项目根按上找规则定，与这里可能不同；故子进程的环境由
`session_env` 在父进程里按本判定算好再传入（`runtime.envelope_child_env`），模型 key 不依赖子进程自己找
`.env`。`session_env` / `load_env_files` 在 agentao 的私有模块 `agentao._env` 里，`tests/test_agentao_contract.py`
守着它们的行为。
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agentao.trust import TrustDecision


def kb_trust(root: Path) -> TrustDecision:
    """知识库 `root` 的会话级信任判定：项目根就是 `root`，本次信任，不读也不写信任记录。"""
    from agentao.trust import decide, resolve_project_root

    return decide(resolve_project_root(Path(root), explicit=True), mode="trusted")


def child_trust_matches_kb(root: Path) -> bool:
    """`agentao run --trust-project`（不带路径）信任的项目根是否就是知识库本身。

    子进程按 agentao 的上找规则定项目根：库嵌在别的 git 仓库（或带项目配置的 `.agentao`）里时，
    那是外层仓库根——不带路径的 `--trust-project` 会把用户没指定的外层仓库的 `.env`、`skills/`、
    `.agentao/mcp.json` 一并信任。只有两者一致时才该带这个标志。"""
    from agentao.trust import resolve_project_root

    return resolve_project_root(Path(root)) == resolve_project_root(Path(root), explicit=True)


def kb_session_env(root: Path) -> dict[str, str]:
    """知识库会话看到的环境（新字典，不写 `os.environ`）：进程环境 → `<库>/.env` → `~/.env`，no-override，
    空值视同未设。给 `agentao run` 子进程用。"""
    from agentao._env import session_env

    return session_env(kb_trust(root))


def load_kb_env(root: Path) -> None:
    """把 `<库>/.env` 与 `~/.env` 载入 `os.environ`（no-override，幂等）。

    只给只服务一个知识库的进程用（`guanlan web` / `guanlan im`）：与 agentao CLI 在单项目进程里的做法相同。
    要在任何下载、建会话、读平台凭据之前调用。"""
    from agentao._env import load_env_files

    from .errors import EXIT_USAGE, GuanlanError

    try:
        load_env_files(kb_trust(root))
    except (OSError, ValueError) as exc:  # 权限、非 UTF-8 编码等：报清楚，不在启动时抛 traceback
        raise GuanlanError(
            f"读不了知识库或用户目录下的 `.env`（{exc}）。确认它可读且是 UTF-8 编码。", exit_code=EXIT_USAGE
        ) from exc
