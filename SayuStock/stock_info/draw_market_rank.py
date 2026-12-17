"""当日沪深 A 股成交额 / 成交量排行榜出图与 AI 文本输出。"""

from __future__ import annotations

import re
import asyncio
from collections.abc import Sequence

from gsuid_core.logger import logger
from gsuid_core.ai_core.trigger_bridge import ai_return

from ..render import RenderError, render_html
from ..utils.market import RankBy, RankRow, RankSnapshot, MarketDataPort, get_market, is_market_error
from ..utils.warn_box import Failure
from ..utils.sparkline import sparkline_from_series
from ..utils.index_quotes import quote_index_items
from ..utils.market.display import market_error_text
from ..utils.market_rank_html import (
    SPARK_H,
    SPARK_W,
    rank_page_width,
    format_rank_amount,
    format_rank_volume,
    rank_average_change,
    build_market_rank_html,
)

DEFAULT_RANK_LIMIT = 15
MIN_RANK_LIMIT = 1
MAX_RANK_LIMIT = 30
_SPARK_CONCURRENCY = 8

_USAGE_HINT = "用法：成交排行 [成交额|成交量] [条数，默认15，最多30]，例如：成交额排行、成交量排行 20"
_TOKEN_SPLIT_RE = re.compile(r"[\s,，/|]+")
_AMOUNT_TOKEN_RE = re.compile(r"^(?:成交额|金额|额|amount)(\d+)?$", re.IGNORECASE)
_VOLUME_TOKEN_RE = re.compile(r"^(?:成交量|手数|量|volume)(\d+)?$", re.IGNORECASE)
_COUNT_TOKEN_RE = re.compile(r"^(?:top|前)?(\d+)(?:只|名|条|个)?$", re.IGNORECASE)
_INDEX_NAMES = ["上证指数", "深证成指", "中证A500", "中证2000"]


def parse_rank_command(command: str, text: str) -> tuple[RankBy, int] | str:
    """解析命令名与参数，返回 (RankBy, limit) 或用法提示字符串。"""
    rank_by = RankBy.VOLUME if "量" in command else RankBy.AMOUNT
    limit = DEFAULT_RANK_LIMIT
    raw = text.strip()
    if not raw:
        return rank_by, limit

    tokens = [tok for tok in _TOKEN_SPLIT_RE.split(raw) if tok]
    pending_prefix = False
    for tok in tokens:
        if tok.lower() in ("top", "前"):
            pending_prefix = True
            continue
        m_amt = _AMOUNT_TOKEN_RE.match(tok)
        if m_amt is not None:
            if pending_prefix:
                return _USAGE_HINT
            rank_by = RankBy.AMOUNT
            if m_amt.group(1) is not None:
                parsed = int(m_amt.group(1))
                if parsed < MIN_RANK_LIMIT:
                    return _USAGE_HINT
                limit = min(parsed, MAX_RANK_LIMIT)
            continue
        m_vol = _VOLUME_TOKEN_RE.match(tok)
        if m_vol is not None:
            if pending_prefix:
                return _USAGE_HINT
            rank_by = RankBy.VOLUME
            if m_vol.group(1) is not None:
                parsed = int(m_vol.group(1))
                if parsed < MIN_RANK_LIMIT:
                    return _USAGE_HINT
                limit = min(parsed, MAX_RANK_LIMIT)
            continue
        m_cnt = _COUNT_TOKEN_RE.match(tok)
        if m_cnt is not None:
            pending_prefix = False
            parsed = int(m_cnt.group(1))
            if parsed < MIN_RANK_LIMIT:
                return _USAGE_HINT
            limit = min(parsed, MAX_RANK_LIMIT)
            continue
        return _USAGE_HINT

    if pending_prefix:
        return _USAGE_HINT
    return rank_by, limit


async def _fetch_sparkline(
    market: MarketDataPort,
    row: RankRow,
    sem: asyncio.Semaphore,
) -> tuple[RankRow, str, str | None, str]:
    """拉取单只上榜股当日分时 SVG；失败时返回原因，榜单行情本身不受影响。"""
    async with sem:
        series = await market.intraday(row.code)
    if is_market_error(series):
        return row, "", None, market_error_text(series)
    svg = sparkline_from_series(series, width=SPARK_W, height=SPARK_H)
    return row, svg, series.provider, ""


