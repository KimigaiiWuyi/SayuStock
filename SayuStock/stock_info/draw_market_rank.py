"""当日成交额 / 成交量排行榜出图与 AI 文本输出（个股单列前排，板块双列前后排）。"""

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
    DOUBLE_RANK_WIDTH,
    rank_page_width,
    rank_scope_title,
    format_rank_amount,
    format_rank_volume,
    is_board_list_scope,
    rank_average_change,
    build_market_rank_html,
)

DEFAULT_RANK_LIMIT = 20
DEFAULT_BOARD_RANK_LIMIT = 10
MIN_RANK_LIMIT = 1
MAX_RANK_LIMIT = 20
_SPARK_CONCURRENCY = 8

_USAGE_HINT = (
    "用法：成交排行 [板块/市场] [成交额|成交量] [条数，个股默认前20单列，板块默认前10/后10双列，最多20]\n"
    "示例：成交额排行、板块成交排行、板块成交量排行 概念 10、成交额排行 创业板、成交额排行 半导体"
)
_TOKEN_SPLIT_RE = re.compile(r"[\s,，/|]+")
_AMOUNT_TOKEN_RE = re.compile(r"^(?:成交额|金额|额|amount)(\d+)?$", re.IGNORECASE)
_VOLUME_TOKEN_RE = re.compile(r"^(?:成交量|手数|量|volume)(\d+)?$", re.IGNORECASE)
_COUNT_TOKEN_RE = re.compile(r"^(?:top|前)?(\d+)(?:只|名|条|个)?$", re.IGNORECASE)
_INDEX_NAMES = ["上证指数", "深证成指", "中证A500", "中证2000"]

_BOARD_ALIASES: dict[str, str] = {
    "行业": "行业板块",
    "行业板块": "行业板块",
    "行业榜": "行业板块",
    "板块": "行业板块",
    "板块榜": "行业板块",
    "概念": "概念板块",
    "概念板块": "概念板块",
    "概念榜": "概念板块",
    "题材": "概念板块",
    "题材板块": "概念板块",
    "地域": "地域板块",
    "地域板块": "地域板块",
    "地域榜": "地域板块",
    "地区": "地域板块",
    "地区板块": "地域板块",
    "沪深a": "沪深A",
    "a股": "沪深A",
    "沪深": "沪深A",
    "创业板": "创业板",
    "创业": "创业板",
    "科创板": "科创板",
    "科创": "科创板",
    "北交所": "北证A",
    "北证a": "北证A",
    "北a": "北证A",
    "北证": "北证A",
    "京a": "北证A",
    "沪a": "沪A",
    "上证a": "沪A",
    "沪市": "沪A",
    "上证": "沪A",
    "深a": "深A",
    "深证a": "深A",
    "深市": "深A",
    "深证": "深A",
    "主板": "主板",
    "沪深主板": "主板",
    "全a": "沪深京A",
    "沪深京a": "沪深京A",
    "全部a股": "沪深京A",
    "沪深300": "沪深300",
    "300": "沪深300",
    "上证50": "上证50",
    "港股": "港股",
    "港": "港股",
    "hk": "港股",
    "美股": "美股",
    "美": "美股",
    "us": "美股",
    "中概股": "中概股",
    "中国概念股": "中概股",
    "中概": "中概股",
}


def normalize_rank_board(raw: str) -> str:
    """规范化板块/市场别名为 Port 可识别的 board 键；具体行业/概念剥离尾部「板块」。"""
    text = raw.strip()
    lower = text.lower()
    if lower in _BOARD_ALIASES:
        return _BOARD_ALIASES[lower]
    if len(text) > 2 and text.endswith("板块"):
        stripped = text[:-2].strip()
        if stripped.lower() in _BOARD_ALIASES:
            return _BOARD_ALIASES[stripped.lower()]
        return stripped
    return text


