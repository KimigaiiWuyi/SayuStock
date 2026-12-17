"""Adapter 共用：未实现能力返回 unsupported。"""

from __future__ import annotations

import asyncio
from typing import Literal
from datetime import date
from dataclasses import replace
from collections.abc import Callable, Sequence, Coroutine

from ..enums import RankBy, BoardKind, IpoMarket, ValueKind, AssetClass, KlinePeriod
from ..errors import MarketError, empty_error, unsupported, network_error
from ..models import (
    Quote,
    IpoEvent,
    SymbolRef,
    BreadthBar,
    KlineSeries,
    ValueSeries,
    BoardMembers,
    RankSnapshot,
    BoardSnapshot,
    IntradaySeries,
    MarketTurnover,
    NorthboundFlow,
    FinancialSnapshot,
)
from ..models.symbol import is_index_secid as is_index_secid, is_cn_index_secid as is_cn_index_secid

# 北交所代码前缀：东财 secid 与沪深同为 0.，但行情符号必须走 bj 前缀。
# 各适配器统一引用本常量，避免再出现 0.920000 → sz920000 这类误映射。
BJ_CODE_PREFIXES: tuple[str, ...] = ("43", "83", "87", "88", "89", "92")


async def resolve_em_symbol(query: str) -> SymbolRef | None:
    """名称/代码 → SymbolRef，各 equity 源共用。

    provider_symbol 统一为东财 secid（如 1.600519）：调用方依赖 150.* 前缀
    判定场外基金，行情源切换不能破坏该约定。

    解析层（东财 searchapi）不可用时抛 ResolveLayerError：None 仅表示标的
    不存在。对外端口方法 `resolve()` 请用 `resolve_em_symbol_safe`。
    """
    from ...load_data import get_full_security_code
    from .eastmoney.provider import _exchange_of, _sec_type_to_asset
    from ...stock.request_utils import get_code_id_strict

    code_info = await get_code_id_strict(query)
    if code_info is None:
        return None
    secid = get_full_security_code(code_info[0])
    if not secid or "." not in secid:
        return None
    return SymbolRef(
        code=secid.split(".")[-1],
        name=code_info[1] or secid.split(".")[-1],
        asset_class=_sec_type_to_asset(code_info[2], secid=secid),
        exchange=_exchange_of(secid, code_info[2]),
        provider_symbol=secid,
        sec_type=code_info[2] or "",
    )


async def resolve_em_symbol_safe(query: str) -> SymbolRef | None:
    """同 resolve_em_symbol，但解析层失败时返回 None（端口 resolve() 语义）。"""
    from ...stock.request_utils import ResolveLayerError

    try:
        return await resolve_em_symbol(query)
    except ResolveLayerError:
        return None


