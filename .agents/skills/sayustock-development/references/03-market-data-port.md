# 三、行情数据层 MarketDataPort

> **返回主入口**：[`../SKILL.md`](../SKILL.md) · **上一章**：[二](./02-plugin-layout-and-commands.md) · **下一章**：[四、渲染管线](./04-render-pipeline.md)

**本章是 SayuStock 最硬的不变量：业务代码不读供应商原始字段。**

## 3.1 为什么要有 Port

历史上业务直接吃东财 JSON（`f43` 现价、`f45` 最低价……），导致：

- 字段语义极易搞反（`f45` 是最低价不是涨跌幅）
- OKX / VIX 要再写一套解析
- 绘图与 AI 工具各自 parse，行为分叉

现在：**HTTP 与字段映射关在 adapter；上层只见领域模型。**

## 3.2 业务侧标准用法

```python
from SayuStock.utils.market import get_market, is_market_error, KlinePeriod

port = get_market()

q = await port.quote("茅台")
if is_market_error(q):
    return q.message  # 用户可读错误

series = await port.intraday("600519")
five = await port.intraday("600519", ndays=5)  # 五日分时，东财走 push2his
kl = await port.kline("600519", KlinePeriod.D1)
snap = await port.hotmap()
board = await port.board("沪深A", limit=100, sort_asc=False)
menu = await port.sector_menu("concept")  # 或 "industry"
fin = await port.financial_snapshot("600519")
```

- **错误**：`MarketError`，用 `is_market_error(x)` 判断，展示 `x.message`
- **成功**：对应 dataclass（多为 `frozen` + `slots`）

## 3.3 领域模型（`utils/market/models/`）

| 类型 | 含义 | 常见字段 |
|------|------|----------|
| `SymbolRef` | 标的身份 | `code`, `name`, `asset_class`, `exchange`, `provider_symbol` |
| `Quote` | 快照 | `price`, `open/high/low`, `prev_close`, `change_pct`（百分数如 1.23）, `amount`, `turnover_rate`, … |
| `IntradayPoint` / `IntradaySeries` | 分时 | `points`、可选 `quote`、`ndays`（1=当日，5=五日） |
| `Bar` / `KlineSeries` | K 线 | `period: KlinePeriod`, `bars`, `adjusted` |
| `BoardRow` / `BoardSnapshot` / `BoardMembers` | 列表/云图/成分名单 | `kind`, `title`, `rows`（含 `change_pct`, `market_cap`, `industry`…）；`codes`, `is_dynamic` |
| `BoardExtras` | 扩展列 | pe / turnover / lead_code… |
| `ValueSeries` | 估值序列 | PE/PB/DY |
| `FinancialSnapshot` | 财报摘要 | |
| `BreadthBar` / `MarketTurnover` / `NorthboundFlow` | 市场宽度/成交额/北向 | |

转 DataFrame：`kline_to_df` / `kline_to_cn_df` / `board_to_df`（`convert/dataframe.py`）。

列表展示：`display.from_quote` / `from_board_row` / `board_rows_to_items`。

**sourceBy（代码字段 `provider: str | None = None`）**：成功模型都带这个字段。
可盖章的是 `Quote`、`KlineSeries`、`IntradaySeries`、`BoardSnapshot`、`RankSnapshot`、
`ValueSeries`、`MarketTurnover`、`BreadthBar`、`NorthboundFlow`、`FinancialSnapshot`
（`display._STAMPABLE`）。equity 链在 `ConfigurableEquityMarket._dispatch` 命中时
`stamp_provider`；okx / vix / tiantian 在 `CompositeMarketData` 路由时盖章。已有值不覆盖。
不要再加第二个来源字段。分时再把同一个 id 写进嵌套 `quote`（序列上的才是链盖章的那份）。

图角用 `display.source_footer(*providers, note="")`。它走 `source_label`：id 翻成中文、
多源去重，拼成 `数据来源：… | SayuStock`。一个都没有时回退「东方财富」（历史口径，
有单测锁着）。一图多块时把每块的 provider 都传进去。
**禁止**再写死「数据来源：东方财富」。

`sector_menu` 返回 `dict[str, str]`，装不下这个字段；用到菜单的图以同一次 `board`
快照的 `provider` 为准。

## 3.4 `MarketDataPort` 方法清单

定义在 `utils/market/port.py`：

