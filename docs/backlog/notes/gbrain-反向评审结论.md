# gbrain 反向评审结论（backlog）

> 状态：**反向评审结论，非排期项**。记录对 `../llm-wiki/gbrain`（v0.42.42、TypeScript/Bun、Postgres/PGLite、~146K 页的生产级"第二大脑"，CLI + MCP/HTTP 宿主）逐条款的"借不借/怎么落"研判，供后续排期参照。**本笔记不改变现状**。
>
> **进展更新（实现后回填）**：本笔记 §10 推荐排期的**四条零-LLM 借鉴全部已实现**——§2 检索 backlink 重排 = **P5.3** ✅、§3 finding 因果排序 ✅、§4 schema detect 漂移侦测 = **P3.10** ✅、§5 源撤回恢复窗 = **P3.9** ✅；§6 检索质量回放 = `tests/test_search_quality.py` ✅、§7 矛盾检测 = **P3.7** ✅。余下 §6 成本闸（存疑借）、§7 autopilot/SkillOpt（park=E3/P6）、§8 别借（E1/E2）未变。
> 关联：[`gbrain-知识库访问-tools设计.md`](gbrain-知识库访问-tools设计.md)（gbrain 的 92 个 op / scope 门控 / MCP 暴露事实梳理，本笔记的设计底稿）、[`openkb-反向评审结论.md`](openkb-反向评审结论.md)（同类反向评审先例）、[`next-milestone-and-graph-viz.md`](next-milestone-and-graph-viz.md)（反向评审收口先例）、[`cjk-retrieval-enhancements.md`](cjk-retrieval-enhancements.md)（检索增强线，§3 借点并入此线）、[`../../P5.0-检索层.md`](../../P5.0-检索层.md)、[`../../P3.7-语义审计.md`](../../P3.7-语义审计.md)、[`p3.7-语义审计-raw_digest写入主体未决.md`](p3.7-语义审计-raw_digest写入主体未决.md)、[`../../P6-技能蒸馏-草案.md`](../../P6-技能蒸馏-草案.md)、DESIGN §8（语义维护 / CJK 检索 / graph 增强）/ §7（路线表 E1·E2·E3）。
>
> **增量评审（2026-06-18 pull，commit `4ee530f3→9bf96db8`，v0.42.43–v0.42.51，9 版本 ~13K 行）**：见 **§11**。净新增可借两条——push-based `volunteer_context`（§11.1，强借）+ `advisor` 聚合器（§11.2，借）；外加 CI 卫生快赢（§11.3）。其余佐证或归并既有结论：spend controls 并入 §6 成本闸；honest freshness **观澜已领先**（同 §9）；git durability / federated read / DB pacing 别借（越界 / E2 / E1）。**本次同样只借形状、不借实现**。

## 0. 一句话 / 为什么记

gbrain 与观澜**同源不同量级**（同 Karpathy LLM Wiki 模式，但 gbrain 走"Postgres/PGLite + 持久向量索引 + durable 多相位后台 daemon"的生产级重路线）。它基本就是观澜 DESIGN §8 / **E1·E2·E3 那些被刻意推迟能力的参考实现**。逐条款过滤观澜红线（`guanlan/` 不携带业务智能 / 零-LLM 脚本 vs LLM 工作流 / `raw/` 不可变 + 源不回退 / markdown 唯一真相 + 派生物可重建 / 薄壳 / 故意绑 agentao / CJK 优先）后：**借鉴面很窄——大部分是对观澜"先 park 后排"路线的佐证**，真正不破红线可落的零-LLM 净新增只有 §2/§3/§4 三两条。**只借形状、不借实现**贯穿始终。

## 1. 总览表

