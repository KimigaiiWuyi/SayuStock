"""模拟盘账户、持仓简图、买卖点和收益排行的 Takumi 出图入口。"""

from __future__ import annotations

import asyncio
from math import isfinite
from typing import Literal
from datetime import date, datetime, timedelta
from dataclasses import dataclass
from collections.abc import Mapping, Sequence

from gsuid_core.logger import logger
from gsuid_core.ai_core.trigger_bridge import ai_return
from gsuid_core.utils.plugins_config.gs_config import pic_gen_config

from . import db
from ..render import RenderError, render_html
from ..utils.market import DisplayItem, get_market, is_market_error
from ..utils.warn_box import Failure
from ..utils.sparkline import sparkline_from_series
from ..render.extras_ui import Tone, Metric, direction
from ..render.templates import render_template
from ..utils.index_quotes import quote_index_items
from ..utils.market.enums import KlinePeriod
from ..utils.market.display import source_footer, market_error_text
from ..utils.trade_kline_svg import TradePoint, build_trade_kline_svg
from ..utils.papertrade_periods import HoldingPeriod, holding_periods
from ..utils.paper_holdings_html import (
    SPARK_H,
    SPARK_W,
    PAPER_HOLDINGS_WIDTH,
    PriceBasis,
    HoldingBarRow,
    format_holding_price,
    build_paper_holdings_html,
)
from ..utils.papertrade_trades_html import (
    PAGE_W,
    CHART_H,
    CHART_W,
    TradeRow,
    PeriodRow,
    build_papertrade_trades_html,
)
from ..utils.database.papertrade_models import (
    SayuPaperTrade,
    SayuPaperAccount,
    SayuPaperPosition,
    SayuPaperSnapshot,
)

PAPER_WIDTH = 900


@dataclass(frozen=True, slots=True)
class _AccountPosition:
    name: str
    code: str
    quantity: str
    price: str
    value: str


@dataclass(frozen=True, slots=True)
class _AccountTrade:
    name: str
    side: str
    tone: Tone
    quantity: str
    price: str
    fee: str


@dataclass(frozen=True, slots=True)
class _AccountView:
    name: str
    subtitle: str
    enabled: bool
    equity: str
    pnl: str
    pnl_pct: str
    pnl_tone: Tone
    metrics: tuple[Metric, ...]
    positions: tuple[_AccountPosition, ...]
    trades: tuple[_AccountTrade, ...]


@dataclass(frozen=True, slots=True)
class _RankRow:
    name: str
    trade_date: str
    equity: str
    pnl: str
    pnl_tone: Tone
    return_pct: str
    return_tone: Tone


def _account_trade(trade: SayuPaperTrade) -> _AccountTrade:
    buy = trade.side == "buy"
    return _AccountTrade(
        name=trade.stock_name or trade.stock_code,
        side="买入" if buy else "卖出",
        tone="up" if buy else "down",
        quantity=f"{trade.qty:,}",
        price=f"{trade.price:.2f}",
        fee=f"{trade.fee:.2f}",
    )


def _account_view(
    account: SayuPaperAccount, positions: Sequence[SayuPaperPosition], recent_trades: Sequence[SayuPaperTrade]
) -> _AccountView:
    value = sum(position.qty * position.avg_cost for position in positions)
    equity = account.cash + value
    pnl = equity - account.initial_cash
    pnl_pct = pnl / account.initial_cash if account.initial_cash else 0.0
    share = value / equity if equity else 0.0
    return _AccountView(
        name=account.name,
        subtitle=f"策略 {account.strategy_id} · 风控 {account.mode} · 心跳每 {account.frequency_minutes} 分钟",
        enabled=bool(account.enabled),
        equity=f"{equity:,.0f}",
        pnl=f"{pnl:+,.0f}",
        pnl_pct=f"{pnl_pct:+.2%}",
        pnl_tone=direction(pnl),
        metrics=(
            Metric("期初资金", f"{account.initial_cash:,.0f}"),
            Metric("当前现金", f"{account.cash:,.0f}"),
            Metric("持仓成本", f"{value:,.0f}", note=f"仓位 {share:.1%}"),
        ),
        positions=tuple(
            _AccountPosition(
                position.stock_name or position.stock_code,
                position.stock_code,
                f"{position.qty:,}",
                f"{position.avg_cost:.2f}",
                f"{position.qty * position.avg_cost:,.0f}",
            )
            for position in positions
        ),
        trades=tuple(_account_trade(trade) for trade in recent_trades[:5]),
    )