| 方法 | 返回 |
|------|------|
| `resolve(query)` | `SymbolRef \| None` |
| `quote` / `quotes` | `Quote \| MarketError` |
| `intraday(query, *, ndays=1)` | `IntradaySeries \| MarketError`；`ndays=5` 为五日分时 |
| `kline(query, period, *, start, end)` | `KlineSeries \| MarketError` |
| `board(kind \| str, *, sector, limit, sort_asc)` | `BoardSnapshot \| MarketError` |
| `board_members(board_code)` | `BoardMembers \| MarketError`（东财走数据中心单请求，新浪走 node 成分） |
| `hotmap` | `BoardSnapshot \| MarketError` |
| `sector_menu("industry"\|"concept")` | `dict[str,str] \| MarketError` |
| `breadth` / `market_turnover` / `northbound` | 对应模型 |
| `valuation_series` / `financial_snapshot` | 对应模型 |

`board` 的 `kind` 可为 `BoardKind` 或市场别名字符串（如 `"沪深A"`、板块代码）；adapter 内
`_market_key` 映射到东财 `fs` / 列表接口。

## 3.5 `KlinePeriod`（`enums.py`）

与业务 sector 后缀对齐：

| 枚举 | value | 含义 |
|------|-------|------|
| `M5` / `M15` / `M30` / `M60` | 5/15/30/60 | 分钟 K |
| `D1_RECENT` | 100 | 短窗日 K（旧 k线） |
| `D1` | 101 | 日 K |
| `W1` / `MON1` / `Q1` / `H1` / `Y1` | 102–106 | 周/月/季/半年/年 |
| `D1_YEAR` | 111 | 对比图等用的日 K 窗口 |

## 3.6 装配与路由

```
get_market()  →  registry 单例
build_default_market()  →  CompositeMarketData(
    equity=ConfigurableEquityMarket(),   # 后台「行情API」优先级链驱动
    crypto=OkxMarketData(),
    vix=VixMarketData(),
    fund=TiantianFundMarketData(),
)
```

**行情API 源链（`provider_registry.py`）**：equity 槽位是 `ConfigurableEquityMarket`
包装，**六个源链列表**（`GsListStrConfig`）驱动：全局 `market_api_chain` + 五域
`market_api_chain_{quote,kline,board,market,exclusive}`（`_IFACE_GROUPS` 把 14 接口映射到域；
`resolve` 不在域内、恒走全局链链头）：

- 分域判据是「**该接口还有没有第二个源**」，所以每组的 `options` 只列真正实现了该组接口的源：
  ① quote（4 源）、② kline（4 源）、③ board=东财+新浪、④ market=东财+新浪、
  ⑤ **exclusive（仅东财：云图/北向/估值/财报）**。某组只有一个可选值 = 该组是它独占的，
  用户点开控制台就能看出来；六个键的默认值**都按推荐预填**（全局与①②＝东财→腾讯→新浪，
  ③④＝东财→新浪，⑤＝东财），预填作用是**说明**而非控制（填了不支持的源也不会失效：
  它会被跳过、链尾兜底仍在。改默认值不影响已存盘实例的 `data`，Core 只刷新 title/desc/options）。
- 列表顺序即优先级；手动清空才回落：域链 → 全局链 → 内置默认链（东财→腾讯→新浪→同花顺）。
- **链外源排链尾兜底**（不是禁用）：没写进列表的源自动按 `_SYSTEM_ORDER`
  （东财→腾讯→新浪→同花顺）追加到链尾——任何配置下四个源都在链上，东财独占接口
  （云图/北向/估值/财报/五日分时/概念板块）永远保有兜底尝试。
- 取数语义（尽可能交付）：按链逐一尝试，**成功即返回**；源 `unsupported`
  （不支持该接口，如腾讯无板块）**跳过**；网络/解析/空数据错误**顺延下一个源**；
  源内部**抛异常**（如东财瞬断时连接错误穿透）转 network 错误顺延，不炸链；
  `not_found` 短路返回（标的解析层共用，换源无意义）。全部失败才报错，
  报链上第一个真实错误。
  **空行/缺行不属于 `not_found`**：符号映射成功、只是这行没数据时报 `empty` 照常顺延。
- 时间预算：每源封顶 `SOURCE_TIMEOUT_S`（25s，> 各源自身 HTTP 超时合计 —— 东财普通
  域名为 10s × 2=20s；美股 highdec 三段链为 7.5s × 3≈22.5s —— 让源自己报错而不被取消）。调用方可用
  `utils.market.chain_deadline(seconds)` 声明整链总预算，链内按
  「剩余预算 / 剩余源数」分片、**且不低于 `MIN_SOURCE_SLICE_S`（8s）**—— 只平摊的话 4 源各
  约 3s，低于东财首拨冷启动实测 3.98s，一次正常取价会被切在成功之前；**只在外层包
  `asyncio.wait_for` 会取消整个 `quote()`**，第一个源挂起就把预算吃光、后面的源一个都轮不到。
  模拟盘取价就这么用（`quote_service`，`QUOTE_TIMEOUT_S = 20s`，够链头 8s + 第二源 8s）。
