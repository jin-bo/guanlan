# MCP 宿主

`guanlan mcp` 是可选叠加层:一个**只读 MCP 服务端**,把 wiki 的检索/读页/图谱/体检/问答暴露为工具,给任意 MCP 客户端(Claude Code / Codex / Cursor …)使用。它是 P4 宿主层的**第二种传输**,支持两种通道:**stdio**(默认,由调用方作子进程拉起)与 **Streamable HTTP**(`--transport http`,跨进程 / 跨机)。

> 前置:`pip install 'guanlan-wiki[mcp]'`(带入官方 `mcp` SDK + anyio;HTTP 所需 uvicorn/starlette 随 SDK 一并到位,无额外依赖)。未装时 `guanlan mcp` 优雅降级、提示安装(退出码 `1`)。

## 启动(stdio,默认)

通常**不直接手跑**——由调用方 Agent 作子进程拉起。手动验证:

```bash
guanlan -C my-wiki mcp                    # 在 stdio 上起只读 MCP 服务端(默认)
guanlan -C my-wiki mcp --transport stdio  # 等价的显式写法
guanlan -C my-wiki mcp --model <id>       # 覆盖 ask 工具的模型(仅 ask 用)
```

## 启动(HTTP,跨进程 / 跨机)

`--transport http` 起 Streamable HTTP 传输,默认绑 `127.0.0.1:8766`,让**不同进程 / 不同机器**的 MCP 客户端连它:

```bash
# 同机跨进程(环回,免 token)
guanlan -C my-wiki mcp --transport http                 # 绑 127.0.0.1:8766
guanlan -C my-wiki mcp --transport http --port 9000

# 跨机(非环回:强制 token + 声明对外 Host)
GUANLAN_MCP_TOKEN=<你的密钥> \
guanlan -C my-wiki mcp --transport http \
  --host 0.0.0.0 --allowed-host kb.example.internal \
  --auth-token-env GUANLAN_MCP_TOKEN
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--transport {stdio,http}` | `stdio` | 传输通道;不带即 stdio、与旧行为字节等价 |
| `--host` | `127.0.0.1` | HTTP 绑定地址;非环回**必须**配 `--auth-token-env` |
| `--port` | `8766` | HTTP 端口(与 Web 的 8765 错开;须在 1–65535) |
| `--auth-token-env ENVVAR` | — | 从该环境变量读 bearer token(**绝不**命令行明文 / 落盘) |
| `--allowed-host HOST[:PORT]` | — | 额外放行的 `Host` 头(可重复);反代对外域名须显式补 |
| `--allow-ask` | 关 | HTTP 下显式暴露昂贵的 `ask` 工具(stdio 恒暴露) |
| `--kb ID=DIR` | — | 挂多个库(可重复),见下文「一个服务挂多个库」 |
| `--model` | — | 覆盖 `ask` 工具的 Agentao 模型(**仅 `ask` 用**) |

### HTTP 安全默认(记住这几条红线)