def _account_html(view: _AccountView) -> str:
    return render_template(
        "paper_account.html",
        width=PAPER_WIDTH,
        account_name=view.name,
        subtitle=view.subtitle,
        enabled=view.enabled,
        equity=view.equity,
        pnl=view.pnl,
        pnl_pct=view.pnl_pct,
        pnl_tone=view.pnl_tone,
        metrics_values=view.metrics,
        positions=view.positions,
        trades=view.trades,
        footer="SayuStock · 模拟盘账户账本",
    )


def _ai_return_page(text: str, label: str) -> None:
    try:
        ai_return(text)
    except (TypeError, ValueError) as error:
        logger.warning(f"[SayuStock][{label}] ai_return 失败: {error}")


def _ai_return_account(view: _AccountView) -> None:
    lines = [
        f"【模拟盘账户】{view.name} · {'运行中' if view.enabled else '已停用'}",
        view.subtitle,
        f"总资产 {view.equity}（持仓按成本计） 累计盈亏 {view.pnl}（{view.pnl_pct}）",
        " · ".join(f"{item.label} {item.value} {item.note}".strip() for item in view.metrics),
        f"当前持仓 {len(view.positions)} 只",
    ]
    lines.extend(
        f"{row.name}({row.code}) {row.quantity}股 均价 {row.price} 持仓成本 {row.value}" for row in view.positions
    )
    lines.append(f"最近交易 {len(view.trades)} 笔")
    lines.extend(f"{row.side} {row.name} {row.quantity}股 @ {row.price} 费 {row.fee}" for row in view.trades)
    _ai_return_page("\n".join(lines), "模拟盘查看")


async def _render_page(
    html: str, *, width: int, label: str, image_format: Literal["png", "jpeg"] = "png"
) -> bytes | str:
    try:
        return await render_html(
            html,
            width=width,
            label=label,
            image_format=image_format,
            jpeg_quality=pic_gen_config.get_config("PicQuality").data,
        )
    except RenderError as error:
        logger.exception(f"[SayuStock][{label}] 出图失败: {error}")
        return f"{label}出图失败"


async def draw_account_view(account_id: int) -> bytes | str:
    acc = await db.PaperAccountRepo.get_by_id(account_id)
    if not acc:
        return "❌ 该模拟盘不存在，发送「模拟盘列表」查看现有的盘"
    positions = await db.PaperPositionRepo.list_by_account(account_id)
    recent_trades = await db.PaperTradeRepo.list_by_account(account_id, limit=5)
    view = _account_view(acc, positions, recent_trades)
    _ai_return_account(view)
    return await _render_page(_account_html(view), width=PAPER_WIDTH, label="模拟盘账户视图", image_format="jpeg")


async def _load_index_items() -> list[DisplayItem]:
    return await quote_index_items(["上证指数", "深证成指", "中证A500", "中证2000"])


def _fallback_price(position: SayuPaperPosition) -> tuple[float, PriceBasis]:
    if position.last_quote_price is not None:
        return float(position.last_quote_price), "上次报价"
    return float(position.avg_cost or 0.0), "成本估值"