- `resolve()` 不参与源链：代码↔secid 只有东财 searchapi 一家。
- 解析层（`get_code_id` → 东财 searchapi）失败 ≠ 标的不存在：`get_code_id_strict`
  在网络/HTTP 失败时抛 `ResolveLayerError`（HTTP 200 无结果才是真不存在）；
  东财/腾讯/新浪适配器把它转 **network 错误顺延**，避免误报 not_found 短路
  （用户会对真实存在的股票看到「不存在该股票」）。存量 `get_code_id` 契约
  不变（失败仍返回 None）；端口 `resolve()` 用 `resolve_em_symbol_safe` 不抛。
- 边界：配置保证「源被尝试且尽可能交付」，不保证「唯一源上游限流/停发时仍有数据」
  （例：北向 `kamt` 返回 `rc=102, data=null` 属上游停发；东财 push2 域
  连接断开时 `stock_request` 返回自造码 `-400016`）。
- 配置**每次调用时读取**（`STOCK_CONFIG.get_config`），网页控制台改完立即热生效；
  供应商实例按 id 缓存。
- `resolve` 走链头（各源 resolve 语义一致：`provider_symbol` 恒为东财 secid，
  `150.*` 判场外基金依赖此约定）。
- 新源接入：`_PROVIDER_FACTORIES` 加工厂 + `_PROVIDER_ALIASES`/`PROVIDER_LABELS`
  加名称 + `_SYSTEM_ORDER` 定兜底次序（无需新增配置项）。

`CompositeMarketData._route(query)`：

1. `is_vix_query` → VIX adapter  
2. `is_crypto_query` → OKX adapter  
3. 场外基金（东财 QuoteID `150.*`，如 `720001`）→ 天天基金净值  
4. 否则 → equity（`ConfigurableEquityMarket` 按优先级链逐一尝试东财/新浪/腾讯）；若返回的序列
   仍是 `150.*` / `AssetClass.FUND`，Composite 再改走天天基金（名称无「混合」等关键字的安全网）  

`board` / `hotmap` / 菜单 / 北向等**固定走 equity**（加密/VIX/场外基金无板块云图语义）。
`个股 日k/周k` 命中场外基金时，data 层改走 `compare-stock`（净值增长率，不是蜡烛图）。

测试可 `set_market(fake_port)` 注入假实现。

## 3.7 Adapter 内部职责

### 东财 `adapters/eastmoney/`

| 文件 | 职责 |
|------|------|
| `provider.py` | 实现 Port：解析 secid、调 `EASTMONEY_REQUESTER`、调 parse |
| `parse_quote.py` | 盘口 → `Quote` |
| `parse_intraday.py` | trends → `IntradaySeries` |
| `parse_kline.py` | klines 字符串 → `KlineSeries` |
| `parse_board.py` | clist/hotmap → `BoardSnapshot` |
| `parse_value.py` / `parse_finance.py` | 估值/财报 |
| `map_fields.py` | 字段表常量（**仅 adapter 可见**） |
| `json_util.py` | 安全取值 helpers |

传输层 `utils/eastmoney.py` 的 `EASTMONEY_REQUESTER`：**允许 adapter 与少数特殊筛选用**；
feature 模块不应再直接 `stock_request` 然后读 `f*`。

### OKX / VIX / 天天基金 / 新浪 / 腾讯