- **默认只绑 `127.0.0.1`**:与 Web 宿主同姿态,靠环回作信任边界。
- **非环回强制 token**:`--host` 非环回(如 `0.0.0.0`)时**必须**经 `--auth-token-env` 提供 bearer token,否则**拒绝启动**——绝不把无鉴权的 wiki 裸暴露到网络。token 只从环境变量读(空白 / 未设置一律拒启)。
- **绑通配符须声明对外 Host**:绑 `0.0.0.0`/`::` 时必须用 `--allowed-host` 指明客户端连接用的域名 / IP,否则 DNS-rebinding 防护会拒掉所有远程请求(此情形直接拒启并提示,替代"起而不可达")。
- **`ask` 默认不上网**:HTTP 下默认只暴露**七个零-LLM 工具**;`ask` 会拉起付费 LLM 子进程(成本 / DoS 面),须 `--allow-ask` 显式开。
- **`ask` 只读知识库资料**:它的 Agent 只能读 `wiki/`、`raw/`、`AGENTAO.md`、`SCHEMA.md` 和问答所需技能,读不到 `.env`、日志、`workspace/`、库外文件,也不跟随 `raw/` 内部指向库外的链接(`raw/` 整体链接到库外存储照旧可用)。stdio 与 HTTP 相同。这个限制**不管外部 MCP 服务器**:Agentao 配置(`~/.agentao/mcp.json` 或 `<库>/.agentao/mcp.json`)里设了 `"trust": true` 的服务器,它的只读工具仍会执行。开放 `ask` 前请确认其中没有能读本机文件的。
- **`ask` 能激活本机的其他技能**:包括 `~/.agentao/skills/` 里与知识库无关的。提问的人可能让模型说出这些技能的 `SKILL.md` 正文(技能目录里的其他文件读不到)。开放 `ask` 的机器上,不要在技能正文里写私密内容;有这种技能时,用单独的系统账号运行服务。
- **无状态**:HTTP 走 stateless 模式(无 `Mcp-Session-Id`、无事件重放)。
- **TLS 外置**:本体只出明文 HTTP;跨机加密请前置反代(caddy/nginx)或 SSH 隧道终止 TLS,转发到 `127.0.0.1:8766`。

### 探活与日志

> 在 Linux 上常驻运行、备份与恢复见 [Linux 部署](09-linux-部署.md)。

`GET /healthz` 供 systemd 定时检查、负载均衡等使用,**免 token**:

| 情况 | 响应 |
|---|---|
| 全部库可读 | `200 ok` |
| 任一库读不到,或 5 秒内没查完 | `503 unavailable` |
| `Host` / `Origin` 不在白名单 | `421` / `403`,与 `/mcp` 相同 |

- 这是**就绪检查**,不是存活检查:多库中坏一个,整个服务就报 503,其他库其实仍能查。别据此自动重启,重启修不好读不到的目录。
- 响应不写是哪个库,原因看日志。只有 `GET /healthz` 免 token,其他请求照旧要。
- 它只看目录读不读得到,不检查模型能不能用。

HTTP 服务的日志在 **stderr**,每条一行(systemd 下用 `journalctl -u <服务名>` 看):

```
2026-12-28 10:00:00 INFO MCP 服务已启动 http://127.0.0.1:8766/mcp 知识库 2 个
2026-12-28 10:03:12 WARNING 单库失败 tool=search kb=标准 kind=kb_unavailable ms=1
2026-12-28 10:05:40 WARNING 工具失败 tool=ask kb=制度 kind=agent_failed detail=runtime_error ms=8123
```

| `kind` | 含义 |
|---|---|
| `bad_request` | 调用方给错参数、库标识或页名(INFO 级,其余都是 WARNING) |
| `kb_unavailable` | 库目录读不到 |
| `agent_failed` | `ask` 没答成;`detail=agentao_not_found` 表示服务的 `PATH` 里没有 `agentao` |
| `timeout` | 跨库 `ask` 里这个库超过时限 |
| `merge_failed` | 跨库 `ask` 汇总失败,已改为按库分列 |
| `all_failed` | 选中的库全部失败(各库另有一行「单库失败」) |
| `internal` | 没料到的异常,`detail` 是异常类名 |

部分库失败时调用本身算成功,日志里仍有「单库失败」。日志**不记**问题、错误原文和 token。`ask` 的细节在 `<库>/agentao.log`(库只读时在 `~/.agentao/agentao.log`),那里有完整问答,要控制访问权限。

## 一个服务挂多个库

用可重复的 `--kb 标识=目录` 代替 `-C`(两者不能同用),stdio 与 HTTP 都支持:

```bash
guanlan mcp --transport http --kb 制度=/srv/kb/a --kb 标准=/srv/kb/b
```

标识就是接口里的 `kb_id`,只能用文字、数字、`_`、`-`、`.`;目录搬家时改路径、保留标识即可。各库的 `raw/`、`wiki/`、图谱仍各在自己的目录里。

