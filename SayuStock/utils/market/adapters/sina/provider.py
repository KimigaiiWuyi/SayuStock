"""新浪财经 MarketDataPort：A股票/指数/ETF 备用源；美股盘口+分钟K/日K+分时。"""

from __future__ import annotations

import asyncio
from typing import Literal
from datetime import date
from dataclasses import replace
from collections.abc import Sequence

from .parse import (
    SINA_RANK_SORT,
    MONEY_FLOW_RANK_BY,
    industry_menu,
    parse_hq_line,
    parse_rank_rows,
    sina_quote_only,
    parse_hq_line_fx,
    parse_hq_line_hk,
    parse_hq_line_us,
    parse_kline_rows,
    parse_node_board,
    sina_domestic_nf,
    node_for_industry,
    parse_hq_line_sge,
    parse_breadth_rows,
    parse_minline_rows,
    parse_us_mink_rows,
    parse_hq_line_cffex,
    parse_hq_line_world,
    parse_us_daily_rows,
    parse_money_flow_rank,
    parse_turnover_quotes,
    parse_hq_line_hk_stock,
    parse_industry_summary,
    parse_us_mink_intraday,
    sina_symbol_from_secid,
    parse_hq_line_commodity,
    parse_board_rank_summary,
    parse_global_futures_mink,
    parse_global_futures_daily,
    sina_global_futures_symbol,
    parse_global_futures_minline,
    sina_us_mink_symbol_from_secid,
)
from .._base import PartialMarketData, resolve_em_symbol, run_quote_batches, resolve_em_symbol_safe
from .client import (
    PROVIDER,
    fetch_kline,
    fetch_minline,
    fetch_us_mink,
    fetch_hq_lines,
    fetch_us_daily,
    fetch_node_rows,
    fetch_breadth_rows,
    fetch_fljk_summary,
    fetch_turnover_lines,
    fetch_money_flow_rank,
    fetch_industry_summary,
    fetch_global_futures_mink,
    fetch_global_futures_daily,
    fetch_global_futures_minline,
)
from ...enums import RankBy, BoardKind, AssetClass, KlinePeriod, resolve_rank_by
from ...errors import MarketError, not_found, empty_error, parse_error, unsupported, network_error
from ...models import (
    Quote,
    SymbolRef,
    BreadthBar,
    KlineSeries,
    BoardMembers,
    RankSnapshot,
    BoardSnapshot,
    IntradaySeries,
    MarketTurnover,
)
from ....constant import ErroText

# K线周期 → 新浪 scale；240=日K。周/月/季/年新浪无对应接口。
_PERIOD_SCALE: dict[KlinePeriod, int] = {
    KlinePeriod.M5: 5,
    KlinePeriod.M15: 15,
    KlinePeriod.M30: 30,
    KlinePeriod.M60: 60,
    KlinePeriod.D1: 240,
    KlinePeriod.D1_RECENT: 240,
    KlinePeriod.D1_YEAR: 240,
}

# 各周期默认拉取的 bar 数上限（新浪 datalen 上限约 2000，保守取 1023）
_PERIOD_BARS: dict[KlinePeriod, int] = {
    KlinePeriod.M5: 1023,
    KlinePeriod.M15: 1023,
    KlinePeriod.M30: 1023,
    KlinePeriod.M60: 1023,
    KlinePeriod.D1_RECENT: 60,
    KlinePeriod.D1: 500,
    KlinePeriod.D1_YEAR: 365,
}


# 美股分钟周期 → getMinK type（type=1 为 1 分钟分时级，1023 根上限）
_US_MINUTE_TYPE: dict[KlinePeriod, int] = {
    KlinePeriod.M5: 5,
    KlinePeriod.M15: 15,
    KlinePeriod.M30: 30,
    KlinePeriod.M60: 60,
}