- `okx/client.py` + `parse.py` + `provider.py`：candle / index-ticker → 模型  
- `vix/provider.py`：`get_vix_data` → `IntradaySeries`  
- `tiantian/client.py` + `parse.py` + `provider.py`：场外基金搜索 + `FundMNHisNetList` 累计净值 → `KlineSeries`（OHLC 均为净值，供对比图归一化）  
- `sina/client.py` + `parse.py` + `provider.py`：备用权益源。`hq.sinajs.cn` 盘口（GBK）、
  `getKLineData` 分钟/日K（**不复权**）、`getMinlineData` 当日分时、行情中心
  `getHQNodeData`（沪深A hs_a / 指数 hs_s / 行业成分）与 `newSinaHy` 行业板块汇总 →
  换手/成交额/成交量排行。无概念板块/资金流/ROE/周月K（unsupported 自动回落东财）。
  **美股**（secid 105/106/107/153 → `gb_` **小写**符号；100.SPX/DJIA/NDX 指数 →
  `gb_inx`/`gb_dji`/`gb_ixic`，**东财 NDX 实为纳指综合**）：盘口 + 日K
  `US_MinKService.getDailyK`（**裸代码** QQQ / 指数 `.inx`，全量历史按 start/end 过滤
  尾部截取）+ 分钟K `US_MinKService.getMinK?symbol=…&type=5/15/30/60`（qn 无效恒 3，
  **最多 1023 根**，时间戳**美东** → parse 层转北京时间，夏令时 zoneinfo 自动处理）+
  分时 `type=1`（末时刻标注 09:31-16:00，逐 bar 量额，取最近交易日；**新鲜度守卫**：
  末点超 10 天（OTC/.inx/.dji 停更于 2020，.ixic 反而新鲜）→ unsupported 回落东财）。
  量=股、额/市值=美元；指数 a=0 时均价回退当前价。
  东财前缀 `2`（中证指数，如 `2.932000` 中证2000）盘口和 K 线都没有，映射返回 None，
  不要拼 `sh932000`，也不要改挂 ETF 或国证2000。`118.AU9999` → `gds_AU9999`
  （沪金99，上金所，不是沪金期货 `nf_AU0`），`220.TLM` → `nf_TL0`（三十债主连）。
  这两只只有盘口：`intraday` / `kline` 在拉数前返回 `unsupported`。列序以
  2026-10-09 与东财对齐的采样为准（黄金 14 列、国债期货 50 列；期货成交额单位不明，
  `amount` 留空）。商品连续的 `nf_` 名称在首列，不要走国债期货解析。
  全天候东财 secid 另有一套新浪符号（同日实采）：`100.HSI`→`rt_hkHSI`（仅盘口），
  `116.*` 港股个股→`rt_hk<digits>`（仅盘口，量=股、额=港元），
  `100.N225`→`b_NKY`，`100.FTSE`/`FCHI`/`GDAXI`→`b_UKX`/`b_CAC`/`b_DAX`，
  `122.XAU`/`XAG`→`hf_XAU`/`hf_XAG`（伦敦金/银，不是 `118.AU9999`，也不是 `hf_GC`），
  `102.CL00Y`→`hf_CL`，`109.LCPT`→`hf_CAD`（伦铜）——这 4 只外盘金属/期货还支持当日分时
  （`GlobalFuturesService.getGlobalFuturesMinLine`）、日K（`getGlobalFuturesDailyKLine`）与
  分钟K（`GlobalService.getMink`，北京时间），螺纹/豆粕/焦煤/生猪主连→
  `nf_RB0`/`nf_M0`/`nf_JM0`/`nf_LH0`，`133.USDCNH`/`119.USDCHF`/`119.USDJPY`→
  `fx_s*`，`100.UDI`→`DINIW`。`100.KOSPI200`、`100.SXXP`、`171.*` 国债收益率没有
  新鲜盘口，映射是 None。不要用无时间戳的 `int_*` 或停在 2025-09-26 的 `b_SXXP`。
- `tencent/client.py` + `parse.py` + `provider.py`：备用权益源。`qt.gtimg.cn` 盘口（GBK，含
  PE/PB/市值/涨跌停）、`fqkline` **前复权**日/周/月K、`mkline` 分钟K、`minute/query` 当日分时、
  `day/query` 五日分时（累计量额差分）。K 行列序为**开、收、高、低**（与直觉相反）。无板块/排行（unsupported 回落）。
  **港股个股**（secid `116.<digits>` → `hk<digits>`，区别于仅盘口的港指 `100.HSI`→`hkHSI`）：
  盘口（量=股、额=港元、换手=[59]、PE=[57]、PB=[58]、无涨跌停）+ 当日分时（`minute/query`，量=股）+
  五日分时（`day/query`，交易时段截断延至 `16:00`）+ 日/周/月前复权K（专用端点 `hkfqkline/get`，
  常规 `fqkline/get` 返回 WAF 501）；港股分钟K前置返回 `unsupported`。
  **美股**（secid 105/106/107/153 → `us` 符号；100.SPX/DJIA/NDX → `usINX`/`usDJI`/`usIXIC`，
  代码与东财不同名）：**仅盘口**（量=股、额=美元、PB 在 43 列、时间为美东、无涨跌停）；
  美股 K线（fqkline/usfqkline 只回首末两根）、分钟K（mkline param error）与分时
  （minute/query 仅末点）无有效数据，unsupported 回落东财。
  东财前缀 `2` 同样返回 None（2026-10-09 qt 与检索都没有中证2000）。
  腾讯没有黄金9999和三十债主连。全天候里腾讯另有符号：`100.HSI`→`hkHSI`，
  `122.XAU`/`XAG`、`102.CL00Y`、`109.LCPT`→`hf_XAU`/`hf_XAG`/`hf_CL`/`hf_CAD`
  （盘口带下划线，qt 正则必须能匹配 `_`），`119.USDJPY`/`USDCHF`→`fxUSDJPY`/`fxUSDCHF`。
  日经、富时、DAX、CAC、美元指数、离岸人民币腾讯这条 qt 没有，交给新浪。这些品种只有盘口。