class PartialMarketData:
    """子类实现子集方法；其余返回 unsupported。"""

    provider_name: str = "partial"

    async def resolve(self, query: str) -> SymbolRef | None:
        return None

    async def quote(self, query: str) -> Quote | MarketError:
        return unsupported("quote 未实现", provider=self.provider_name)

    async def quotes(self, queries: Sequence[str]) -> list[Quote | MarketError]:
        return [await self.quote(q) for q in queries]

    async def batch_quotes(self, symbols: Sequence[str]) -> dict[str, Quote] | MarketError:
        _ = symbols
        return unsupported("batch_quotes 未实现", provider=self.provider_name)

    async def intraday(self, query: str, *, ndays: int = 1) -> IntradaySeries | MarketError:
        _ = ndays
        return unsupported("intraday 未实现", provider=self.provider_name)

    async def kline(
        self,
        query: str,
        period: KlinePeriod,
        *,
        start: date | None = None,
        end: date | None = None,
    ) -> KlineSeries | MarketError:
        return unsupported("kline 未实现", provider=self.provider_name)

    async def board(
        self,
        kind: BoardKind | str,
        *,
        sector: str | None = None,
        limit: int | None = None,
        sort_asc: bool = False,
    ) -> BoardSnapshot | MarketError:
        return unsupported("board 未实现", provider=self.provider_name)

    async def board_members(self, board_code: str) -> BoardMembers | MarketError:
        _ = board_code
        return unsupported("board_members 未实现", provider=self.provider_name)

    async def rank_list(
        self,
        rank_by: RankBy | str,
        *,
        limit: int = 20,
        high_first: bool | None = None,
        board: str | None = None,
    ) -> RankSnapshot | MarketError:
        _ = rank_by, limit, high_first, board
        return unsupported("rank_list 未实现", provider=self.provider_name)

    async def hotmap(self) -> BoardSnapshot | MarketError:
        return unsupported("hotmap 未实现", provider=self.provider_name)

    async def sector_menu(self, kind: Literal["industry", "concept"]) -> dict[str, str] | MarketError:
        return unsupported("sector_menu 未实现", provider=self.provider_name)

    async def breadth(self) -> BreadthBar | MarketError:
        return unsupported("breadth 未实现", provider=self.provider_name)

    async def market_turnover(self) -> MarketTurnover | MarketError:
        return unsupported("market_turnover 未实现", provider=self.provider_name)

    async def northbound(self) -> NorthboundFlow | MarketError:
        return unsupported("northbound 未实现", provider=self.provider_name)

    async def valuation_series(self, query: str, kind: ValueKind) -> ValueSeries | MarketError:
        return unsupported("valuation_series 未实现", provider=self.provider_name)

    async def financial_snapshot(self, code: str) -> FinancialSnapshot | MarketError:
        return unsupported("financial_snapshot 未实现", provider=self.provider_name)

    async def ipo_calendar(self, market: IpoMarket | str) -> list[IpoEvent] | MarketError:
        return unsupported("ipo_calendar 未实现", provider=self.provider_name)


async def run_quote_batches(
    symbols: Sequence[str],
    *,
    batch_size: int = 60,
    concurrency: int = 4,
    batch_timeout: float = 4.0,
    budget_seconds: float = 22.0,
    provider: str,
    fetch_batch: Callable[[list[str]], Coroutine[None, None, dict[str, str] | MarketError]],
    parse_line: Callable[[str, SymbolRef], Quote | MarketError],
) -> dict[str, Quote] | MarketError:
    """并发分批拉取交易所符号（sh/sz+6位）盘口并解析；整批网络/超时失败时返回 MarketError 供源链顺延。"""
    unique = tuple(dict.fromkeys(symbols))
    if not unique:
        return {}
    batches = [list(unique[offset : offset + batch_size]) for offset in range(0, len(unique), batch_size)]
    sem = asyncio.Semaphore(concurrency)

    async def fetch_one(batch: list[str]) -> dict[str, str] | MarketError:
        async with sem:
            try:
                async with asyncio.timeout(batch_timeout):
                    return await fetch_batch(batch)
            except TimeoutError:
                return network_error("批量盘口请求超时", provider=provider)

    try:
        async with asyncio.timeout(budget_seconds):
            responses = await asyncio.gather(*(fetch_one(batch) for batch in batches))
    except TimeoutError:
        return network_error("批量盘口超出总时限", provider=provider)

    merged: dict[str, str] = {}
    for resp in responses:
        if isinstance(resp, MarketError):
            return resp
        merged.update(resp)

    out: dict[str, Quote] = {}
    for symbol in unique:
        line = merged[symbol] if symbol in merged else ""
        if not line:
            continue
        secid = ("1." if symbol.startswith("sh") else "0.") + symbol[2:]
        ref = SymbolRef(symbol[2:], "", AssetClass.EQUITY, symbol[:2].upper(), secid)
        parsed = parse_line(line, ref)
        if isinstance(parsed, Quote):
            out[symbol] = replace(parsed, provider=provider)
    if not out:
        return empty_error("批量盘口无有效报价", provider=provider)
    return out