| 条款（gbrain） | 结论 | 落点 / 去向 |
|---|---|---|
| **检索结果按反向链接/图信号确定性重排**（backlink boost，log 缩放） | 🟢 **强借**（零-LLM，观澜已有图邻接，查询期算、不落派生物） | 本笔记 §2 → 候选 `P5.x`，扩 `search.py` 排序 |
| **doctor 因果排序**（根因先于症状，`top_issues[]`） | 🟢 **小强借**（纯展示层，零-LLM） | 本笔记 §3 → `lint`/`health` finding 排序归口 |
| **`schema detect` 漂移侦测**（盘面页型聚类 vs `SCHEMA.md`） | 🟡 **窄借**（只借零-LLM detect 半，弃 LLM-suggest/mutate/migration） | 本笔记 §4 → 并入 health/lint 家族 advisory |
| **软删 + 恢复窗**（72h soft-delete → `purge` 硬删） | 🟡 **形状借**（佐证并加固源撤回） | 本笔记 §5 → 喂候选 `docs/P3.9-源撤回.md`（见 [openkb §5](openkb-反向评审结论.md)） |
| **检索质量回放评测**（录真实 query+结果 → replay 测代码回归） | 🟡 **借纪律**（落成 test fixture，非运行时命令）→ **已实现** | 本笔记 §6 → `tests/test_search_quality.py`（黄金集 P@k 回归闸） |
| **wrapper 侧成本闸**（`--max-usd`，超预算 abort） | 🟡 **存疑借**（需 1 行确认 agentao 是否已托底） | 本笔记 §6 → `ingest`/`query`/`backfill` |
| **矛盾检测**（LLM judge 配对 + 持久缓存，入 dream cycle） | 🔵 **已在路上** = P3.7；gbrain 仅佐证 + 加"缓存已判对"实现点 | 本笔记 §7 → [`P3.7-语义审计.md`](../../P3.7-语义审计.md) |
| **autopilot / 夜间富化**（daemon 多相位维护） | 🔵 **已 park** = DESIGN §8 / E3；gbrain 是带刺的反面参照 | 本笔记 §7 → E3 选型 |
| **SkillOpt**（把 `SKILL.md` 当可训练参数、按 eval 自变异） | 🔵 **关联 P6**（方向相反、自变异有风险，借 propose-only 安全形状） | 本笔记 §7 → [`P6-技能蒸馏-草案.md`](../../P6-技能蒸馏-草案.md) |
| Postgres/PGLite DB · 持久向量索引 · hybrid 向量检索 · query cache · RRF 融合 | 🅴 **E1，别借** | 本笔记 §8；DESIGN §8 检索增强 |
| durable minion 任务队列 · OAuth/HTTP MCP · 多脑租户 | 🅴 **E2，别借** | 本笔记 §8 |
| 多 provider embedding · 跨模型方差评测（Opus/Sonnet/Haiku） | 🔴 **别借**（故意绑 agentao） | 本笔记 §8 |
| schema mutate/migrate/retype 回填 · calibration/takes/Brier 评分 | 🔴 **别借**（过重 / 绑 DB / gbrain 专属预测域） | 本笔记 §8 |

> 观澜**已领先**、不该反向借（详 §9）：无状态图重建（无残留陈旧边——gbrain 自认 add-only 留 stale edge 是缺陷）、拓扑 lint（桥/割点/社区——gbrain 只把图用于检索加权、不做健康度）、`raw/` 不可变 + 快照门禁（gbrain 有软删但无等价的源不可变闸）、零-LLM/LLM 干净分档（gbrain 把结构修复与 LLM 合成揉进同一相位链）、薄壳（观澜 wrapper 不携带业务智能；gbrain **本身就是**那坨业务智能）。

## 2. 🟢 检索结果按反向链接确定性重排（强借，零-LLM）

- **形状**：gbrain hybrid 检索在 RRF 融合后叠了一串**确定性** boost——`backlink boost`（按入链数 log 缩放）、`exact-match`（标题短语/别名命中）、`salience`、`recency decay`、floor-ratio 门限。各 boost 只改名次、不改召回内核。
- **真实缺口**：观澜 P5.0 只做了 title/aliases **字段加权**（BM25F-lite：boost 只抬 `tf`），**没有用上图**。而 `graph.build_graph` 已经把邻接算好了——一页被越多页 `[[链接]]` 指向，越可能是该主题的枢纽页。
- **只借形状的落法**：把 BM25 命中页**按入链数做一道 log 缩放重排**——**零-LLM、确定性、字节稳定**，且**仍在查询期算、不落任何派生物**（不碰 P5.0 "markdown 唯一真相、无持久化派生"边界）。这是 gbrain 给观澜**最干净的一条净新增**。
- **⚠️ 须钉死**：复用同一 `tokenize` / `CorpusCache` 语料归口；boost **只改名次、不动 BM25 内核**（同 P5.0 字段加权"只抬 tf"纪律）；入链数取自 `graph` 同一邻接归口（与 `lint`/`graphstats` 不漂移）；reader / MCP 都该可用（非写，符合 P5.1 `is_read_only` 立场）；保持 byte-stable 输出（score 取整 + path tie-break）。
- **决策建议**：值得做，候选 `docs/P5.x`，并入 [`cjk-retrieval-enhancements.md`](cjk-retrieval-enhancements.md) 检索增强线（与"②同义词表 / E1 向量"并列为 BM25 之上的确定性增强）。**先于** E1 向量——它零基建、贴 P5.0 边界。

## 3. 🟢 finding 因果排序（小强借，纯展示层）

- **形状**：gbrain `doctor-cause-rank.ts` 把非 ok 检查**按根因优先**重排，`top_issues[]` 让 Agent 先修对的那个（根因在前、症状在后）。
- **真实缺口**：观澜 `lint` / `health` 现在是**平铺** findings。但 finding 间有因果（例：`health.index_missing_page` 是**因**，它引发的 `lint.orphan` / `broken_link` 是**果**；P3.4 reindex 修因后果自消）。平铺让人/Agent 可能先去手修症状。
- **只借形状的落法**：加一道**纯展示层的根因排序**——零-LLM、确定性，把上游因排在它引发的下游果之前。**不改 finding 集合、不改退出码**（仍 riding `EXIT_LINT_FINDINGS`），只改**输出顺序**。最小、零风险。
- **决策建议**：值得做，小到可随手落（同 `health`/`lint` 归口内排序）。不必单列里程碑；若留痕记 `docs/` 小条目。