async def _fetch_holding_row(position: SayuPaperPosition) -> tuple[HoldingBarRow, str, float | None]:
    price, price_basis = _fallback_price(position)
    day_chg: float | None = None
    spark = ""
    live: float | None = None
    source_id: str | None = None
    spark_provider: str | None = None
    quote_error = ""
    query = position.secid or position.stock_code
    if query:
        series = await get_market().intraday(query)
        if not is_market_error(series):
            quote = series.quote
            if quote is not None:
                if isfinite(quote.price) and quote.price > 0:
                    price = float(quote.price)
                    live = price
                    price_basis = "最新行情"
                if quote.change_pct is not None and isfinite(quote.change_pct):
                    day_chg = float(quote.change_pct)
                if live is not None or day_chg is not None:
                    source_id = quote.provider or series.provider
            spark = sparkline_from_series(series, width=SPARK_W, height=SPARK_H)
            if spark:
                spark_provider = series.provider
        else:
            quote_error = market_error_text(series)
    else:
        quote_error = "持仓缺少行情代码"
    if day_chg is None and not quote_error:
        quote_error = "数据源未返回今日涨跌幅"
    cost = float(position.avg_cost or 0.0)
    qty = int(position.qty)
    mv = price * qty
    unreal = (price - cost) * qty if cost else 0.0
    unreal_pct = (unreal / (cost * qty) * 100.0) if cost and qty else 0.0
    row = HoldingBarRow(
        code=position.stock_code,
        name=position.stock_name or position.stock_code,
        qty=qty,
        avg_cost=cost,
        current_price=round(price, 4),
        day_change_pct=day_chg,
        unrealized_pnl=round(unreal, 2),
        unrealized_pnl_pct=round(unreal_pct, 4),
        market_value=round(mv, 2),
        provider=source_id,
        quote_error=quote_error,
        price_basis=price_basis,
        spark_provider=spark_provider,
    )
    return row, spark, live


def _ai_return_holdings(
    account_name: str,
    cash: float,
    initial_cash: float,
    holdings: list[HoldingBarRow],
) -> None:
    pos_value = sum(h.market_value for h in holdings)
    equity = cash + pos_value
    unreal = sum(h.unrealized_pnl for h in holdings)
    unreal_pct = (unreal / pos_value * 100.0) if pos_value else 0.0
    pnl = equity - initial_cash
    pnl_pct = (pnl / initial_cash * 100.0) if initial_cash else 0.0
    lines = [
        f"【模拟盘自选】{account_name} 总资产 {equity:,.0f} 现金 {cash:,.0f} 持仓 {len(holdings)} 只",
        f"浮盈 {unreal:+.0f}({unreal_pct:+.2f}%) 累计 {pnl:+.0f}({pnl_pct:+.2f}%)",
    ]
    ranked = sorted(holdings, key=lambda h: h.unrealized_pnl_pct, reverse=True)
    for row in ranked:
        day = "未获取" if row.day_change_pct is None else f"{row.day_change_pct:+.2f}%"
        reason = f"（{row.quote_error}）" if row.quote_error else ""
        lines.append(
            f"  {row.name}({row.code}) {row.qty}股 成本 {format_holding_price(row.avg_cost)} "
            f"{row.price_basis} {format_holding_price(row.current_price)} "
            f"今{day}{reason} 持{row.unrealized_pnl_pct:+.2f}%"
        )
    _ai_return_page("\n".join(lines), "模拟盘自选")


async def build_holdings_snapshot_image(account_id: int) -> bytes | str:
    """按账户拉持仓 + 分时，返回图片 bytes 或业务错误文案。"""
    acc = await db.PaperAccountRepo.get_by_id(account_id)
    if not acc:
        from . import account_scope as _scope

        return _scope.not_opened_message()

    positions = await db.PaperPositionRepo.list_by_account(account_id)

    async def _all_rows() -> list[tuple[HoldingBarRow, str, float | None]]:
        if not positions:
            return []
        return list(await asyncio.gather(*[_fetch_holding_row(p) for p in positions]))

    index_items, fetched = await asyncio.gather(_load_index_items(), _all_rows())
    rows: list[HoldingBarRow] = []
    sparks: dict[str, str] = {}
    writes: list[dict[str, str | float | datetime]] = []
    now = datetime.now()
    for position, (row, spark, live) in zip(positions, fetched, strict=True):
        rows.append(row)
        if spark:
            sparks[row.code] = spark
            if position.secid:
                sparks[position.secid] = spark
        if live is not None:
            writes.append({"stock_code": position.stock_code, "price": live, "at": now})
    if writes:
        try:
            await db.PaperPositionRepo.bulk_set_quote(writes, account_id)
        except (OSError, RuntimeError, ValueError) as error:
            logger.debug(f"[SayuStock][PaperTrade] 持仓报价回写跳过: {error}")

    failures = [Failure(label=f"{h.name}({h.code})", reason=h.quote_error) for h in rows if h.quote_error]
    _ai_return_holdings(acc.name, float(acc.cash), float(acc.initial_cash), rows)
    html = build_paper_holdings_html(
        account_name=acc.name,
        strategy_id=acc.strategy_id,
        enabled=int(acc.enabled or 0) == 1,
        cash=float(acc.cash),
        initial_cash=float(acc.initial_cash),
        holdings=rows,
        index_items=index_items,
        sparklines=sparks,
        failures=failures,
        warn_title=f"{len(failures)}/{len(rows)} 只持仓今日行情获取失败",
        tip="个股买卖点：模拟盘自选 <股票>",
    )
    return await _render_page(html, width=PAPER_HOLDINGS_WIDTH, label="模拟盘自选")


