# flint 多后端研判

> 状态：**调研笔记，结论 = 不排期**。所有字节数均为实测（2026-11-29，`flint-chart@1.1.1` = npm `latest`）。
> 图型数为对各 dist 中 `chart: "…"` 字面量的静态计数，可能有个位数误差（未执行下载的 dist）。
>
> 关联：[`../../P4.20-Web-flint图表渲染.md`](../../P4.20-Web-flint图表渲染.md) 决策P4.20-2（后端只取 ECharts）、
> [`../../P4.20.1-flint升级1.1.md`](../../P4.20.1-flint升级1.1.md) §1.2（主题 / 交互 / 地图要换后端才拿得到）、
> [`flint-chart-集成研判.md`](flint-chart-集成研判.md) §2.2（0.4.1 时的后端取舍）与 §4（`flint-py` 触发条件）。

## 0. 一句话结论

**决策P4.20-2 的前提没有放松，反而收紧了。** 1.1.1 的 Vega-Lite / Plotly 编译器**不再自包含**（出现 bare import），
要接就得引入 import map 或打包步，碰决策P4-3「前端无构建」底线；Chart.js 是 ECharts 的严格子集且只出 canvas；
image-charts 把数据发往外部 SaaS，直接否。`flint-py` 仍未上 PyPI。⇒ **维持 ECharts 单后端。**

## 1. 上游各后端实测

| 后端 | 编译器 `dist/<b>/index.js` | 自包含 | 图型数 | 还需的渲染器运行时 |
|---|---|---|---|---|
| **ECharts（现用）** | 741,848 B | ✅ 零 bare import、零动态 `import(` | 37 | `echarts.min.js`（已 vendored，6.1.0） |
| Vega-Lite | 1,609,409 B | ❌ `from 'd3-geo'` / `'d3-time-format'` / `'d3-time'`；5 处 `import('flint-chart/geo/lazy/…')` | 39 | vega 521,123 + vega-lite 257,954 + vega-embed 61,258 + vega-interpreter 5,819 ≈ 846 KB（v6/v7/v2） |
| Plotly | 927,915 B | ❌ `from 'd3-geo'` | 38 | `plotly.min.js` 4,851,164 B；basic 版 1,119,926 B |
| Chart.js | 481,787 B | ✅ | 22 | `chart.umd.min.js` 212,619 B；时间轴另需 date adapter |
| Excel | 171,312 B | ✅ | 18 | 无——产出 Office.js / xlsx 工件 |
| image-charts | 104,906 B | ✅ | — | 无——拼 `https://image-charts.com/chart` URL |

对照 0.4.1（[集成研判](flint-chart-集成研判.md) §2.3）：当时 `dist/vegalite/index.js` 实测零 bare import，可直接 `import()`；
**1.1 引入地图后失去了这一性质**。仓内 `vendor/flint/echarts.js` 与 1.1.1 dist 逐字节一致。

图型差集（静态计数）：

- **ECharts 有、Chart.js 无**（18）：Boxplot、Bullet、Calendar Heatmap、Candlestick、Density、Funnel、Gauge、Heatmap、
  Network Graph、Parallel Coordinates、Pyramid、Ranged Dot、Regression、Sankey、Streamgraph、Sunburst、Tree、Treemap。
  Chart.js 无一图型是 ECharts 没有的。
- **Vega-Lite 有、ECharts 无**：Bar Table、Choropleth、Donut、KPI Card、Map、Marginal Plot、Ridgeline、Sparkline、Table、Violin。
- **Plotly 有、ECharts 无**：Bar Table、Choropleth、Density Contour、Donut、KPI Card、Map、Sparkline、Violin。

其中 Map / Choropleth 需要边界数据，本就与决策P4.20-5「渲染器永不发网络请求」冲突。

## 2. 逐个裁定