| 工具 | 多库时的参数 | 返回里多出的字段 |
|---|---|---|
| `list_kbs` | 无 | `kbs`:每项 `kb_id`、`name`(目录名) |
| `search` | `kb_ids`:要查的库,不给即全部;`limit` 是**每库**条数 | 每条结果的 `kb_id`;`failed`:查不了的库,每项 `kb_id`、`error` |
| `read_page` / `list_pages` / `graph` / `health` / `lint` | `kb_id`:必填一个 | 无 |
| `ask` | `kb_ids`:必填,一个或多个 | `failed`:没查成的库,同 `search` |

- 漏给或写错标识会报错并列出可选的库。只挂一个库时都可以不给。
- 多库结果**按库分组、不混排**:两个库的 `score` 不可比。`pages_searched`、`matched` 是各库之和。
- 某个库读不到时,其他库照常返回,原因写在 `failed`;选中的库全部失败才报错。
- **不按库分权限**:一个 token 能查这个服务上的所有库。需要隔离就分开起服务。

一次完整调用(列库 → 选库检索 → 读页),`arguments` 与返回内容如下:

```jsonc
// tools/call list_kbs {}
{ "kbs": [ { "kb_id": "制度", "name": "a" }, { "kb_id": "标准", "name": "b" } ] }

// tools/call search { "query": "管理办法", "kb_ids": ["制度", "标准"], "limit": 5 }
{ "ok": true, "query": "管理办法", "pages_searched": 2, "matched": 2,
  "results": [
    { "kb_id": "制度", "page": "wiki/sources/管理办法.md", "title": "管理办法", "type": "source", "score": 1.57, "snippet": "…", "citation": { … } },
    { "kb_id": "标准", "page": "wiki/sources/管理办法.md", "title": "管理办法", "type": "source", "score": 1.57, "snippet": "…", "citation": { … } } ],
  "failed": [] }

// tools/call read_page { "kb_id": "制度", "path": "wiki/sources/管理办法.md" }
{ "path": "wiki/sources/管理办法.md", "title": "管理办法", "content": "…", "citations": [] }

// 需要观澜代答时(HTTP 须 --allow-ask):tools/call ask { "question": "采购要几家比价?", "kb_ids": ["制度"] }
{ "answer": "… [[管理办法]] …", "citations": [ … ], "failed": [] }

// 跨库:ask { "question": "采购和设备分别怎么管?", "kb_ids": ["制度", "标准"] }
{ "answer": "… [[制度:管理办法]] … [[标准:管理办法]] …", "citations": [ … ], "failed": [] }
```

### 跨库问答

`ask` 给多个 `kb_ids` 时,各库并行作答(最多 4 个同时),再调一次模型汇总成一份:

- **引用带库标识**:`[[制度:管理办法]]`。拆开后用 `read_page(kb_id="制度", name="管理办法")` 就能读到那页。只问一个库时引用仍是 `[[管理办法]]`。
- **费用**:问 N 个库要调 N+1 次模型。只有一个库答成时不再汇总。
- **单库失败或超时**:每个库限时 300 秒,从开始跑算起。没查成的库和原因写在 `failed`,答案末尾也会注明;全部没查成才报错。
- **汇总不可靠时按库分列**:汇总失败、超时(同样 300 秒),或引用了各库答案里没有的页,就直接返回各库答案,开头写明「未能汇总」。这项核对只管引用是否真有,不判断汇总的措辞是否准确。
- **注意模型配置**:各库作答用各自 `.env` 的模型,汇总用第一个答成的库的模型,所以**其他库的答案也会发给那个模型**。库之间不能共用模型服务时,不要放在一次 `ask` 里。

MCP 客户端的调用超时要设得够长(几个库加汇总可能要几分钟)。想更快更省,就用 `search` + `read_page` 由客户端自己汇总。

## 结构化引用

外部应用要把引用做成可点击链接时,用这些字段,不必自己解析 `[[…]]`:

| 工具 | 字段 | 内容 |
|---|---|---|
| `ask` | `citations` | 答案里的每处引用 |
| `search` | 每条结果的 `citation` | 命中 source 页时是它的来源文档,其他页为 `null` |
| `read_page` | `citations` | 传 `with_citations: true` 才填:本页的来源文档,以及正文中带行号的引用。可能比正文还长 |

```jsonc
{ "answer": "应每年检修([[标准甲|该标准]]:31)。",
  "citations": [
    { "ref": "[[标准甲|该标准]]:31", "kb_id": "标准",
      "page": "wiki/sources/标准甲.md", "title": "标准甲",
      "raw": "raw/std/标准甲.md", "raw_sha256": "…", "source_sha256": "…",
      "version_status": "verified",
      "line": 31, "line_end": null, "pdf_page": 5, "heading": "4.2 技术要求" } ],
  "failed": [] }
```

- **换成链接**:在答案里查找 `ref` 的原文并替换。同一页可能既有 `[[甲]]:31` 又有 `[[甲]]`,先换长的。
- **认出原件**:`source_sha256` 是上传原件的 SHA-256,拿它和你手里文件的指纹比对;`pdf_page` 是 PDF 的第几页。
- **能不能跳到具体位置,看 `version_status`**:只有 `verified`(原文与摘要页记录的版本一致)才给行号、页码和章节。`drifted` 是原文改过,`missing` 是原文不在了或读不了,`unknown` 是没有版本记录,这三种只能打开页面。
- 拿不准的一律为 `null`。引用实体页、概念页时没有来源文档;`ask` 的答案多半只引到页、不带行号。
- 观澜不生成网址,也不提供读取 `raw/` 的工具。

## 在客户端注册

**stdio**——登记为 stdio server:

```jsonc
{ "mcpServers": {
    "guanlan": { "command": "guanlan", "args": ["-C", "my-wiki", "mcp"] }
} }
```

**HTTP(同机,免 token):**

```jsonc
{ "mcpServers": {
    "guanlan-http": { "type": "streamable-http", "url": "http://127.0.0.1:8766/mcp" }
} }
```

**HTTP(跨机,经反代 + token):**

```jsonc
{ "mcpServers": {
    "guanlan-remote": {
      "type": "streamable-http",
      "url": "https://kb.example.internal/mcp",
      "headers": { "Authorization": "Bearer ${GUANLAN_MCP_TOKEN}" }
} } }
```

服务端侧配合 caddy/nginx 在前面终止 TLS 并转发到 `127.0.0.1:8766`。`--allowed-host kb.example.internal` **不可省**——反代通常透传原始 `Host: kb.example.internal`,不补进白名单会被 DNS-rebinding 防护拒掉。

## 只读工具

| 工具 | LLM? | 说明 |
|---|---|---|
| `list_kbs` | 否 | 列出本服务挂的知识库(`kb_id`、名称) |
| `search` | 否 | 整页召回(复用 `guanlan search` 内核);每条结果带 `kb_id` |
| `read_page` | 否 | 读一篇 wiki 页:按 `path`(`search` 结果里的 `page` 字段,带路径穿越防护)或按 `name`(页名、别名或正文里 `[[链接]]` 的文字,与 `check` 同一套解析,顺链不必再 `search`),两者恰好给一个 |
| `list_pages` | 否 | 列出内容页 |
| `graph` | 否 | 图谱(节点/边/社区/拓扑统计) |
| `health` | 否 | 体检报告;另带 `flash_pending`:待加深的快速收录页(没有时为空列表) |
| `lint` | 否 | lint 报告 |
| `ask` | **是** | 对知识库提问(复用 CLI-query 只读子进程路径) |

> **stdio 暴露全部八个**;**HTTP 默认只七个零-LLM 工具**,`ask` 需 `--allow-ask` 才出现。零-LLM 工具复用与 Web 读端点相同的内核;`ask` 走只读子进程(故 P4-8 嵌入坑不适用)。

## Skills(远端技能)

