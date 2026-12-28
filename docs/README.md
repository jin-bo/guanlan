# 观澜文档索引 / Docs Index

> 本目录是**面向开发的设计与规格**。想直接上手用观澜,先看 👉 **[用户指南 `guide/`](guide/)**(中英双语)。

## 入口

| | |
|---|---|
| 📖 [用户指南 `guide/`](guide/) | 安装、上手、各命令、Web/MCP/IM 宿主(中英双语) |
| 🏗️ [`DESIGN.md`](DESIGN.md) | 权威设计文档(完整设计、里程碑表、E1/E2 展望) |
| 📋 [`../CHANGELOG.md`](../CHANGELOG.md) | 版本与里程碑进展 |
| 🗒️ [`backlog/notes/`](backlog/notes/) | 待办/调研笔记(尚未排期) |

## 相位规格(按里程碑)

每篇是一个相位(或半相位)的设计与实现规格,记录当时的决策与契约。命名 `P{里程碑}.{子相位}`。

### P2 —— 最小闭环

- [P2-最小闭环](P2-最小闭环.md) —— `init` / `ingest` / `query` / `check` / `install-skill`,确定性写门禁 + `raw/` 快照
- [P2.1-摄入写入纪律](P2.1-摄入写入纪律.md) —— 写门禁既有页只增不毁:源不回退 `sources.dropped`(阻断+自愈) + 正文骤缩 `body.shrank`(警告)

### P3 —— 健康与图谱(零-LLM 维护)

- [P3-健康与图谱](P3-健康与图谱.md) —— `health` / `lint` / `graph`,`pages.py` 共享原语
- [P3.1-别名解析](P3.1-别名解析.md) —— frontmatter `aliases` 进入 `[[wikilink]]` 解析
- [P3.2-缺失实体物化](P3.2-缺失实体物化.md) —— `heal`:高频断链按需 LLM 建页
- [P3.3-规范标题页与别名收编](P3.3-规范标题页与别名收编.md)
- [P3.4-索引回填](P3.4-索引回填.md) —— `reindex`:磁盘页登记进 `index.md`
- [P3.5-图谱分析](P3.5-图谱分析.md) —— 确定性 Louvain 社区 + 拓扑 lint
- [P3.6-图论桥与割点](P3.6-图论桥与割点.md) —— 确定性 Tarjan 割边/割点
- [P3.7-语义审计](P3.7-语义审计.md) —— `audit`:漂移源确定性粗筛 + LLM 复核过期论断(走门禁)
- [P3.8-链接归一](P3.8-链接归一.md) —— `[[wikilink]]` 解析期消变体(零正文改写)
- [P3.9-源撤回](P3.9-源撤回.md) —— `remove`:人发起把误摄/已撤稿源移入 `.trash/`(零 LLM)
- [P3.10-页型目录一致性](P3.10-页型目录一致性.md) —— `health` 页型↔目录漂移 advisory
- [P3.11-断链最近页建议](P3.11-断链最近页建议.md) —— `lint` 断链/缺失实体附「疑似已有页」只读建议(零-LLM token overlap)
- [P3.12-知识库打包分享](P3.12-知识库打包分享.md) —— `guanlan zip`:白名单打包可分享 zip,默认排除私有配置/日志/会话/工作数据
- [P3.13-同名页检测](P3.13-同名页检测.md) —— `health.duplicate_stem`:stem 相同的页按名只能落到其一,advisory 报出
- [P3.14-引语核对](P3.14-引语核对.md) —— `guanlan quotes`:页面引号内文字是否逐字出自所引 raw(零 LLM、只读)

### P4 —— 可选宿主层(Web + MCP + IM)