## 4. 🟡 `schema detect` 漂移侦测（窄借，只借零-LLM 半）

- **形状**：gbrain `schema detect`（盘面文件聚类成建议页型）→ `suggest`（LLM 精修）→ `review-candidates --apply`（提升）→ `mutate`/`migrate`（改库 + retype 回填）。`path_prefix` → 页型推断是零-LLM 信号（`people/bob` → `person`）。
- **真实缺口**：观澜 `SCHEMA.md` 是**单文件人写配置**，无任何机制提醒"盘面已漂移出 `SCHEMA.md` 定义"（例：`concepts/` 下堆了 30 页但 `SCHEMA.md` 没定义 concept 型）。
- **只借形状的关键**：**只借最前面那道零-LLM detect**，做成 advisory（同 `health`/`lint` 档，riding `EXIT_LINT_FINDINGS`），报页型/目录与 `SCHEMA.md` 声明的漂移。**弃**后面 LLM-suggest + mutate/migration/retype 回填——过重、绑 DB、且 mutate 改内容越"wrapper 不携带业务智能"线。观澜 P3.4 reindex 的 **dir→section** 已是同一直觉（目录即结构信号），可复用其 dir 解析归口。
- **决策建议**：可做，但**排在 §2/§3 之后**（漂移侦测是 nice-to-have，不如检索重排/因果排序刚需）。候选并入 health/lint 家族，非新命令。

## 5. 🟡 软删 + 恢复窗（形状借，喂源撤回）

- **形状**：gbrain 删除走**软删 + 72h 恢复窗**——`pages` 行标 `deleted_at`/`archived`，`purge` 相位（cycle 末步）才硬删过期项；运营可恢复近期误删。
- **关联缺口**：观澜**无路**撤回误摄/已撤稿的源（`raw/` 不可变 + 源不回退把"只增"焊死）。OpenKB §5 `remove` 已把"源撤回"识别为运营刚需、候选 [`docs/P3.9-源撤回.md`](openkb-反向评审结论.md)（尚未起草）。
- **gbrain 加的那一点**：OpenKB `remove` 是**直接清理**；gbrain 的**恢复窗**是更稳的形状——撤回不立即硬删，先移入"回收态"（观澜无 DB，对应**移入 `.trash/` 带 TTL** 而非 `rm`），给一个反悔窗口。这与观澜"`raw/` 不可变"张力更小:不是改写源、是把源**整体移到回收区**，可恢复。
- **决策建议**：**喂进 P3.9 源撤回候选**——把"软删恢复窗"列为 `remove` 的实现选项之一（`--dry-run` 预览 + 移 `.trash/` + 可选 `--purge` 过期硬删），与 OpenKB §5 那条"删内容页谁来定"未决（同 [P3.7 raw_digest 写入主体未决](p3.7-语义审计-raw_digest写入主体未决.md) 一类）**一并拍**。本笔记不新开排期。

## 6. 🟡 检索质量回放 + 成本闸（借纪律 / 存疑借）

- **检索质量回放评测**（借纪律，非运行时命令）→ **已实现** `tests/test_search_quality.py`：gbrain `eval capture` 录真实 query+结果到 ndjson、`eval replay --against base` 用来 A/B 测代码改动是否回退检索质量（配 P@k / nDCG）。观澜现有 `tests/test_search.py` 是单测、**无检索质量回归闸**。落地形态：一个 16 页大语言模型领域微 wiki（committed `CORPUS`，页间真实 `[[wikilink]]` 喂 backlink、aliases 喂字段加权）+「query→期望命中页」黄金集（`GOLDEN`），跑产线冷算 `search_pages`（**带 P5.3 backlink 重排**），断言**确定性 P@1/recall@3/MRR 不回退** + 枢纽页 boost 上浮 + 「重排不把对的页挤下去」聚合护栏（boost 路径 primary-rank-1 命中数 ≥ 纯 BM25）+ 字节稳定 + 语料/黄金集自洽体检。**只借纪律**:确定性、零-LLM、零写盘、可 CI，**不**做 gbrain 那套运行时 `eval` 子命令 + 持久 capture（过重）。
- **wrapper 侧成本闸**（存疑借）：gbrain 每个 minion job 带 per-job USD `budget_cap`，超预算 abort（`--max-usd`、`--target-score` 配套）。观澜 `ingest`/`query`/`backfill` 走 agentao 子进程**无成本上限**。一道 wrapper 侧预算闸有用，但**成本归 agentao 托管**——**须先 1 行确认** agentao 是否已暴露 budget cap（同 [openkb §7](openkb-反向评审结论.md) invalid-YAML 那种"待 1 行确认"）：若已有则别重复；若无，wrapper 侧 `--max-usd` 是合法零-LLM 加固。低优先。