除工具外,`guanlan mcp` 还经 MCP Skills 扩展(`io.modelcontextprotocol/skills`)发布一个只读 skill:`guanlan-query`。它把「先 `search`、再 `read_page`、顺 `[[链接]]` 用 `read_page(name=…)`、据所读页面作答并引用来源、库里没有就明说」这套查询流程交给客户端的技能发现,由用户同意后激活。stdio 与 HTTP 都发布,沿用同一道 token 闸;不支持该扩展的客户端只看到工具,不受影响。skill 内容是静态的,随 guanlan 版本走;它只含查询流程,**不含** ingest/heal 等写工作流。

下面用 agentao 0.5.10 当客户端走一遍。客户端独立安装,与知识库所在环境无关:

```bash
uv tool install 'agentao[cli]==0.5.10' --with 'mcp>=2,<3'
```

`mcp>=2` 必须显式要求:agentao 自身允许 mcp 1.x,而 Skills 需要客户端 mcp 2.x,装成 1.x 时 skills 会被静默关掉、只剩工具。

在 `~/.agentao/mcp.json` 里登记,打开 `"skills": true`(只认字面量 `true`):

```jsonc
// stdio
{ "mcpServers": {
    "guanlan": { "command": "guanlan", "args": ["-C", "/path/to/kb", "mcp"],
                 "trust": true, "skills": true }
} }
```

```jsonc
// HTTP(先 export GUANLAN_MCP_TOKEN=... 并以 --auth-token-env GUANLAN_MCP_TOKEN 起服)
{ "mcpServers": {
    "guanlan": { "url": "http://127.0.0.1:8766/mcp",
                 "headers": { "Authorization": "Bearer ${GUANLAN_MCP_TOKEN}" },
                 "trust": true, "skills": true }
} }
```

环回且不设 token 时去掉 `headers`、加 `"oauth": false`(agentao 0.5.10 对没有 `Authorization` 头的 URL 型 server 默认走 OAuth)。

然后在一个**与知识库无关的空目录**里起**交互式** agentao,问一个本库领域的问题:

```bash
mkdir -p /tmp/elsewhere && cd /tmp/elsewhere && agentao
```

模型调 `activate_skill` 时终端会弹出同意提示(server、名字、描述、文件数、大小、清单指纹),同意后它按 skill 的流程调 `mcp_guanlan_search` / `mcp_guanlan_read_page` 作答并标注来源页。两点限制:

- **必须用交互式 `agentao`,不能用 `agentao run`**:无人值守的 `agentao run` 会拒绝激活远端 skill 的确认。
- **`"trust": true`**:agentao 对未标信任的 server 忽略工具的只读标注——只读模式下工具全被拒、默认模式下每次调用都要确认。观澜的工具都标了 `readOnlyHint`,标信任后只读模式可用且免确认。

## 设计要点

- **零写契约**:镜像 `--reader` 的零字节 KB 写入姿态——MCP **不做 convert**(写 `raw/` 与只读姿态冲突)。
- **不碰服务端会话状态**:MCP 客户端自持会话,故宿主无需服务端 session/conversation 状态(相比 Web 的最大减法)。
- **方向区别于 DESIGN 的「Tool 注入」**:这里是**观澜作 MCP 服务端**(把 wiki 暴露出去);DESIGN 的 Tool 注入是反方向——**Agentao 作 MCP 客户端**消费外部工具。
- **HTTP 的网络信任边界 ≠ 注入信任边界**:`--auth-token-env`/`--allowed-host` 管"谁能连、绑哪个地址",与 P4.11 的提示词注入防御是两条正交的信任线,不互相顶替。
- 是 **E2「远程 / scoped MCP」的前哨**;完整 OAuth / 多租户 source 级作用域留给 E2。

参见:仓库 [`docs/P4.10-MCP宿主.md`](../../P4.10-MCP宿主.md)、[`docs/P4.17-MCP远程传输.md`](../../P4.17-MCP远程传输.md)、[`docs/P4.24-MCP技能发布.md`](../../P4.24-MCP技能发布.md)、[`docs/P4.39-结构化引用.md`](../../P4.39-结构化引用.md)。