def _rank_rows(snapshots: Sequence[SayuPaperSnapshot], accounts: Mapping[int, str]) -> tuple[_RankRow, ...]:
    return tuple(
        _RankRow(
            name=accounts[snap.account_id] if snap.account_id in accounts else f"#{snap.account_id}",
            trade_date=snap.trade_date.isoformat(),
            equity=f"{snap.total_equity:,.0f}",
            pnl=f"{snap.total_pnl:+,.0f}",
            pnl_tone=direction(snap.total_pnl),
            return_pct=f"{snap.total_pnl_pct:+.2f}%",
            return_tone=direction(snap.total_pnl_pct),
        )
        for snap in snapshots[:20]
    )


async def draw_leaderboard() -> bytes | str:
    snaps = await db.PaperSnapshotRepo.list_latest_all_accounts(limit=20)
    accounts = {account.id: account.name for account in await db.PaperAccountRepo.list_all() if account.id is not None}
    rows = _rank_rows(snaps, accounts)
    lines = [
        f"{i}. {row.name}（{row.trade_date}） 总资产 {row.equity} 累计盈亏 {row.pnl} 收益率 {row.return_pct}"
        for i, row in enumerate(rows, 1)
    ]
    _ai_return_page("\n".join(["【模拟盘收益排行 TOP 20】", *(lines or ["暂无排行数据"])]), "模拟盘排行")
    html = render_template(
        "paper_leaderboard.html", width=PAPER_WIDTH, rows=rows, footer="SayuStock · 模拟盘每日净值快照"
    )
    return await _render_page(html, width=PAPER_WIDTH, label="模拟盘排行", image_format="jpeg")


# ============================================================
# 买卖点图：单票日 K + 成交标注
# ============================================================
_WINDOW_LEAD_DAYS = 60  # 首笔成交前留约 40 个交易日
_MIN_WINDOW_DAYS = 180  # 至少约半年（~120 根日 K）
_CLEARED_TAIL_DAYS = 20  # 清仓后再看 2~3 周走势
_CHART_FAIL = "日 K 获取失败"


@dataclass(frozen=True, slots=True)
class _TradeStock:
    code: str
    name: str
    query: str
    qty: int
    avg_cost: float
    trades: tuple[SayuPaperTrade, ...]


@dataclass(frozen=True, slots=True)
class _KlineChart:
    svg: str = ""
    provider: str | None = None
    first_close: float = 0.0
    last_close: float = 0.0
    bars: int = 0
    failure: Failure | None = None
    adjusted: bool = False
    last_bar: str = ""
    late: int = 0


@dataclass(frozen=True, slots=True)
class _TradeStats:
    count: int
    buys: int
    sells: int
    realized: float
    wins: int


def _trade_stats(rows: Sequence[SayuPaperTrade]) -> _TradeStats:
    buys = sum(1 for trade in rows if trade.side == "buy")
    sells = len(rows) - buys
    return _TradeStats(
        count=len(rows),
        buys=buys,
        sells=sells,
        realized=sum(float(trade.realized_pnl) for trade in rows if trade.side == "sell"),
        wins=sum(1 for trade in rows if trade.side == "sell" and float(trade.realized_pnl) > 0),
    )


def _other_stock_labels(others: Sequence[str], grouped: Mapping[str, list[SayuPaperTrade]]) -> list[str]:
    """同盘其他有成交的票的标签列表：note 与 AI 文字共用同一口径。"""
    return [f"{grouped[code][-1].stock_name or code}({code})" for code in others]