def parse_rank_command(command: str, text: str) -> tuple[RankBy, int, str | None] | str:
    """解析命令名与参数，返回 (RankBy, limit, board) 或用法提示字符串。"""
    rank_by = RankBy.VOLUME if "量" in command else RankBy.AMOUNT
    board: str | None = "行业板块" if "板块" in command else None
    board_explicit = False
    limit: int | None = None
    raw = text.strip()
    if not raw:
        default_limit = DEFAULT_BOARD_RANK_LIMIT if is_board_list_scope(board) else DEFAULT_RANK_LIMIT
        return rank_by, default_limit, board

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
        if pending_prefix:
            return _USAGE_HINT
        normalized = normalize_rank_board(tok)
        if board_explicit and normalized != board:
            return _USAGE_HINT
        board = normalized
        board_explicit = True

    if pending_prefix:
        return _USAGE_HINT
    final_limit = (
        limit if limit is not None else (DEFAULT_BOARD_RANK_LIMIT if is_board_list_scope(board) else DEFAULT_RANK_LIMIT)
    )
    return rank_by, final_limit, board


def _sparkline_query(row: RankRow) -> str:
    """优先使用 secid（支持 90.BKxxxx / 116.xxxxx / 105.NVDA 等）；新浪内部板块节点跳过分时。"""
    if row.secid:
        return row.secid
    if len(row.code) == 6 and row.code.isdigit():
        return row.code
    return ""


async def _fetch_sparkline(
    market: MarketDataPort,
    row: RankRow,
    sem: asyncio.Semaphore,
) -> tuple[RankRow, str, str | None, str]:
    """拉取单条上榜标的当日分时 SVG；失败时返回原因，榜单行情本身不受影响。"""
    query = _sparkline_query(row)
    if not query:
        return row, "", None, ""
    async with sem:
        series = await market.intraday(query)
    if is_market_error(series):
        return row, "", None, market_error_text(series)
    svg = sparkline_from_series(series, width=SPARK_W, height=SPARK_H)
    return row, svg, series.provider, ""


async def _gather_sparklines(
    market: MarketDataPort,
    rows: Sequence[RankRow],
) -> tuple[dict[str, str], list[str | None], list[Failure]]:
    # 去重避免小板块前排与后排重叠时重复拉分时
    unique_rows: list[RankRow] = []
    seen_codes: set[str] = set()
    for row in rows:
        if row.code not in seen_codes:
            seen_codes.add(row.code)
            unique_rows.append(row)

    sem = asyncio.Semaphore(_SPARK_CONCURRENCY)
    results = await asyncio.gather(*(_fetch_sparkline(market, row, sem) for row in unique_rows))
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
    limit: int | None = None,
    board: str | None = None,
) -> str | bytes:
    """拉取当日成交额或成交量排行榜并渲染为图片（个股单列前排，板块双列前后排）。"""
    dual_panel = is_board_list_scope(board)
    default_limit = DEFAULT_BOARD_RANK_LIMIT if dual_panel else DEFAULT_RANK_LIMIT
    clamped = max(MIN_RANK_LIMIT, min(int(default_limit if limit is None else limit), MAX_RANK_LIMIT))
    is_volume = rank_by == RankBy.VOLUME
    title = rank_scope_title(board, is_volume=is_volume)

    market = get_market()
    failures: list[Failure] = []
    bottom_snapshot: RankSnapshot | None = None
    if dual_panel:
        top_result, bottom_result, index_items = await asyncio.gather(
            market.rank_list(rank_by, limit=clamped, high_first=True, board=board),
            market.rank_list(rank_by, limit=clamped, high_first=False, board=board),
            quote_index_items(_INDEX_NAMES),
        )
        if is_market_error(top_result):
            reason = market_error_text(top_result)
            ai_return(f"【{title}】获取排行数据失败：{reason}")
            return f"获取{title}失败：{reason}"
        if is_market_error(bottom_result):
            failures.append(Failure(label="后排榜单", reason=market_error_text(bottom_result)))
        else:
            bottom_snapshot = bottom_result
    else:
        top_result, index_items = await asyncio.gather(
            market.rank_list(rank_by, limit=clamped, high_first=True, board=board),
            quote_index_items(_INDEX_NAMES),
        )
        if is_market_error(top_result):
            reason = market_error_text(top_result)
            ai_return(f"【{title}】获取排行数据失败：{reason}")
            return f"获取{title}失败：{reason}"

    resolved_title = rank_scope_title(top_result.scope or board, is_volume=is_volume)
    all_rows = list(top_result.rows) + (list(bottom_snapshot.rows) if bottom_snapshot is not None else [])
    sparks, sources, spark_failures = await _gather_sparklines(market, all_rows)
    failures.extend(spark_failures)
    if failures:
        logger.warning(f"[SayuStock] {resolved_title} {len(failures)} 项数据获取异常")

    average = rank_average_change(top_result.rows)
    _ai_return_market_rank(top_result, bottom_snapshot, average, failures, dual_panel=dual_panel)

    html = build_market_rank_html(
        snapshot=top_result,
        bottom_snapshot=bottom_snapshot,
        index_items=index_items,
        sparklines=sparks,
        sources=sources,
        failures=failures,
        dual_panel=dual_panel,
    )
    page_width = DOUBLE_RANK_WIDTH if dual_panel else rank_page_width(len(top_result.rows), dual_panel=False)
    try:
        return await render_html(html, width=page_width, label=resolved_title)
    except RenderError as error:
        logger.warning(f"[SayuStock] {resolved_title}出图失败: {error}")
        return f"{resolved_title}出图失败"