# 美股：gb_ 盘口（股票+三大指数）+ getMinK 分钟K/分时 + getDailyK 日K 可用；
# 周月K无接口、部分标的（OTC/指数）1 分钟数据停更由新鲜度守卫拦截
def _parse_us_or_cn(line: str, *, sina_sym: str, symbol: SymbolRef) -> Quote | MarketError:
    if sina_sym.startswith("gb_"):
        return parse_hq_line_us(line, symbol=symbol)
    if sina_sym.startswith("gds_") or sina_sym.startswith("hf_"):
        # hf_ 伦敦金/原油/伦铜与上金所 gds_ 同列（2026-10-09）。
        return parse_hq_line_sge(line, symbol=symbol)
    if sina_sym == "nf_TL0":
        return parse_hq_line_cffex(line, symbol=symbol)
    if sina_domestic_nf(sina_sym):
        return parse_hq_line_commodity(line, symbol=symbol)
    if sina_sym.startswith("nf_"):
        return parse_hq_line_cffex(line, symbol=symbol)
    if sina_sym.startswith("rt_hk") and sina_sym[5:].isdigit():
        return parse_hq_line_hk_stock(line, symbol=symbol)
    if sina_sym.startswith(("hk", "rt_hk")):
        return parse_hq_line_hk(line, symbol=symbol)
    if sina_sym.startswith("b_"):
        return parse_hq_line_world(line, symbol=symbol)
    if sina_sym.startswith("fx_") or sina_sym == "DINIW":
        return parse_hq_line_fx(line, symbol=symbol)
    return parse_hq_line(line, symbol=symbol)


