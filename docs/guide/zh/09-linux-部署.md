# Linux 部署与备份恢复

在 Linux 服务器上用 systemd 常驻运行远程 MCP,并备份、恢复知识库与入库任务状态。MCP 参数、探活与日志说明见 [MCP 宿主](06-mcp-宿主.md)。

> 本页步骤由仓库的「部署演练」工作流在 Ubuntu 虚拟机上实跑(`tests/deploy/drill.sh`,用真 agentao 连假模型)。其他发行版与真实模型没有在 CI 里验证。

用到的两个文件在仓库 [`deploy/`](https://github.com/jin-bo/guanlan/tree/main/deploy) 目录,不随 pip 安装,需另行下载:`systemd/guanlan-mcp.service`、`guanlan-backup.sh`。

## 目录一览

| 路径 | 内容 | 要备份吗 |
|---|---|---|
| `/opt/guanlan/venv` | 程序 | 否,可重装 |
| `/srv/guanlan/kb` | 知识库:`raw/`、`wiki/`、`workspace/`(入库任务状态)、`.trash/`、`.agentao/`(会话) | **是** |
| `/srv/guanlan/kb/.env` | 模型密钥 | 单独保管,不进备份 |
| `/etc/guanlan/mcp.env` | MCP token | 单独保管 |
| `/var/lib/guanlan` | 服务用户的主目录 | 见下 |
| └ `.guanlan/jobs/` | Web 任务回滚用的前像 | **是**,只备本库那份 |
| └ `.guanlan/im/` | IM 登录凭据与状态 | 脚本不备;用 IM 的话单独保管,丢了重新登录 |
| └ `.guanlan/USER.md` | 提问者画像 | 脚本不备;写过的话自己另存 |
| └ `.agentao/` | 技能、日志 | 否,技能会自动重装;自己改过的技能另行备份 |

## 安装

```bash
sudo useradd --system --create-home --home-dir /var/lib/guanlan --shell /usr/sbin/nologin guanlan
sudo install -d -o guanlan -g guanlan -m 750 /srv/guanlan

sudo python3 -m venv /opt/guanlan/venv          # Python 3.10+
sudo /opt/guanlan/venv/bin/pip install 'guanlan-wiki[mcp]'
```

以后的命令都以 `guanlan` 用户运行,先定义一个简写:

```bash
gl() { sudo -u guanlan env HOME=/var/lib/guanlan PATH=/opt/guanlan/venv/bin:/usr/bin:/bin guanlan "$@"; }

gl init /srv/guanlan/kb
sudo install -o guanlan -g guanlan -m 600 my-model.env /srv/guanlan/kb/.env   # 模型配置
```

**始终用同一个用户**:新建的页面权限是 `0600`,用别的用户(包括 root)入库,MCP 就读不到那些页。

## 起服务

```bash
sudo install -d -m 755 /etc/guanlan
echo "GUANLAN_MCP_TOKEN=$(openssl rand -hex 32)" | sudo install -m 600 /dev/stdin /etc/guanlan/mcp.env
sudo install -m 644 guanlan-mcp.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now guanlan-mcp
curl http://127.0.0.1:8766/healthz     # ok
```

服务只绑本机。跨机访问在前面加反向代理终止 TLS,并给 `ExecStart` 加上 `--allowed-host <对外域名>`。

改参数用 `sudo systemctl edit guanlan-mcp`,写一个空的 `ExecStart=` 再写新的:

- **挂多个库**:把 `-C /srv/guanlan/kb mcp` 换成 `mcp --kb 制度=/srv/guanlan/a --kb 标准=/srv/guanlan/b`。
- **开放问答**:加 `--allow-ask`。`ask` 会调用付费模型,单库时没有总时限,客户端自己要设超时。

这个单元让知识库对 MCP **只读**,`ask` 的日志因此写在 `/var/lib/guanlan/.agentao/agentao.log`,里面有完整问答。

## 入库

入库可能跑几个小时,别挂在 SSH 会话上,交给 systemd:

```bash
sudo systemd-run --unit=guanlan-import --uid=guanlan --gid=guanlan \
  --setenv=PATH=/opt/guanlan/venv/bin:/usr/bin:/bin --working-directory=/var/lib/guanlan \
  /opt/guanlan/venv/bin/guanlan -C /srv/guanlan/kb import /path/to/资料目录 --yes

journalctl -u guanlan-import -f                      # 看进度
gl -C /srv/guanlan/kb import --status                # 看任务

# 暂停:入完当前这篇就停。信号只发给主进程;`systemctl stop` 会立即中止当前这篇。
# 只在已开始入库后用:还在解析、拆分时会放弃整个任务,要重新导入
sudo kill -INT "$(systemctl show -p MainPID --value guanlan-import)"
```

继续时用同样的 `systemd-run`,把 `import …` 换成 `import --resume`。上次异常退出时,先 `sudo systemctl reset-failed guanlan-import`,否则单元名被占用。

资料要放在 `guanlan` 用户读得到的地方。PDF 等格式还需要装转换后端,见 [多格式转换](07-多格式转换.md)。入库时 MCP 照常服务,新页面随即可查。

## 日常检查

| 要看什么 | 命令 |
|---|---|
| 服务可用 | `curl -f http://127.0.0.1:8766/healthz`(失败时别自动重启,先看日志) |
| 错误日志 | `journalctl -u guanlan-mcp -p info -e`,各 `kind` 的含义见 [MCP 宿主](06-mcp-宿主.md#探活与日志) |
| `ask` 失败细节 | `/var/lib/guanlan/.agentao/agentao.log` |
| 入库任务 | `gl -C /srv/guanlan/kb import --status` |
| 知识库内容 | `gl -C /srv/guanlan/kb check` 与 `health` |

日志里出现 `detail=agentao_not_found`,说明单元里的 `PATH` 少了虚拟环境的 `bin`。

## 备份

先停掉会写知识库的服务,MCP 不用停:

```bash
sudo systemctl stop guanlan-web guanlan-im      # 装了才需要
sudo ./guanlan-backup.sh backup /srv/guanlan/kb /var/backups/guanlan
sudo systemctl start guanlan-web guanlan-im
```

- **为什么要停 Web**:Web 在写锁之外也会更新任务记录,边跑边备份,知识库与任务状态可能对不上。脚本发现 Web 或 IM 在运行会拒绝。
- 脚本备份期间占住写锁。正在入库时会拒绝;想现在就备份,先按「入库」一节暂停。同一台机器上别的库正在入库时也会拒绝。备份时别启动 Web。
- 一次备份是一个目录,带校验和,只有完整写完才会出现在最终名字下。
- `raw/`、`wiki/` 等若是指向库外的符号链接,脚本会拒绝:归档里只会有链接,没有内容。
- 备份里有对话记录、日志和全部资料;库里配过外部 MCP 的话,还有 `.agentao/mcp.json` 里的密钥。**按敏感数据存放**,并复制到别的机器。
- 服务设过 `GUANLAN_JOBS_HOME` 时,备份与恢复都要加 `--jobs-home <同一个目录>`。

每个库分别备份。`guanlan zip` 是用来分享的,不含任务状态,不能当备份。

## 恢复

```bash
sudo systemctl stop guanlan-mcp guanlan-web guanlan-im      # 停掉所有观澜服务
sudo mv /srv/guanlan/kb /srv/guanlan/kb.old                 # 旧库还在的话先移开,脚本不覆盖
sudo ./guanlan-backup.sh restore /var/backups/guanlan/kb-20261228T100000
sudo install -o guanlan -g guanlan -m 600 my-model.env /srv/guanlan/kb/.env
```

在原机器上恢复、又用过 Web 后台任务时,旧前像也还在,脚本会拒绝并给出目录(`/var/lib/guanlan/.guanlan/jobs/<16 位编号>`);把它也移到别处,再运行一次。

只能恢复到**原来的绝对路径**:前像按库的路径查找,换了路径,中断的 Web 任务就不能回滚。换机器时先按「安装」建好用户与目录;用户名不同就加 `--owner <用户>`。

启动前先核对:

```bash
gl -C /srv/guanlan/kb check
gl -C /srv/guanlan/kb health
gl -C /srv/guanlan/kb import --status
```

再启动 MCP,实际查一次(`search` 后用 `read_page` 读一页)。

### 恢复后的任务状态

| 备份时的状态 | 恢复后 | 怎么办 |
|---|---|---|
| 导入:正在解析、拆分 | 失败 | 重新导入 |
| 导入:等待确认 | 不变 | `import --resume --yes` |
| 导入:正在入库 | 已暂停 | `import --resume`:已完成的跳过,中断的那篇重做 |
| Web 任务:排队、等写锁 | 已取消 | 需要时重新提交 |
| Web 任务:正在执行,有前像 | 已中断 | 在任务中心选「回滚」或「保留现状」 |
| Web 任务:正在执行,前像不在 | 已中断,不能回滚 | 检查后决定是否重试 |
| Web 撤回、恢复任务 | 已写过为「已中断」,否则「已取消」 | 重新预览再提交一次 |

- 都不会自动重跑,不会悄悄花钱。
- **先处理中断的 Web 任务,再入库**:回滚会把那个任务开始之后新增的页面也移进 `.trash/`。
- Web 若提示有残留进程而阻止写入:换了机器或重启过,旧进程不可能还在,确认后解除即可。