## 3.8 薄封装 `utils/stock/request.py`

历史入口，**现已返回领域模型**（非 EM dict）：

| 函数 | 行为 |
|------|------|
| `get_gg(market, sector, start, end)` | `single-stock` / `single-stock-ndays-*` → intraday；`single-stock-kline-*` → kline |
| `get_vix(name)` | `port.intraday` |
| `get_mtdata` / `get_hotmap` | board / hotmap |

**新代码优先直接 `get_market()`**，避免再叠一层 sector 字符串约定。

`_get_gg` / `_get_gg_kline` 是底层 HTTP，仅适配器内部语义。

## 3.9 `compat.py` 的定位

`quote_to_em_dict` / `kline_to_em_dict` / `board_to_em_dict`：

- **不在** `utils/market/__init__.py` 公开导出  
- 仅 `test/market/*` 做 roundtrip 对照  
- **业务、render、AI 工具禁止 import**

## 3.10 扩展新数据源 checklist

1. 新建 `adapters/<name>/provider.py`，实现 `MarketDataPort`（可继承 `PartialMarketData` 只覆盖子集）。
   没实现的方法保持 `unsupported`，让链顺延。某一只标的这个源的目录里没有，也返回
   `unsupported`（或映射函数返回 None），不要把别的 secid 拼成一个空代码。
2. 供应商原始字段只在该 adapter 里解析，输出标准模型。非沪深京的品种用显式符号表，
   列序先拿一条实盘和东财对齐再写解析器，把采样写进 `test/market/`。只拿到盘口的品种，
   `intraday` / `kline` 必须在发请求之前 `unsupported`，不要送进 A 股解析器。
3. 在 `provider_registry.py` 的 `_PROVIDER_FACTORIES` / `_PROVIDER_ALIASES` / `PROVIDER_LABELS` /
   `_SYSTEM_ORDER` 注册（`_SYSTEM_ORDER` 决定它排在链外兜底的位置）；
   无需新增配置项——五域源链对每个接口自动生效
   （能力不全的接口无需特殊处理，链式取数会自动跳过 unsupported 并顺延）。
   若它补齐了原先单源的接口（如板块能力给腾讯），要把该源加进对应域配置的 `options`
   ——`options` 是手写的，能力表见 `doc/provider_coverage_matrix.md` §13.9。
   展示名加进 `display.PROVIDER_DISPLAY`。
4. 成功模型带 `provider: str | None = None`（放在字段末尾，已有位置参数构造器才不会断）。
   新模型加入 `display._STAMPABLE`，由路由盖章；adapter 自己不要填，除非结果不走链。
   不走端口的直连（例如选股 clist）在结果上写死自己的 id。不要再加第二个来源字段。
5. 每张新图调用 `source_footer`，把这张图用到的每个结果的 `provider` 都传进去。
   一图多块（指数、板块、折线各走各的源）收成同一个角落，去重由 `source_footer` 做。
6. 补 `test/market/` 解析与路由单测，至少锁住：符号映射、列序、`stamp_provider`、图角文案。
7. 改 `doc/provider_coverage_matrix.md` 里被这次能力变化打脸的那几句，不要整表重写。
8. 不改 feature 模块的字段假设。业务继续只读领域模型。

## 3.11 残留特例（知悉即可）

- `stock_analysis/universe.fetch_clist`：自定义 `fs` 选股分页仍调 `EASTMONEY_REQUESTER`，但经
  `parse_board_row` → `BoardSnapshot` → `board_to_df`，业务读语义列。  
- `get_bar` / `get_hours_from_em`：宽度/成交额辅助，东财原始结构部分仍在 `BreadthBar.raw`。  
- 未来应逐步收进 Port 方法，而不是在 feature 扩散。