- [P4-Web宿主](P4-Web宿主.md) —— `guanlan web`,读写分线、嵌入式只读聊天、HTTP/SSE 契约
- [P4.1-Web投喂](P4.1-Web投喂.md) —— `POST /api/raw` 粘贴存稿
- [P4.2-会话落盘](P4.2-会话落盘.md) —— 会话持久化/恢复
- [P4.3-Web-heal](P4.3-Web-heal.md) —— Web 端 heal 写作业
- [P4.4-Web斜杠命令](P4.4-Web斜杠命令.md) —— 斜杠命令 + 只读自省
- [P4.5-可写Web工作会话](P4.5-可写Web工作会话.md) —— `/mode workspace-write` + 三层写守卫
- [P4.6-Web上传与晋级](P4.6-Web上传与晋级.md) —— `POST /api/upload`,解析→人审→晋级
- [P4.6.1-暂存区确定性解析与图片晋级](P4.6.1-暂存区确定性解析与图片晋级.md)
- [P4.7-中英双语](P4.7-中英双语.md) —— 纯前端 i18n 界面切换
- [P4.8-Web回填](P4.8-Web回填.md) —— `query --backfill` 写作业
- [P4.9-只读多会话](P4.9-只读多会话.md) —— `guanlan web --reader` 只读多用户部署
- [P4.10-MCP宿主](P4.10-MCP宿主.md) —— `guanlan mcp` 只读 MCP 服务端(stdio)
- [P4.11-信任边界](P4.11-信任边界.md) —— 内容即数据 / 提示词注入防御(纯文档纪律)
- [P4.12-Web语义审计](P4.12-Web语义审计.md) —— Web 端 `audit` 写作业(预览漂移源组 → 复核 → 结构化回执)
- [P4.13-Web-mermaid渲染](P4.13-Web-mermaid渲染.md) —— Web 端 ```mermaid``` 围栏块浏览器内渲染成图(vendored UMD + strict 安全闸 + 优雅降级)
- [P4.14-Web数学化学代码渲染](P4.14-Web数学化学代码渲染.md) —— Web 端数学/化学(KaTeX+mhchem) + 代码高亮(highlight.js)渲染(vendored + trust:false 默认安全闸 + 失败保留源码)
- [P4.15-Web工具确认](P4.15-Web工具确认.md) —— 可写会话里的 ASK 工具改为浏览器内人确认 + `ask_user` 人在环(超时/断线一律默认拒绝)
- [P4.16-Web目标续跑](P4.16-Web目标续跑.md) —— `/goal` 长任务目标与自动续跑(宿主拥有的外层循环 + 时间/轮数预算 + 收尾轮)
- [P4.17-MCP远程传输](P4.17-MCP远程传输.md) —— `guanlan mcp --transport http`:官方 Streamable HTTP(localhost-first + bearer token 闸)
- [P4.18-MCP2.0迁移](P4.18-MCP2.0迁移.md) —— 底座迁到官方 SDK v2 / 协议 `2026-07-28`(等价迁移,旧客户端不掉线)
- [P4.19-Web-MCP诊断](P4.19-Web-MCP诊断.md) —— **反方向**:观澜作 MCP 客户端时被注入的外部 server 一览 + 显式连接检查(只读叠加层)
- [P4.20-Web-flint图表渲染](P4.20-Web-flint图表渲染.md) —— Web 端 ```flint``` 规格块浏览器内编译成数据图表(vendored ESM + 入口白名单/键域出口断言 + 三档失败文案)
- [P4.20.1-flint升级1.1](P4.20.1-flint升级1.1.md) —— **(已实现)** vendored flint 编译器 0.4.1 → 1.1.1(ECharts 版面改进);formatter 压平只剥 flint 自拼的 br/b/span、不再剥坏含尖括号的类别名;`flint-chart-author` 改为推荐 `field_display_names`
- [P4.21-IM宿主](P4.21-IM宿主.md) —— `guanlan im`:第三种传输,让人在微信/飞书里问知识库(平台无关核心 + 薄适配器;默认 deny 的白名单是新的信任线)
- [P4.21.1-IM日志出口](P4.21.1-IM日志出口.md) —— `guanlan im --log-level`:只作用于观澜自身 logger,不放开第三方 SDK 的 DEBUG
- [P4.22-IM可点引用](P4.22-IM可点引用.md) —— 答案里的 `[[引用]]` 在飞书里点一下就把那一页发回来(零 LLM 的 `/page` 平台无关 + 点击=一条**合成的入站消息**,五道闸原样复用)
- [P4.23-Agentao0.5.3接入](P4.23-Agentao0.5.3接入.md) —— 底座 0.4.17 → 0.5.3(沿用现有子进程 + 嵌入架构,无需迁 ACP);补上「模型到底有没有答出来」这道判定(`arun` 正常返回 ≠ 答出来了)、失败轮契约与 goal 无进展护栏、恢复时清模型专属推理数据、关后台子 Agent + 前台子 Agent 的工具继承
- [P4.24-MCP技能发布](P4.24-MCP技能发布.md) —— **(已实现,真机验收通过)** 经 MCP Skills 扩展发布只读 `guanlan-query` skill(issue #81):单个静态 SKILL.md + SDK `Extension` 接缝 + 现有传输与鉴权,清单与所发内容同一份字节;`read_page` 新增可选 `name` 按页名顺链;agentao 升级另案
- [P4.25-Web思考过程](P4.25-Web思考过程.md) —— **(已实现)** 把 agentao 早已发出、Web 一直丢弃的 `THINKING` 推理流经新 SSE 帧 `thinking` 显示为答案上方默认折叠的纯文本块(只显字数,无计时、无调用分段);不落盘、不回放、IM/MCP 不跟进,`reasoning_only` 时自动展开作证据
- [P4.26-Web子Agent进展跟踪](P4.26-Web子Agent进展跟踪.md) —— **(已实现)** 子 Agent 运行时在答案前显示一行:名称、最近观测轮次与工具、终态与耗时;transport 旁听口无状态投影,前端按上游 0.5.17 的 `child_task_id` 配对(依赖下限抬到 0.5.17),不接子会话转播通道
- [P4.27-Web图可视化](P4.27-Web图可视化.md) —— **(已实现)** Web 内交互式关系图:社区总览、社区展开、单页一跳邻域(零 LLM、零写)
- [P4.28-Web内嵌SVG渲染](P4.28-Web内嵌SVG渲染.md) —— **(已实现)** 页面里的 SVG 直接显示成图(前端内容渲染,同 P4.13/P4.20 位阶)
- [P4.29-Web切换模型](P4.29-Web切换模型.md) —— **(已实现)** 可写会话 `/model <provider>[/<model>]` 切换模型,只影响当前会话,凭据服务端解析
- [P4.30-一键入库](P4.30-一键入库.md) —— **(已实现)** 暂存区一键入库 + CLI `guanlan import`:解析→整理→拆分→确认→落 raw/→串行入库,任务清单可续跑;库级写锁
- [P4.30.1-标准文件整理](P4.30.1-标准文件整理.md) —— **(已实现)** 国家/行业标准(GB、GB/T…)的整理规则:条款层级、封面与前言识别、错乱文字层检测
- [P4.30.2-标准文件去冗余](P4.30.2-标准文件去冗余.md) —— **(已实现)** 标准文件删封面、版权页、页码、本标准号页眉、目次点线、空页锚点与 OCR 编造行
- [P4.30.3-标准库维护](P4.30.3-标准库维护.md) —— **(一、二期已实现)** 已入库标准的维护:`guanlan repair links` 修含「/」的标准号断链(一期);`guanlan repair raw` raw 重整后改引文行号、`quotes` 认标准封面字段(二期);结构体检(三期未实现)
- [P4.31-网址导入](P4.31-网址导入.md) —— **(已实现)** 「导入」面板从网址下载 + HTML 正文提取,接入一键入库
- [P4.32-目录批量入库](P4.32-目录批量入库.md) —— **(已实现)** `guanlan import <目录>`:一个目录 = 一个一键入库任务,统一预检确认一次
- [P4.33-Web后台任务](P4.33-Web后台任务.md) —— **(T1 已实现,T2 除残留进程写入阻止外已实现)** 补录/沉淀/heal/审计改为后台任务:任务中心列表与重启后记录不丢(T1);排队取消、运行中取消回滚到任务前像、中断任务处理与残留进程写入阻止(T2)
- [P4.34-Web体检](P4.34-Web体检.md) —— **(已实现)** Web 顶栏「校验 / 健康 / 巡检」合并为一个「体检」:`GET /api/doctor` 分组(必须修 / 建议处理 / 结构提示)、断链去重按目标聚合、并入待入库 / 漂移源 / 高频缺页并给出修复入口;CLI 三命令不变
- [P4.35-Web撤回源](P4.35-Web撤回源.md) —— **(已实现)** 摘要页「撤回此源」:单源或原件全部分卷,预览 → 确认 → 后台任务,与 CLI `remove` 同一计划
- [P4.36-Web回收区](P4.36-Web回收区.md) —— **(已实现)** `guanlan trash list/show/restore/purge` + 任务中心「回收区」页签:浏览、恢复撤回条目、单条彻底删除(带删除保护)
- [P4.38-MCP多库](P4.38-MCP多库.md) —— **(已实现)** `guanlan mcp --kb 标识=目录`(可重复):一个 MCP 服务挂多个库,检索可跨库、读页按库;`ask` 可跨库作答并汇总
- [P4.39-结构化引用](P4.39-结构化引用.md) —— **(已实现)** MCP 的 `ask` / `search` / `read_page` 另返回引用字段:Wiki 页、来源文档、版本、行号与页码,供外部应用做可点击引用
- [P4.40-外部入库CLI契约](P4.40-外部入库CLI契约.md) —— **(已实现)** 外部应用调用 `guanlan import`:指定任务号、稳定的 JSON 回执与错误码、重复提交语义

### P5 —— 语料规模化(多格式 + 检索)

- [P5.0-检索层](P5.0-检索层.md) —— `guanlan search`:零-LLM BM25 + CJK-2-gram 全页召回
- [P5.1-Web检索接入](P5.1-Web检索接入.md) —— 检索内核接入长驻 Web 进程 + 共享 `CorpusCache`
- [P5.2-多格式摄入](P5.2-多格式摄入.md) —— `guanlan convert`:PDF/DOCX/… → `raw/<slug>.md`
- [P5.2.1-图片落盘](P5.2.1-图片落盘.md) —— 转换图片随源落 `raw/images/<slug>/`
- [P5.2.2-MinerU4图片导出](P5.2.2-MinerU4图片导出.md) —— **(已实现)** MinerU 4 产物的图片引用写法改了,补上导出与残留引用提示
- [P5.3-检索backlink重排](P5.3-检索backlink重排.md) —— 确定性入链先验对 BM25 召回温和重排
- [P5.4-检索冷启动性能](P5.4-检索冷启动性能.md) —— 长驻进程启动预热 + singleflight 构建锁,消除首搜约 1 分钟的冷启动
- [P5.5-CLI问答画像](P5.5-CLI问答画像.md) —— **(已实现)** `guanlan query --profile <文件>`:库外短画像进系统提示,回答按提问者调整角度与详略
- [P5.5.1-画像默认路径](P5.5.1-画像默认路径.md) —— **(已实现)** 不给 `--profile` 时自动带 `~/.guanlan/USER.md`,`--no-profile` 单次关闭
- [P5.5.2-Web问答画像](P5.5.2-Web问答画像.md) —— **(已实现)** `guanlan web` 对话会话带画像,`/profile on|off` 逐会话开关;`--reader`、IM、MCP 不带
- [P5.6-快速收录](P5.6-快速收录.md) —— **(已实现)** `ingest --flash` / `import --flash`:写集限定在本篇摘要页、几十秒进库,以后再加深;`health`、Web 体检列待加深

### P6 —— 技能蒸馏(草案)

- [P6-技能蒸馏-草案](P6-技能蒸馏-草案.md) —— **(草案,暂缓进实现)** 把 `wiki/` 蒸馏成面向分发的 Anthropic Skill 草稿

## 其他

- [入库性能调研](backlog/notes/ingest-performance-research.md) —— 合成基准、评审修订与优化优先级（2026-10-17）
- [发布到-PyPI](发布到-PyPI.md) —— 发版操作记录
- [agentao-shell权限与permissions.json](agentao-shell权限与permissions.json.md) —— Agentao shell 权限参考

---

> 相位序号是阅读动线,不是严格依赖序;实际已实现到哪、各相位是否落地,以 [`../CLAUDE.md`](../CLAUDE.md) 顶部状态行与 [`../CHANGELOG.md`](../CHANGELOG.md) 为准。