def _money(value: float) -> str:
    return f"{value:+,.0f}" if value else "0"


def _trade_points(trades: Sequence[SayuPaperTrade]) -> list[TradePoint]:
    return [
        TradePoint(
            trade.executed_at.date().isoformat(),
            trade.executed_at.strftime("%H:%M"),
            trade.side,
            float(trade.price),
            int(trade.qty),
        )
        for trade in trades
    ]


def _stock_order(positions: Sequence[SayuPaperPosition], grouped: Mapping[str, list[SayuPaperTrade]]) -> list[str]:
    held = [position.stock_code for position in positions if position.stock_code in grouped]
    seen = set(held)
    rest = sorted(
        (code for code in grouped if code not in seen),
        key=lambda code: grouped[code][-1].executed_at,
        reverse=True,
    )
    return [*held, *rest]


async def _stock_chart(stock: _TradeStock) -> _KlineChart:
    points = _trade_points(stock.trades)
    today = date.today()
    first = date.fromisoformat(points[0].at_day)
    last = date.fromisoformat(points[-1].at_day)
    # 已清仓的票画到最后一笔之后几周收尾，别留几个月的空白尾巴
    end = today if stock.qty > 0 else min(today, last + timedelta(days=_CLEARED_TAIL_DAYS))
    start = min(first - timedelta(days=_WINDOW_LEAD_DAYS), end - timedelta(days=_MIN_WINDOW_DAYS))
    series = await get_market().kline(stock.query, KlinePeriod.D1, start=start, end=end)
    if is_market_error(series):
        reason = market_error_text(series)
        return _KlineChart(failure=Failure(label=f"{stock.name}({stock.code})", reason=reason))
    bars = series.bars
    svg = build_trade_kline_svg(bars, points, width=CHART_W, height=CHART_H)
    last_day = bars[-1].ts.date()
    late = sum(1 for trade in stock.trades if trade.executed_at.date() > last_day)
    return _KlineChart(
        svg=svg,
        provider=series.provider,
        first_close=bars[0].close,
        last_close=bars[-1].close,
        bars=len(bars),
        adjusted=series.adjusted,
        last_bar=last_day.strftime("%m-%d"),
        late=late,
    )


def _trade_rows(trades: Sequence[SayuPaperTrade]) -> list[TradeRow]:
    rows: list[TradeRow] = []
    for trade in reversed(trades):
        buy = trade.side == "buy"
        pnl = float(trade.realized_pnl)
        rows.append(
            TradeRow(
                when=trade.executed_at.strftime("%m-%d %H:%M"),
                side="买入" if buy else "卖出",
                tone="up" if buy else "down",
                name=trade.stock_name or trade.stock_code,
                qty=f"{int(trade.qty):,}",
                price=f"{float(trade.price):.2f}",
                pnl="—" if buy else _money(pnl),
                pnl_tone="flat" if buy else direction(pnl),
            )
        )
    return rows


def _pct_text(value: float | None) -> str:
    return f"{value:+.2f}%" if value is not None else "—"


def _period_rows(periods: Sequence[HoldingPeriod]) -> list[PeriodRow]:
    rows: list[PeriodRow] = []
    for period in periods:
        closed = period.closed_at is not None
        end_day = f"{period.closed_at:%m-%d}" if closed else "持仓中"
        rows.append(
            PeriodRow(
                span=f"{period.opened_at:%m-%d} → {end_day}",
                state="已清仓" if closed else "持仓中",
                prices=(
                    f"{period.entry_price:.2f} → {period.exit_price:.2f}"
                    if period.exit_price is not None
                    else f"{period.entry_price:.2f} → —"
                ),
                move=_pct_text(period.move_pct),
                move_tone=direction(period.move_pct),
                cost=f"{period.cost:,.0f}",
                pnl=_money(period.pnl) if period.pnl is not None else "—",
                pnl_tone=direction(period.pnl),
                ret=_pct_text(period.return_pct),
                ret_tone=direction(period.return_pct),
            )
        )
    return rows