## 7. 🔵 已在路上 / 已 park（gbrain 仅佐证）

- **矛盾检测 → P3.7**：gbrain `eval suspected-contradictions` 用 LLM judge 扫页对、**持久缓存判过的对**（不重判）、并入每日 dream。这正是观澜 [`P3.7-语义审计.md`](../../P3.7-语义审计.md)（借自 swarmvault 双层分诊）。gbrain 唯一可加的实现点：**缓存已判页对**省重复 LLM 花费——记进 P3.7.x。其余（gbrain 单 LLM agent 自由漫游、报告 only 不写回）同 OpenKB linter，**再次佐证 P3.7"确定性 worklist → 门禁内复核 → 就地标注"更克制的方向**。
- **autopilot / 夜间富化 → E3**：gbrain autopilot daemon + 22 相位 dream cycle，是观澜 DESIGN §8 "nightly enrichment remain post-P5"的样板。但它也是**带刺的反面参照**：把零-LLM 结构修复（lint --fix / extract）和 LLM 合成（synthesize / consolidate / propose_takes）**揉进同一相位链**，正是观澜要避免的（零-LLM/LLM 干净分档）。E3 排期时参照其相位编排（"先修文件后建索引"的依赖序），但**保持分档**。
- **SkillOpt → P6**：gbrain SkillOpt 把 `SKILL.md` 当**可训练参数**、按 eval benchmark **自变异** skill markdown；bundled skill 安全：**propose-only、绝不自动变异**。与观澜 [`P6-技能蒸馏-草案.md`](../../P6-技能蒸馏-草案.md) **方向相反**（P6 = 把 wiki 子集蒸馏成可分发 skill；SkillOpt = 优化维护 skill 自身）。自变异有风险，**只值得借那条 propose-only 安全纪律**（自动改 skill 前先产 propose 供人审）。其余 park，记一笔。

## 8. 别借 · 分档（附理由）

- **整个 Postgres/PGLite + 持久向量索引 + hybrid 向量检索 + query cache + RRF 融合** 🅴：哲学其实**贴合**（gbrain "markdown 是真相、DB 是可重建索引"跟观澜一字不差，删源 → 软删 → 重 sync 收敛），但量级是另一回事——观澜 P5.0 故意 stateless、**无落盘派生物**。这整块 = E1（存储与检索升级）。记入 E1 选型（向量/rerank/持久索引作为可重建派生物），现在别动。
- **durable minion 队列 / OAuth / HTTP MCP / 多脑租户** 🅴：= E2（多租户/远程）。观澜 P4.9 reader + P4.10 MCP 是本地只读前驱，够了。gbrain 的 Postgres 后台任务队列（crash-safe、rate-lease、stall 检测）远超观澜单用户本地 in-memory FIFO 的需求。
- **多 provider embedding（16 recipes） / 跨模型方差评测（Opus/Sonnet/Haiku）** 🔴：撞 agentao 绑定红线（同 [openkb §7](openkb-反向评审结论.md) LiteLLM）。模型选择/成本归 agentao。
- **schema mutate/migrate/retype 回填** 🔴：过重 + 绑 DB + mutate 改内容越"wrapper 不携带业务智能"线（只借 §4 的零-LLM detect 半）。
- **calibration / takes / Brier 评分 / hindsight 叙事** 🔴：gbrain 是"个人预测打分"域（声明随时间被评判、算 Brier 分），观澜是**通用知识 wiki**，用例不可借。

## 9. 观澜已领先（不该反向借，作对照）

- **无状态图重建**：观澜 `graph` 每次从 markdown 全量重建，**无残留陈旧边**；gbrain add-only 提取（`ON CONFLICT DO NOTHING`），删链不删边，**自认留 stale edge 是缺陷**（TODOS v0.42.7 follow-up）。观澜**结构上更干净**。
- **拓扑 lint**：观澜 graphstats 做 Louvain 社区 + 图论桥/割点 + hub/silo 健康 finding；gbrain 把图**只用于检索加权**（backlink/relational boost），**不做拓扑健康度**。两者图能力在**不同轴**——观澜领先在"图谱健康分析"轴。
- **`raw/` 不可变 + 快照门禁**：观澜 `gate.snapshot_raw` → `EXIT_RAW_MUTATED` 确定性拦死任何源篡改；gbrain 有软删恢复窗但**无等价的源不可变闸**。
- **零-LLM / LLM 干净分档**：观澜 `init`/`check`/`health`/`lint`/`graph`/`reindex`/`convert` 全零-LLM，LLM 只在 `ingest`/`query`；gbrain 22 相位 dream **混编**结构修复与 LLM 合成。
- **薄壳**：观澜 `guanlan/` 不携带业务智能（业务住 skill + agentao）；gbrain **本身就是**那坨业务智能（大型 TS 代码库）。反向评审取其形、不取其重。

## 10. 建议排期顺序（park 后再排）—— ✅ 四条均已实现