1. **Vega-Lite —— 不排期（唯一有实质收益的候选）。** 收益：`theme_spec`、`interaction_spec`、上列 ECharts 缺的图型。代价：
   - **新机制**：bare import 要靠 vendored d3 ESM + `<script type="importmap">` 或打包解决；P4.20 的破例只放行「自包含单文件 ESM」（决策P4.20-3）。
   - **体积**：编译器 + 运行时 ≈ 2.5 MB，大于现有整条 flint 链路（741,848 + 1,121,883）。
   - **安全闸重做**：vega loader 会按 `data.url` 等发请求 → 须换断网 loader；vega-tooltip 走 HTML 通道；须 `ast:true` + 解释器免 `new Function`。
     现有 `renderer:'svg'` + `tooltip.renderMode:'richText'` 铰链与键域出口断言（决策P4.20-4/-25）均不可复用。
   - **主卖点冲突**：交互与决策P4.20-12「图是快照、不做交互下钻」冲突。
2. **Chart.js —— 否。** 图型是 ECharts 子集，只出 canvas（无 SVG 产物，丢 richText 铰链），时间轴还要多一个依赖。无收益。
3. **Plotly —— 否。** 完整版 4.85 MB（mermaid 的 1.5 倍），basic 版图型更少；同样有 d3-geo bare import。
4. **image-charts —— 否（红线）。** 把图表数据经 URL 发往第三方服务，违反决策P4.20-5 与「离线自洽、仅 `127.0.0.1`」。
5. **Excel —— 不属于渲染后端。** 它是「导出」能力（例如 `zip` 时附 xlsx），若有需求单独立项，与 Web 渲染无关。

## 3. 后路是开着的

围栏块里存的是 flint **输入**（数据 + 语义类型 + 图规格），与后端无关。换后端或加后端时库内既有 ` ```flint ` 块
**无需迁移**——后端是宿主的选择，不是内容的一部分。所以「现在不做」不制造锁定。

## 4. 重新评估的触发条件（任一满足）

- 上游 Vega-Lite dist 恢复自包含，或提供 IIFE/UMD 构建；
- Python 版 `flint-chart` 上 PyPI（现状：`packages/flint-py` 仍写「source-only preview」，PyPI `flint-chart` 404，且仅 `assemble_vegalite`）
  → 走[集成研判](flint-chart-集成研判.md) §4 路径 C：服务端编译、前端只 vendored vega 运行时；
- 出现真实需求必须用 Violin / Ridgeline / Table 等 ECharts 后端缺的图型；
- 上游在 ECharts 后端实现 `theme_spec`（P4.20.1 §6 已记）。

注意 PyPI 上的 `flint-py` 是无关的数学库（python-flint 的重打包），不是本项目。

## 5. 复核用命令

```bash
V=1.1.1
for b in echarts vegalite chartjs plotly excel image-charts; do
  curl -sSL -o $b.js "https://cdn.jsdelivr.net/npm/flint-chart@$V/dist/$b/index.js"
  echo "== $b $(wc -c < $b.js) B"
  grep -oE "from ['\"][^.'\"/][^'\"]*['\"]" $b.js | sort -u          # bare import，应空才算自包含
  grep -oE "import\(['\"][^'\"]+['\"]\)" $b.js | sort -u             # 动态 import
  grep -oE 'chart: "[A-Z][^"]{2,40}"' $b.js | sort -u | wc -l        # 图型数（近似）
done
grep -oE 'https?://[a-zA-Z0-9./_-]+' image-charts.js | sort -u      # 外部服务

curl -s https://registry.npmjs.org/flint-chart | python3 -c "import json,sys;print(json.load(sys.stdin)['dist-tags'])"
curl -s -o /dev/null -w '%{http_code}\n' https://pypi.org/pypi/flint-chart/json   # 404 = Python 版未发
curl -sL https://raw.githubusercontent.com/microsoft/flint-chart/main/packages/flint-py/README.md | grep -n -i 'status\|pypi'
```

注：本笔记的字面量计数用 `grep -oE` 而不是 node 执行 dist——下载物是不受信代码，不在本机执行。