def _trades_ai_text(
    account: SayuPaperAccount,
    stock: _TradeStock,
    rows: Sequence[SayuPaperTrade],
    chart: _KlineChart,
    stats: _TradeStats,
    others: Sequence[str],
    grouped: Mapping[str, list[SayuPaperTrade]],
    periods: Sequence[HoldingPeriod],
) -> str:
    state = f"持仓 {stock.qty:,} 股 成本 {stock.avg_cost:.2f}" if stock.qty else "已清仓"
    lines = [
        f"【模拟盘买卖点】{account.name} · {stock.name}({stock.code}) {state}"
        f" 成交 {stats.count} 笔（买 {stats.buys} 卖 {stats.sells}） 已实现 {stats.realized:+,.0f}",
    ]
    for trade in rows:
        lines.append(
            f"  {trade.executed_at:%m-%d %H:%M} {'买' if trade.side == 'buy' else '卖'}"
            f" {int(trade.qty)}股 @{float(trade.price):.2f}"
            f"{f' 实现 {float(trade.realized_pnl):+,.0f}' if trade.side == 'sell' else ''}"
        )
    if chart.failure is not None:
        lines.append(f"{_CHART_FAIL}：{chart.failure.reason}")
    elif chart.bars:
        adjust_text = "前复权" if chart.adjusted else "不复权"
        lines.append(f"日 K {chart.bars} 根（{adjust_text}），区间 {chart.first_close:.2f} → {chart.last_close:.2f}")
    if chart.late:
        lines.append(f"{chart.late} 笔成交晚于最新 K 线 {chart.last_bar}，图上未标出")
    if periods:
        lines.append("持仓区间：")
        for period in periods:
            closed = period.closed_at is not None
            end_day = f"{period.closed_at:%m-%d}" if closed else "持仓中"
            span = f"{period.opened_at:%m-%d}→{end_day}"
            exit_label = "清仓" if closed else "现价"
            exit_price = f"{period.exit_price:.2f}" if period.exit_price is not None else "—"
            pnl_text = _money(period.pnl) if period.pnl is not None else "—"
            lines.append(
                f"  {span} {'已清仓' if closed else '持仓中'} 建仓 {period.entry_price:.2f}→{exit_label} {exit_price}"
                f" 涨跌 {_pct_text(period.move_pct)} 投入 {period.cost:,.0f}"
                f" 盈亏 {pnl_text} 收益率 {_pct_text(period.return_pct)}"
            )
    if others:
        lines.append("同盘其他有成交的票：" + "、".join(_other_stock_labels(others, grouped)))
    return "\n".join(lines)


def _period_return(periods: Sequence[HoldingPeriod]) -> float | None:
    computable = [item for item in periods if item.pnl is not None]
    if not computable:
        return None
    total_cost = sum(item.cost for item in computable)
    if total_cost <= 0:
        return None
    total_pnl = sum(item.pnl for item in computable if item.pnl is not None)
    return total_pnl / total_cost * 100.0


def _metric_return_value(periods: Sequence[HoldingPeriod]) -> str:
    ret = _period_return(periods)
    return f"{ret:+.2f}%" if ret is not None else "—"


def _metric_return_tone(periods: Sequence[HoldingPeriod]) -> Tone:
    return direction(_period_return(periods))


def _metric_return_note(periods: Sequence[HoldingPeriod]) -> str:
    if len(periods) != 1:
        return f"{len(periods)} 段持仓，明细见下" if periods else ""
    only = periods[0]
    tail = "清仓" if only.closed_at is not None else "现价"
    return f"建仓→{tail} {_pct_text(only.move_pct)}"