1. **检索 backlink 重排（§2）** —— ✅ **已实现 = P5.3**（[`P5.3-检索backlink重排.md`](../../P5.3-检索backlink重排.md)），并入 [`cjk-retrieval-enhancements.md`](cjk-retrieval-enhancements.md) 第④档。
2. **finding 因果排序（§3）** —— ✅ **已实现**（`pages.order_findings` 归口，[`finding-因果排序.md`](../../finding-因果排序.md)）。
3. **`schema detect` 漂移侦测（§4）** —— ✅ **已实现 = P3.10**（[`P3.10-页型目录一致性.md`](../../P3.10-页型目录一致性.md)，health advisory）。
4. **源撤回恢复窗（§5）** —— ✅ **已实现 = P3.9**（[`P3.9-源撤回.md`](../../P3.9-源撤回.md)，`guanlan remove` 移 `.trash/` 恢复窗）。

其余（§6 成本闸 实证驱动 / §7 已在路上[P3.7 已实现]或已 park[E3/P6] / §8 别借[E1/E2]）不主动排。

## 11. 增量评审：v0.42.43–v0.42.51（2026-06-18 pull）

> 范围：本次 pull `4ee530f3→9bf96db8`，9 版本 ~13K 行。绝大部分是 gbrain 的 Postgres/jobs/minions/sync 重型管线（撞 E1/E2，无 DB 映射不过来）。过红线后净新增可借两条（§11.1/§11.2）+ 一条基建快赢（§11.3），其余佐证或归并既有结论。

| 条款（gbrain 本次） | 结论 | 落点 |
|---|---|---|
| **push-based context / `volunteer_context`**（v0.42.43，零-LLM 主动献页） | 🟢 **强借**（零-LLM、查询期算、不落派生物、复用 index/aliases + 现成只读 MCP） | §11.1 → 候选 P6.x，并入检索增强线 |
| **`gbrain advisor`**（v0.42.47，只读排序"接下来做什么"+ fix 命令） | 🟢 **借**（展示/聚合层，零-LLM，聚合 check/health/lint/audit） | §11.2 → health/lint 家族聚合，承 §3 |
| **CI 卫生**（v0.42.50，concurrency 取消旧跑 / job timeout / actionlint） | 🟢 **快赢**（纯仓库基建，已有 ci.yml/release.yml） | §11.3 |
| **brain-resident skillpack**（v0.42.47，脑库自带 skill 包） | 🔵 **关联 P6**（与"引擎装一次"张力，只借"脑带操作手册"形状） | §11.4 → P6 |
| **spend controls / delta-aware 估价**（v0.42.45） | 🟡 **并入 §6 成本闸**（新增可借：自描述闸消息 + 非交互 auto-defer；仍待 agentao 1 行确认） | §6 |
| **honest freshness / checkpoint**（v0.42.51） | 🔵 **观澜已领先**（`raw_digest`+`audit` 更干净；gbrain 新意仅"live lock 区分跑/卡"= 并发长 sync，同步 CLI 无此场景） | §9 |
| git durability 自托管（v0.42.48）/ federated read scope（v0.42.46）/ DB-contention pacing（v0.42.49） | 🅴 **别借** | 越界（不替用户管 git）/ E2（单本地用户无授权）/ E1（无 DB） |

### 11.1 🟢 push-based context / `volunteer_context`（强借，零-LLM）

- **形状**：gbrain 把检索从 pull-only 反转——零-LLM、确定性地从近 N 轮对话抽实体（大写串 / `@handle` / 近期+频次显著性）→ 经 alias 表 / 精确标题 / slug 后缀解析 → 带**诚实置信度**（alias 0.9 / 精确标题 0.8 / slug 后缀 0.6，多轮或最新轮 +0.05）主动"献出"页指针 + 一句模板 rationale；门槛 0.7、最多 3 页（硬顶 5）、去重已出现 slug。三通道（reflex 引擎内自动 / `volunteer_context` op / `watch` 流）共享同一零-LLM 核。
- **真实缺口**：观澜 `query` 仍是纯 pull——Agent 得"想到去问"才读 index；这恰是 Karpathy wiki"别每次重 RAG"卖点里观澜尚缺的主动面。
- **只借形状的落法**：零-LLM `guanlan volunteer-context` + **挂到 P4.10 已有的只读 MCP server**（加 `volunteer_context` 工具，几乎零架构成本）。解析表**直接复用 `index.md` + 各页 `aliases`**（观澜天然就有 gbrain 的 alias 表 / 标题表）；置信度刻度照抄起步。**全程查询期算、不落任何派生物**（守 P5.0 边界）；reader/MCP 皆可用（符 P5.1 `is_read_only`）；byte-stable 输出。
- **暂缓**：gbrain 的 volunteered-vs-used 反馈日志依赖 DB——观澜无库，先不做或轻量文件日志，低优先；privacy fence strip 观澜无对应物，N/A。
- **决策**：值得做，是本次 pull **最干净的净新增**（同 §2 backlink 重排的成色）。候选并入 [`cjk-retrieval-enhancements.md`](cjk-retrieval-enhancements.md) 检索增强线 / 候选 P6.x。