async def _gather_sparklines(
    market: MarketDataPort,
    rows: Sequence[RankRow],
) -> tuple[dict[str, str], list[str | None], list[Failure]]:
    sem = asyncio.Semaphore(_SPARK_CONCURRENCY)
    results = await asyncio.gather(*(_fetch_sparkline(market, row, sem) for row in rows))
    sparks: dict[str, str] = {}
    sources: list[str | None] = []
    failures: list[Failure] = []
    for row, svg, provider, reason in results:
        if svg:
            sparks[row.code] = svg
            if provider:
                sources.append(provider)
        if reason:
            failures.append(Failure(label=f"{row.name}({row.code})", reason=reason))
    return sparks, sources, failures


async def draw_market_rank(
    rank_by: RankBy = RankBy.AMOUNT,
    *,
    limit: int = DEFAULT_RANK_LIMIT,
) -> str | bytes:
    """拉取当日成交额或成交量排行榜并渲染为图片。"""
    clamped = max(MIN_RANK_LIMIT, min(int(limit), MAX_RANK_LIMIT))
    label = "成交量" if rank_by == RankBy.VOLUME else "成交额"

    market = get_market()
    snapshot = await market.rank_list(rank_by, limit=clamped)
    if is_market_error(snapshot):
        reason = market_error_text(snapshot)
        ai_return(f"【沪深A股{label}榜】获取排行数据失败：{reason}")
        return f"获取{label}排行榜失败：{reason}"

    index_items, (sparks, sources, failures) = await asyncio.gather(
        quote_index_items(_INDEX_NAMES),
        _gather_sparklines(market, snapshot.rows),
    )
    if failures:
        logger.warning(f"[SayuStock] {label}榜 {len(failures)}/{len(snapshot.rows)} 只分时走势获取失败")

    average = rank_average_change(snapshot.rows)
    _ai_return_market_rank(snapshot, average, failures)

    html = build_market_rank_html(
        snapshot=snapshot,
        index_items=index_items,
        sparklines=sparks,
        sources=sources,
        failures=failures,
    )
    try:
        return await render_html(html, width=rank_page_width(len(snapshot.rows)), label=f"{label}排行榜")
    except RenderError as error:
        logger.warning(f"[SayuStock] {label}排行榜出图失败: {error}")
        return f"{label}排行榜出图失败"


def _ai_return_market_rank(
    snapshot: RankSnapshot,
    average: float | None,
    failures: Sequence[Failure] = (),
) -> None:
    """提取榜单结构化文本，通过 ai_return 交给 AI。"""
    try:
        is_volume = snapshot.rank_by == RankBy.VOLUME.value
        title = "沪深A股成交量榜" if is_volume else "沪深A股成交额榜"
        avg_text = f"{average:+.2f}%" if average is not None else "暂无数据"
        lines = [f"【{title}】TOP {len(snapshot.rows)}，平均涨跌幅: {avg_text}"]
        if failures:
            detail = "、".join(f.label for f in failures)
            lines.append(f"⚠ {len(failures)} 只分时走势获取失败（榜单行情已保留）：{detail}")
        lines.append("榜单明细:")
        for row in snapshot.rows:
            price = f"{row.price:.2f}" if row.price is not None else "N/A"
            change = f"{row.change_pct:+.2f}%" if row.change_pct is not None else "N/A"
            turnover = f"{row.turnover_pct:.2f}%" if row.turnover_pct is not None else "N/A"
            amt = format_rank_amount(row.amount if row.amount is not None else (None if is_volume else row.metric))
            vol = format_rank_volume(
                row.volume if row.volume is not None else (row.metric if is_volume else None),
                unit_hint=snapshot.unit_hint,
            )
            sector = f" [{row.sector}]" if row.sector else ""
            lines.append(
                f"  #{row.rank} {row.name}({row.code}){sector}: "
                f"现价 {price} {change} | 成交额 {amt or 'N/A'} | 成交量 {vol or 'N/A'} | 换手 {turnover}"
            )
        if snapshot.caveat:
            lines.append(f"注：{snapshot.caveat}")
        ai_return("\n".join(lines))
    except Exception as error:
        logger.warning(f"[SayuStock] ai_return 成交排行榜数据提取失败: {error}")