def _format_rank_line(
    row: RankRow,
    *,
    prefix: str,
    is_volume: bool,
    unit_hint: str,
    scope: str | None,
) -> str:
    price = f"{row.price:.2f}" if row.price is not None else "N/A"
    change = f"{row.change_pct:+.2f}%" if row.change_pct is not None else "N/A"
    turnover = f"{row.turnover_pct:.2f}%" if row.turnover_pct is not None else "N/A"
    amt = format_rank_amount(row.amount if row.amount is not None else (None if is_volume else row.metric))
    vol = format_rank_volume(
        row.volume if row.volume is not None else (row.metric if is_volume else None),
        unit_hint=unit_hint,
        scope=scope,
    )
    tag_parts: list[str] = []
    if row.sector:
        tag_parts.append(row.sector)
    if row.lead_name:
        lead_chg = f" {row.lead_change_pct:+.2f}%" if row.lead_change_pct is not None else ""
        tag_parts.append(f"领涨:{row.lead_name}{lead_chg}")
    tag = f" [{' / '.join(tag_parts)}]" if tag_parts else ""
    return (
        f"  {prefix}{row.rank} {row.name}({row.code}){tag}: "
        f"现价 {price} {change} | 成交额 {amt or 'N/A'} | 成交量 {vol or 'N/A'} | 换手 {turnover}"
    )


def _ai_return_market_rank(
    snapshot: RankSnapshot,
    bottom_snapshot: RankSnapshot | None,
    average: float | None,
    failures: Sequence[Failure] = (),
    *,
    dual_panel: bool = False,
) -> None:
    """提取排行结构化文本，通过 ai_return 交给 AI。"""
    try:
        is_volume = snapshot.rank_by == RankBy.VOLUME.value
        title = rank_scope_title(snapshot.scope, is_volume=is_volume)
        avg_text = f"{average:+.2f}%" if average is not None else "暂无数据"
        if dual_panel or bottom_snapshot is not None:
            bot_count = len(bottom_snapshot.rows) if bottom_snapshot is not None else 0
            lines = [f"【{title}】前排 TOP {len(snapshot.rows)} / 后排 末 {bot_count}，前排平均涨跌幅: {avg_text}"]
        else:
            lines = [f"【{title}】TOP {len(snapshot.rows)}，平均涨跌幅: {avg_text}"]
        if failures:
            detail = "、".join(f"{f.label}({f.reason})" for f in failures)
            lines.append(f"⚠ {len(failures)} 项数据获取异常：{detail}")
        if dual_panel or bottom_snapshot is not None:
            lines.append("前排明细:")
        for row in snapshot.rows:
            lines.append(
                _format_rank_line(
                    row,
                    prefix="#",
                    is_volume=is_volume,
                    unit_hint=snapshot.unit_hint,
                    scope=snapshot.scope,
                )
            )
        if bottom_snapshot is not None and bottom_snapshot.rows:
            lines.append("后排明细:")
            for row in bottom_snapshot.rows:
                lines.append(
                    _format_rank_line(
                        row,
                        prefix="末",
                        is_volume=is_volume,
                        unit_hint=bottom_snapshot.unit_hint,
                        scope=bottom_snapshot.scope or snapshot.scope,
                    )
                )
        if snapshot.caveat:
            lines.append(f"注：{snapshot.caveat}")
        ai_return("\n".join(lines))
    except Exception as error:
        logger.warning(f"[SayuStock] ai_return 成交排行榜数据提取失败: {error}")