### 11.2 🟢 `gbrain advisor`（借，展示/聚合层，零-LLM）

- **形状**：`gbrain advisor` 读脑库状态，回**排序的只读"接下来该做什么"**——每条带 severity + 现成 `fix.command_argv`；`--json` + 按严重度 exit code；配薄 SKILL + weekly cron recipe（只报"自上次以来新增"、动手前必问）。严格只读、`--apply` 也要显式确认。
- **真实缺口**：观澜 `check` / `health` / `lint` / `audit` 是**四个各自独立**的诊断命令，各吐平铺 findings，**无一个跨命令、按杠杆排序的"这本 KB 现在最该做的 1-3 件事"聚合器 + 可粘贴 fix 命令**。这是 §3 finding 因果排序（已实现，单命令内排序）的**跨命令上卷**。
- **只借形状的落法**：零-LLM 聚合器，归并已有信号并按严重度排序，每条配现成命令——stub/孤儿/断链（health/lint）、missing-entity≥N→`heal`、index 漂移→`reindex`、source-drift（audit `raw_digest` 对不上）→ re-ingest、未 convert 的 `raw/`、未 resolved 的 `## ⚠️ 矛盾与存疑`。复用 `--strict` exit 6 口径。薄 SKILL + cron"新增 delta"。只读、动手前问——对齐 P4.15 `ask_user` 人在环。
- **决策**：值得做，落在 health/lint 家族（聚合命令或 `health --advise`），非重活。承 §3 因果排序。

### 11.3 🟢 CI 卫生（快赢，纯基建）

观澜有 `.github/workflows/{ci,release}.yml`。直接抄三样低成本：`concurrency` 按 PR 取消被取代的旧跑、每 job `timeout-minutes`（避免卡死 job 跑满 6h）、`actionlint`(SHA-pin) 在改 workflow 时校验 YAML。十几行纯收益，与里程碑无关、随手可落。

### 11.4 🔵 brain-resident skillpack（关联 P6）

gbrain 让脑库**自带 skillpack**（随该库版本化、连入的 harness 即被 offer）。与观澜"引擎装一次、不随每个库复制"（`SCHEMA.md` 才是每库配置）**有张力**，不照搬。但"脑库随身带操作手册"的**形状**与 [`../../P6-技能蒸馏-草案.md`](../../P6-技能蒸馏-草案.md)（把 wiki 子集蒸馏成可分发 skill）邻接——记一笔，park 到 P6 选型时连同 [`p6-技能蒸馏-工作法归属未决.md`](p6-技能蒸馏-工作法归属未决.md) 一并拍。

## 12. 增量评审：v0.42.52/53（2026-06-30 pull）—— 转入「审己」视角

> 范围：本次 pull `9bf96db8→814258dd`，仅 2 commit（v0.42.52 autopilot 死任务风暴 / supervisor 楔死 / sync·status·minion 可靠性；v0.42.53 `op_checkpoints` jsonb 双编码致每次 sync 中止 + 全仓同类清扫 + CI 静态守卫）。**90% 是 gbrain 重型架构的运维修复，对观澜架构上不适用** —— 故本次不走 feature-borrow，而是把每类修复当**探针反向审观澜自己的代码**。

把 gbrain 这批 bug 当审计清单钓出**观澜自身 6 条真缺陷 + 一批低危一致性**，并区分「设计上安全」的旁证 —— 详见专篇 **[`gbrain-v0.42.53-反向审计-guanlan缺陷.md`](gbrain-v0.42.53-反向审计-guanlan缺陷.md)**。摘要：**②**（`read_goal`/`_prune` 漏 `AttributeError` 致毒 sidecar 永久 500）+ **③**（convert 非 ASCII 路径走 locale 解码）**本次已修 + 回归测试**；**①**（续跑循环零前向进展感知，常态烧满 25 轮）/ **④**（convert 无超时）/ **⑤**（续跑路径 D 漏计时间）/ **⑥**（convert 真后端 pypdf+LANG parity 测试）/ **⑦**（非原子写等低危一致性）**落 backlog**。状态诚实 / `-C` 作用域 / `raw/` 只读 / 单写者 single-flight 等 gbrain 坑，观澜已结构性做对（旁证）。

## 13. 增量评审：v0.42.59–v0.50.0（2026-09-13 pull）

> 范围：本次 pull `a25209bb→a6be012a`，**729 commits / 3656 文件 / +60.4 万行**，跨 101 个发布（v0.42.59…v0.50.0）。体量九成落在本笔记 §8 既有分档没动过的地方（授权码连接/托管多 agent = E2；backup-restore + Postgres 引擎检测 = E1/E2；reranker provider 日落 = E1 + agentao 绑定红线；dream 22 相位与 retriage = E3）。