class SinaMarketData(PartialMarketData):
    provider_name = PROVIDER

    async def resolve(self, query: str) -> SymbolRef | None:
        return await resolve_em_symbol_safe(query)

    async def _symbol_of(self, query: str) -> SymbolRef | MarketError:
        from ....stock.request_utils import ResolveLayerError

        try:
            ref = await resolve_em_symbol(query)
        except ResolveLayerError as error:
            # 解析层（东财 searchapi）瞬断 ≠ 标的不存在；报 network 顺延而非 not_found 短路
            return network_error(f"行情ID解析层不可用: {error}", provider=PROVIDER)
        if ref is None:
            return not_found(ErroText["notStock"], provider=PROVIDER)
        if sina_symbol_from_secid(ref.provider_symbol) is None:
            # 港股/期货等新浪 hq 接口不覆盖，交给注册表回落
            return unsupported(f"新浪不支持 {ref.provider_symbol}", provider=PROVIDER)
        return ref

    async def quote(self, query: str) -> Quote | MarketError:
        symbol = await self._symbol_of(query)
        if isinstance(symbol, MarketError):
            return symbol
        sina_sym = sina_symbol_from_secid(symbol.provider_symbol)
        assert sina_sym is not None
        lines = await fetch_hq_lines([sina_sym])
        if isinstance(lines, MarketError):
            return lines
        line = lines.get(sina_sym)
        if line is None or not line.strip():
            # 符号已映射成功、只是这一行空（占位行/瞬时缺行）≠ 标的不存在。
            # 报 not_found 会短路整条源链，后面的源一个都试不到；
            # 报 empty 让注册表顺延，"没有这只票"由解析层（not_found）负责。
            return empty_error(f"新浪盘口无数据行: {sina_sym}", provider=PROVIDER)
        return _parse_us_or_cn(line, sina_sym=sina_sym, symbol=symbol)

    async def quotes(self, queries: Sequence[str]) -> list[Quote | MarketError]:
        symbols = await asyncio.gather(*[self._symbol_of(q) for q in queries])
        sym_by_idx: dict[int, SymbolRef] = {}
        sina_by_idx: dict[int, str] = {}
        results: list[Quote | MarketError | None] = [None] * len(queries)
        for i, symbol in enumerate(symbols):
            if isinstance(symbol, MarketError):
                results[i] = symbol
                continue
            sina_sym = sina_symbol_from_secid(symbol.provider_symbol)
            if sina_sym is None:
                results[i] = unsupported(f"新浪不支持 {symbol.provider_symbol}", provider=PROVIDER)
                continue
            sym_by_idx[i] = symbol
            sina_by_idx[i] = sina_sym
        if sina_by_idx:
            lines = await fetch_hq_lines(list(sina_by_idx.values()))
            for i, sina_sym in sina_by_idx.items():
                if isinstance(lines, MarketError):
                    results[i] = lines
                    continue
                line = lines.get(sina_sym)
                if line is None or not line.strip():
                    # 同 quote()：空行是缺行不是「没这只票」，用 empty 语义
                    results[i] = empty_error(f"新浪盘口无数据行: {sina_sym}", provider=PROVIDER)
                    continue
                results[i] = _parse_us_or_cn(line, sina_sym=sina_sym, symbol=sym_by_idx[i])
        return [r if r is not None else not_found(ErroText["notStock"], provider=PROVIDER) for r in results]

    async def batch_quotes(self, symbols: Sequence[str]) -> dict[str, Quote] | MarketError:
        return await run_quote_batches(
            symbols,
            provider=PROVIDER,
            fetch_batch=fetch_hq_lines,
            parse_line=lambda line, ref: parse_hq_line(line, symbol=ref),
        )

    async def intraday(self, query: str, *, ndays: int = 1) -> IntradaySeries | MarketError:
        if ndays > 1:
            return unsupported("新浪仅支持当日分时", provider=PROVIDER)
        symbol = await self._symbol_of(query)
        if isinstance(symbol, MarketError):
            return symbol
        if sina_quote_only(symbol.provider_symbol):
            return unsupported("新浪该品种仅有盘口", provider=PROVIDER)
        sina_sym = sina_symbol_from_secid(symbol.provider_symbol)
        assert sina_sym is not None
        gf_sym = sina_global_futures_symbol(symbol.provider_symbol)
        if gf_sym is not None:
            payload = await fetch_global_futures_minline(gf_sym)
            if isinstance(payload, str):
                return network_error(payload, provider=PROVIDER)
            quote = await self.quote(query)
            return parse_global_futures_minline(
                payload,
                symbol=symbol,
                quote=None if isinstance(quote, MarketError) else quote,
            )
        us_mink = sina_us_mink_symbol_from_secid(symbol.provider_symbol)
        if us_mink is not None:
            # 美股分时：getMinK type=1（美东时间，逐 bar 量额，停更标的由
            # parse 的新鲜度守卫拒绝回落东财）
            rows = await fetch_us_mink(us_mink, 1)
            if isinstance(rows, str):
                return network_error(rows, provider=PROVIDER)
            quote = await self.quote(query)
            return parse_us_mink_intraday(
                rows,
                symbol=symbol,
                quote=None if isinstance(quote, MarketError) else quote,
                today=date.today(),
            )
        quote = await self.quote(query)
        rows = await fetch_minline(sina_sym)
        if isinstance(rows, str):
            return network_error(rows, provider=PROVIDER)
        trade_date = date.today().strftime("%Y-%m-%d")
        if not isinstance(quote, MarketError) and quote.as_of is not None:
            trade_date = quote.as_of.strftime("%Y-%m-%d")
        return parse_minline_rows(
            rows,
            symbol=symbol,
            quote=None if isinstance(quote, MarketError) else quote,
            trade_date=trade_date,
        )

    async def kline(
        self,
        query: str,
        period: KlinePeriod,
        *,
        start: date | None = None,
        end: date | None = None,
    ) -> KlineSeries | MarketError:
        scale = _PERIOD_SCALE.get(period)
        if scale is None:
            return unsupported(f"新浪不支持 {period} K线", provider=PROVIDER)
        symbol = await self._symbol_of(query)
        if isinstance(symbol, MarketError):
            return symbol
        if sina_quote_only(symbol.provider_symbol):
            return unsupported("新浪该品种仅有盘口", provider=PROVIDER)
        sina_sym = sina_symbol_from_secid(symbol.provider_symbol)
        assert sina_sym is not None
        datalen = _PERIOD_BARS.get(period, 400)
        if start is not None:
            end_d = end or date.today()
            datalen = max(datalen, (end_d - start).days)
        gf_sym = sina_global_futures_symbol(symbol.provider_symbol)
        if gf_sym is not None:
            minute_type = _US_MINUTE_TYPE.get(period)
            if minute_type is not None:
                rows = await fetch_global_futures_mink(gf_sym, minute_type)
                if isinstance(rows, str):
                    return network_error(rows, provider=PROVIDER)
                return parse_global_futures_mink(
                    rows, symbol=symbol, period=period, limit=datalen, start=start, end=end
                )
            rows = await fetch_global_futures_daily(gf_sym)
            if isinstance(rows, str):
                return network_error(rows, provider=PROVIDER)
            return parse_global_futures_daily(rows, symbol=symbol, period=period, limit=datalen, start=start, end=end)
        us_mink = sina_us_mink_symbol_from_secid(symbol.provider_symbol)
        if us_mink is not None:
            # 美股（股票+指数）：分钟K getMinK type=5/15/30/60，日K getDailyK
            # （全量历史）；周/月K无接口（_PERIOD_SCALE 已拦）
            minute_type = _US_MINUTE_TYPE.get(period)
            if minute_type is not None:
                rows = await fetch_us_mink(us_mink, minute_type)
                if isinstance(rows, str):
                    return network_error(rows, provider=PROVIDER)
                return parse_us_mink_rows(rows, symbol=symbol, period=period, limit=datalen, start=start, end=end)
            rows = await fetch_us_daily(us_mink)
            if isinstance(rows, str):
                return network_error(rows, provider=PROVIDER)
            return parse_us_daily_rows(rows, symbol=symbol, period=period, limit=datalen, start=start, end=end)
        rows = await fetch_kline(sina_sym, scale, min(datalen, 1900))
        if isinstance(rows, str):
            return network_error(rows, provider=PROVIDER)
        series = parse_kline_rows(rows, symbol=symbol, period=period)
        if isinstance(series, MarketError):
            return series
        bars = series.bars
        if start is not None:
            bars = tuple(b for b in bars if b.ts.date() >= start)
        if end is not None:
            bars = tuple(b for b in bars if b.ts.date() <= end)
        if not bars:
            # 日期窗内一根都没有（本源只回最近 N 根，窗口更早时会被滤空）。
            # 不能把**未过滤**的原序列当答案返回：调用方拿到的日期范围就是错的。
            # 报 empty 交给注册表顺延到能给这个窗口的源。
            return empty_error(f"新浪 K 线在 {start}~{end} 窗口内无数据", provider=PROVIDER)
        return replace(series, bars=bars)

    async def board(
        self,
        kind: BoardKind | str,
        *,
        sector: str | None = None,
        limit: int | None = None,
        sort_asc: bool = False,
    ) -> BoardSnapshot | MarketError:
        key = sector or (kind.value if isinstance(kind, BoardKind) else str(kind))
        # 行业板块汇总表自带全行业（新浪行业口径，云图/选股沿用）
        if key in ("行业板块", "行业", "industry"):
            payload = await fetch_industry_summary()
            if isinstance(payload, str):
                return network_error(payload, provider=PROVIDER)
            return parse_industry_summary(
                payload,
                kind=BoardKind.INDUSTRY,
                title="行业板块",
                sort_asc=sort_asc,
                limit=limit,
            )
        # 概念板块：newFLJK param=class，一次拿到全概念板块汇总
        if key in ("概念板块", "概念", "concept"):
            payload = await fetch_fljk_summary("class")
            if isinstance(payload, str):
                return network_error(payload, provider=PROVIDER)
            return parse_industry_summary(
                payload,
                kind=BoardKind.CONCEPT,
                title="概念板块",
                sort_asc=sort_asc,
                limit=limit,
            )
        node: str | None = None
        title = key
        board_kind = BoardKind.OTHER
        if key in ("沪深A", "stock", "沪A", "深A", "创业板", "科创板", "a_share"):
            node = "hs_a"
            title = "沪深A"
            board_kind = BoardKind.A_SHARE
        elif key in ("主要指数", "index"):
            node = "hs_s"
            title = "主要指数"
            board_kind = BoardKind.INDEX
        elif key.startswith(("gn_", "hangye_", "new_")):
            # 菜单代码直接取成分：概念 gn_、申万 hangye_、新浪行业 new_。
            node = key
            board_kind = BoardKind.CONCEPT if key.startswith("gn_") else BoardKind.INDUSTRY
            title = key
        elif sector:
            # 板块成分：sector 为板块名，先查概念菜单再查行业菜单
            node = await self._sector_node(sector)
            if node is None:
                return unsupported(f"新浪不支持板块 {sector}", provider=PROVIDER)
            board_kind = BoardKind.CONCEPT if node.startswith("gn_") else BoardKind.INDUSTRY
            title = sector
        else:
            return unsupported(f"新浪不支持列表 {key}", provider=PROVIDER)
        rows = await fetch_node_rows(node, sort="changepercent", asc=sort_asc, limit=limit)
        if isinstance(rows, MarketError):
            return rows
        return parse_node_board(rows, kind=board_kind, title=title, limit=limit)

    async def board_members(self, board_code: str) -> BoardMembers | MarketError:
        if not board_code.startswith(("gn_", "hangye_", "new_")):
            return unsupported(f"新浪不支持板块代码 {board_code}", provider=PROVIDER)
        snap = await self.board(board_code, limit=None, sort_asc=False)
        if isinstance(snap, MarketError):
            return snap
        codes = tuple(dict.fromkeys(row.code for row in snap.rows if row.code))
        if not codes:
            return empty_error("新浪板块成分为空", provider=PROVIDER)
        # 新浪无静态/动态概念元数据，gn_ 概念保守按动态短缓存避免 ST/融资融券过期
        return BoardMembers(board_code=board_code, codes=codes, is_dynamic=board_code.startswith("gn_"))

    async def _sector_node(self, sector: str) -> str | None:
        """板块名 → 行情中心 node；概念(newFLJK) 优先，行业(newSinaHy) 次之。

        概念那条必须 await：漏了的话拿到的是协程对象，isinstance(..., str) 为假、
        industry_menu 收到协程必然出错，概念名会永远匹配不上。
        """
        for fetcher in (await fetch_fljk_summary("class"), await fetch_industry_summary()):
            if isinstance(fetcher, str):
                continue
            menu = industry_menu(fetcher)
            if isinstance(menu, MarketError):
                continue
            node = node_for_industry(menu, sector)
            if node is not None:
                return node
        return None

    async def rank_list(
        self,
        rank_by: RankBy | str,
        *,
        limit: int = 20,
        high_first: bool | None = None,
        board: str | None = None,
    ) -> RankSnapshot | MarketError:
        key = resolve_rank_by(rank_by)
        if key is None:
            return unsupported(f"新浪不支持排行 {rank_by!r}", provider=PROVIDER)
        lim = max(1, min(int(limit), 100))
        scope = (board or "").strip()

        if scope in ("行业板块", "概念板块", "地域板块"):
            if key not in (RankBy.AMOUNT, RankBy.VOLUME):
                return unsupported(f"新浪板块排行不支持 {rank_by!r}", provider=PROVIDER)
            high = True if high_first is None else bool(high_first)
            if scope == "行业板块":
                payload = await fetch_industry_summary()
            elif scope == "概念板块":
                payload = await fetch_fljk_summary("class")
            else:
                payload = await fetch_fljk_summary("area")
            if isinstance(payload, str):
                return network_error(payload, provider=PROVIDER)
            return parse_board_rank_summary(
                payload,
                rank_by=key,
                high_first=high,
                limit=lim,
                scope=scope,
                require_positive_metric=not high,
            )

        if key in SINA_RANK_SORT:
            high = True if high_first is None else bool(high_first)
            if not scope or scope in ("沪深A", "A股", "a股", "沪深"):
                node = "hs_a"
                scope_label = "沪深A"
            elif scope.startswith(("gn_", "hangye_", "new_")):
                node = scope
                scope_label = scope
            else:
                # 新浪仅对概念/行业菜单可映射的具体板块查成分；创业板/科创板/港美股等交回东财
                resolved_node = await self._sector_node(scope)
                if resolved_node is None:
                    return unsupported(f"新浪不支持板块排行 {scope}", provider=PROVIDER)
                node = resolved_node
                scope_label = scope
            filter_zero = not high and key in (RankBy.AMOUNT, RankBy.VOLUME)
            fetch_lim = min(100, lim + 30) if filter_zero else lim
            rows = await fetch_node_rows(node, sort=SINA_RANK_SORT[key], asc=not high, limit=fetch_lim)
            if isinstance(rows, MarketError):
                return rows
            return parse_rank_rows(
                rows,
                rank_by=key,
                high_first=high,
                limit=lim,
                scope=scope_label,
                require_positive_metric=filter_zero,
            )

        if scope and scope not in ("沪深A", "A股", "a股", "沪深"):
            return unsupported(f"新浪资金流排行不支持指定板块 {scope}", provider=PROVIDER)
        if key not in MONEY_FLOW_RANK_BY:
            return unsupported(f"新浪不支持排行 {rank_by!r}", provider=PROVIDER)
        # 主力净流入榜默认降序；净流出榜需要升序才能把负值最大的排在前面
        high = key == RankBy.MAIN_INFLOW if high_first is None else bool(high_first)
        raw = await fetch_money_flow_rank(0 if high else 1, lim)
        if isinstance(raw, str):
            return network_error(raw, provider=PROVIDER)
        return parse_money_flow_rank(raw, rank_by=key, high_first=high, limit=lim)

    async def sector_menu(self, kind: Literal["industry", "concept"]) -> dict[str, str] | MarketError:
        payload = await fetch_fljk_summary("class") if kind == "concept" else await fetch_industry_summary()
        if isinstance(payload, str):
            return network_error(payload, provider=PROVIDER)
        return industry_menu(payload)

    async def breadth(self) -> BreadthBar | MarketError:
        """全 A 涨跌分布；需翻全市场约 70 页，作为东财不可用时的降级路径。"""
        rows = await fetch_breadth_rows()
        if isinstance(rows, MarketError):
            return rows
        return parse_breadth_rows(rows)

    async def market_turnover(self) -> MarketTurnover | MarketError:
        """两市成交额 = 上证 + 深证指数盘口成交额（一次请求）。"""
        lines = await fetch_turnover_lines()
        if isinstance(lines, MarketError):
            return lines
        quotes: list[Quote] = []
        for sym, line in lines.items():
            parsed = parse_hq_line(line, symbol=self._index_ref(sym))
            if not isinstance(parsed, MarketError):
                quotes.append(parsed)
        if not quotes:
            return parse_error("新浪两市成交额解析为空", provider=PROVIDER)
        return parse_turnover_quotes(quotes)

    @staticmethod
    def _index_ref(sina_symbol: str) -> SymbolRef:
        """指数盘口符号 → 占位 SymbolRef（成交额只要量额，标的信息不参与渲染）。"""
        code = sina_symbol[2:] if len(sina_symbol) > 2 else sina_symbol
        return SymbolRef(
            code=code,
            name=sina_symbol,
            asset_class=AssetClass.INDEX,
            exchange="CN",
            provider_symbol=f"1.{code}" if sina_symbol.startswith("sh") else f"0.{code}",
            sec_type="指数",
        )