async def draw_papertrade_trades(account_id: int, *, stock_code: str | None = None) -> bytes | str:
    """单票「日 K + 买卖点」图；未指定标的时看最近成交的那只。"""
    acc = await db.PaperAccountRepo.get_by_id(account_id)
    if not acc:
        from . import account_scope as _scope

        return _scope.not_opened_message()

    positions = await db.PaperPositionRepo.list_by_account(account_id)
    trades = await db.PaperTradeRepo.list_ascending(account_id)
    if not trades:
        return f"ℹ️ 模拟盘「{acc.name}」暂无成交记录，买卖点图需要至少一笔成交"

    grouped: dict[str, list[SayuPaperTrade]] = {}
    for trade in trades:
        grouped.setdefault(trade.stock_code, []).append(trade)
    order = _stock_order(positions, grouped)
    target = stock_code or trades[-1].stock_code
    if target not in grouped:
        return f"ℹ️ 模拟盘「{acc.name}」没有 {target} 的成交记录"

    held = {position.stock_code: position for position in positions}
    rows = grouped[target]
    position = held.get(target)
    stock = _TradeStock(
        code=target,
        name=(position.stock_name if position else "") or rows[-1].stock_name or target,
        query=(position.secid if position else "") or rows[-1].secid or target,
        qty=int(position.qty) if position else 0,
        avg_cost=float(position.avg_cost) if position else 0.0,
        trades=tuple(rows),
    )
    chart = await _stock_chart(stock)
    failures = [chart.failure] if chart.failure is not None else []
    warn_title = f"⚠ {stock.name}({stock.code}) 日 K 获取失败" if chart.failure is not None else ""
    if chart.late:
        failures.append(
            Failure(
                label=f"{stock.name}({stock.code})",
                reason=f"{chart.late} 笔成交晚于最新 K 线 {chart.last_bar}",
            )
        )
        if not warn_title:
            warn_title = f"⚠ {stock.name}({stock.code}) K 线未更新到最新成交"

    stats = _trade_stats(rows)
    win_rate = stats.wins / stats.sells * 100.0 if stats.sells else 0.0
    mark = chart.last_close if chart.bars else None
    if mark is None and position is not None and position.last_quote_price is not None:
        mark = float(position.last_quote_price)
    periods = holding_periods(rows, mark_price=mark, open_avg_cost=stock.avg_cost)
    period = f"{rows[0].executed_at:%m-%d} → {rows[-1].executed_at:%m-%d}"
    metrics = (
        Metric("成交笔数", f"{stats.count}", note=f"买 {stats.buys} · 卖 {stats.sells}"),
        Metric("已实现盈亏", _money(stats.realized), direction(stats.realized)),
        Metric("卖出胜率", f"{win_rate:.0f}%", note=f"{stats.wins}/{stats.sells}" if stats.sells else "无卖出"),
        Metric(
            "当前持仓",
            f"{stock.qty:,} 股" if stock.qty else "已清仓",
            note=f"成本 {stock.avg_cost:.2f}" if stock.qty else "",
        ),
        Metric(
            "持仓收益率",
            _metric_return_value(periods),
            _metric_return_tone(periods),
            note=_metric_return_note(periods),
        ),
    )
    others = [code for code in order if code != target]
    note = ""
    if others:
        labels = _other_stock_labels(others, grouped)
        listed = "、".join(labels[:6])
        tail = f" 等 {len(others)} 只" if len(others) > 6 else ""
        note = f"同盘其他有成交的票：{listed}{tail}。发「模拟盘买卖点 <代码>」切换。"

    _ai_return_page(
        _trades_ai_text(acc, stock, rows, chart, stats, others, grouped, periods),
        "模拟盘买卖点",
    )
    html = build_papertrade_trades_html(
        eyebrow="模拟盘买卖点",
        title=f"{acc.name} · {stock.name}",
        subtitle=f"策略 {acc.strategy_id} · 成交区间 {period} · 日 K {chart.bars} 根",
        badge=stock.code,
        badge_tone="info",
        metrics=metrics,
        svg=chart.svg,
        empty=f"{_CHART_FAIL}，本条只给出成交记录",
        chart_caption=(
            "框内：行为 · 时间 · 均价×股数（同日同向合并）· 淡蓝底为持仓区间 · "
            + ("K 线前复权，标注价是真实成交价" if chart.adjusted else "K 线不复权，标注价是真实成交价")
        ),
        trade_rows=_trade_rows(rows),
        trades_title=f"{stock.name} 全部成交",
        note=note,
        failures=failures,
        warn_title=warn_title,
        period_rows=_period_rows(periods),
        footer=source_footer(chart.provider, note="模拟盘买卖点")
        if chart.provider
        else "数据来源：未标注 | SayuStock 模拟盘买卖点",
    )
    return await _render_page(html, width=PAGE_W, label="模拟盘买卖点")