本轮结论**经一轮评审修订后收窄**——详见专篇 **[`gbrain-v0.50-反向评审.md`](gbrain-v0.50-反向评审.md)**。摘要：**① 确认一条**——gbrain 0.48.4 ranker wave 的纪律（每个移动过的排序默认值都带预注册收据、调参集与回归闸集分开）值得借；观澜 `BACKLINK_WEIGHT=0.5` **没有任何实测**，而 `tests/test_search_quality.py` 的断言方向是对的、**缺的是困难语料**（每条 GOLDEN 的 primary 靠标题精确命中赢，故 W 取 0 还是 2 都绿）。注意**不是"同一个坑"**：gbrain 那道门的触发条件是"只有向量臂投票"，观澜 BM25 是唯一臂，借的是同一类风险而非同一个 bug。**② 一条基建**——CI 装了四个 extra 但没有任何东西验证它们真装上了（`importorskip` 的 skip 照样绿），workflow 里加一个 import step 即可，且须如实写明它只证明依赖可导入、不证明测试执行。**③ 两条不排期**——"数字字面缺失提示"（借 gbrain 0.47.8 的 warn-only 那半）**只能测字面存在、不能证明事实有据**（张冠李戴照过、合法派生误报），降为待验证提案、先离线量误报率、任何阶段不接写门禁；heal 重复重试**是 P3.2 §10 风险与 §11 后续工作早已逐字记录的在案取舍**（决策P3.2-12 明确不要求机器跳过信号），**暂缓**、等实际成本证据。已覆盖项：`--json` stdout 纯净、`atom_provenance_drift`、slug 边界校验。

## 14. 增量评审：v0.50.1–v0.60.526（2026-10-31 pull）

> 范围：`a6be012a→23b28ebe`，7865 个非合并提交、920 个发布。约八成是 DB 基建，其余全落在 §8 既有的 E1/E2/E3 分档里，**功能面无可借**。

详见专篇 **[`gbrain-v0.60-反向评审.md`](gbrain-v0.60-反向评审.md)**。摘要：把 gbrain 修的 bug 当探针，照出观澜三处真缺陷并已修——**YAML 别名炸弹**经 Web 序列化 `meta` 时膨胀（228 字节 → 3 MB，每层 ×9），loader 改为拒绝别名；**一张非 UTF-8 页让 `check` 与写门禁整体崩溃**，改报 `page.not_utf8` 后其余页照扫；**IM 核心「不按平台分支」的守卫测试恒绿**（剥字符串 token 时把平台名一起剥了），改走 AST 并配反例。另有五条零状态窄借待排（raw 遍历不完整、时序变化判定条件、相对日期、命中总数、YAML 1.1 隐式类型报错）。

## 15. 增量评审：v0.60.791–v0.60.794（2026-12-01 当日合并）

> 范围：北京时间 2026-12-01 当日合入 `master` 的约 45 个 PR（`origin/master` 至 `37ecfc71`）。大半是 Rust 存储引擎、Postgres shadow 模式、多用户访问控制、OpenClaw / Codex 接入、模型价格表与 CI 分片，属 §8 既有 E1/E2 分档。下面只记与观澜相关的七条，每条都先核了「观澜已有 / 已显式推后」。**只借形状、不借实现。**

### 15.1 🟡 窄借（零 LLM、零新状态）

| # | gbrain | 观澜现状 | 借法 | 状态 |
|---|---|---|---|---|
| 1 | `gbrain conflicts <slug>` / MCP `find_conflicts`（#10815、#10846）：读时生成、只读，每个值带出处，**不替用户选哪个对** | `## ⚠️ 资料冲突与待核` 有固定格式（`conventions.md`「冲突与待核标记」），Agent 写、MCP 查询技能读单页时会转述，但**缺全库结构化汇总** | 首版做成 Web 体检里的「未决冲突与待核」清单：按需读 Markdown，判断与状态流转仍归 Agent。设计修正与两库实测见 §15.4 | 待排 |
| 2 | 技能优化器的守卫（#10814）：标 `[pinned]` 的行须逐字保留；安全类规则按类计数，改写后条数不得少于原稿（改措辞、合并都行，删掉一条就拒） | 技能常改写（STE 英文 A/B、`heal.md` 重写），但 `tests/test_skill.py` 只钉引用链接与安装行为，**没有测试钉红线条文仍在**（`raw/` 只读、引语逐字、冲突节格式、`时序变化` 判定依据） | 加一条测试：列出各技能文件必须含的关键句 / 关键词，改写悄悄删掉一条红线就变红 | 待排 |
| 3 | 撤销技能时保留被替换的版本、手改技能记进保存日志（#10799、#10822） | `install-skill --force` 直接 `shutil.rmtree` 已装目录，手改内容无从找回 | 与随包版本不一致时先移到库外备份再装 | ✅ 已实现（本笔记同分支，见 CHANGELOG） |

**别借的那半**：gbrain 冲突视图靠正则从英文正文抽「实体 … 属性词 + 大写 / 数字值」，中文无大写信号，照搬不成立；观澜的冲突**识别**继续留在 Agent 那一层，wrapper 只读固定格式。

### 15.2 🔵 仅记一笔

- **段落级引用锚点**（#10815，`p-<12 hex>` = 规范化段落文本的哈希）：段落不变锚点就不变，同页别的段落改了不会误判引用过期。观澜漂移按 raw 哈希、以整页为单位，而 raw 不可变，眼下用不上；将来若做「综合页随被引页过期」，照这个形状。会新增状态，现不做。
- **体检 `--priority p0`**（#10810）：观澜已有且更省——`doctor.py` 阻断组直接复用 `gate.partition_violations`，不另维护白名单；gbrain 则要额外一条测试保证每个检查都被归了类。
- **人物去重误合并**（#10844：共用角色邮箱、音译变体、婚前姓、Terry/Terri）：观澜 P3.13 同名页检测、P3.3 别名收编只给建议、不自动合并，无同类风险。
- **下划线「退役」目录默认不扫**（#10869）：观澜有 `.trash/` 与页型目录归类检查，不需要。

### 15.3 别借

时间维度事实历史（#10865）、对话事实增量抽取（#10867）：都建在事实数据库上，撞「markdown 唯一真相」。外部动作守卫（#10809、#10795）：观澜由 P4.15 工具确认覆盖。

### 15.4 冲突清单：两库实测与实现结论（2026-12-01）

对 §15.1 第 1 条的外部评审意见，在两个真实库（下称库甲、库乙，各约 1700 / 1600 页）上做了只读扫描核对。

**更正 §15.1 原判据。** 「两边都 `open` 才算未决」来自 gbrain 把两条事实分开存储的模型。观澜一条双边记录在**一行**里写两侧断言、各自出处和**一个共享状态**，套用原判据会漏掉全部冲突。改为：**一条 `open` 记录即入列**；双边条目省略类型时按约定归 `数据冲突`。

**实测数据**（扫描含 `overview.md`；两库都没有旧标题 `矛盾与存疑`）：

| | 库甲 | 库乙 |
|---|---|---|
| 含冲突节的页 | 1236 | 1572 |
| 条目 / 其中 `open` | 5848 / 4610 | 8042 / 7794 |
| **双边（↔）`open`** | **33** | **81** |
| 严格符合约定格式 | 21% | 99.5% |
| 读不出状态 | 18% | 0.4% |
| 类型不在四种约定内 | 约 1600 条、近百种写法 | 59 |

三点观察决定了实现范围：

1. **能推进结案的是双边 `open`，量小。** 两库合计约一百条。按库内原文定向复核了其中三条（库甲两条、库乙一条），全部可结案；其中库甲两条写着「相关原文未入库」，实际两份被引资料早在该页最后更新前就已入库——这句「未入库」写下时就不成立。
2. **单边待核上万条，清单翻不完。** 处理时按页打开即可；为它做分页、筛选、归组，维护成本高于收益。
3. **「声称未入库、但现已入库」做不成通用的零 LLM 规则。** 库乙靠专门的编号正则命中约 100 条，但正则只适用于该库的资料编号；改用与领域无关的「窗口与 source 页名共享连续串」，误报明显（同一系列不同编号、同一丛书不同分册互相匹配）。不进清单，改在技能规则里根治（见下）。

**实现（两个 PR，先后顺序）：**

1. **技能规则（只改文字）**：写「未入库」前须先在 `index.md` 按题名或编号查；状态写法须严格按约定格式，并给出反例。库甲遵守率只有 21%，属于 STE 英文实验所说「遵守差、改约束才有用」的情形。
2. **冲突清单（零 LLM、只读）**：
   - `guanlan/conflicts.py` 扫描 `wiki/`（含 `overview.md`），**只认约定格式**；冲突节内不合格式的列表行计为「无法识别」，记页与行号，不猜类型。
   - CLI `guanlan conflicts [--json]`：列全部双边 `open`（所在页、原记录、出处）；单边只按类型计数；末尾给无法识别条数与最多的几页。
   - Web 体检加一类，放 `status` 分组（信息，不计入问题总数），条目为双边 `open`，沿用现有「前 50 条 + 还有 N 条」。
   - 测试含一条「本该报出却可能被吞掉」的用例：不合格式的行必须进「无法识别」。

**能力上限**：只读约定格式的行；不判断冲突真假、不改状态，结案仍归 Agent；不合格式的行如实计数，不当作「没有记录」。

**不做**：多页重复记录归组、「未入库但已入库」检测、MCP 接口、新增状态（如「已说明、长期存在」；库乙 17 条双边 `时序变化` 里 12 条属此类）、自动结案、接写门禁。

**何时扩展**：技能规则改后一段时间，真实库「无法识别」仍高于两成，再考虑兼容常见不规范写法；出现跨库维护或自动化消费需求，再接 MCP；多页重复记录造成结案不同步，再做归组。
