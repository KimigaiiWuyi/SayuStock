"""模拟盘买卖点页面：单只标的的日 K + 成交标注，风格沿用现货页模板。"""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Sequence

from .warn_box import Failure
from ..render.extras_ui import Metric
from ..render.templates import render_template

PAGE_W = 1130
PAD_X = 30
PANEL_PAD = 18
CHART_W = PAGE_W - PAD_X * 2 - PANEL_PAD * 2
CHART_H = 560.0


@dataclass(frozen=True, slots=True)
class TradeRow:
    when: str
    side: str
    tone: str
    name: str
    qty: str
    price: str
    pnl: str
    pnl_tone: str


def build_papertrade_trades_html(
    *,
    eyebrow: str,
    title: str,
    subtitle: str,
    badge: str,
    badge_tone: str,
    metrics: Sequence[Metric],
    svg: str,
    empty: str,
    chart_caption: str,
    trade_rows: Sequence[TradeRow] = (),
    trades_title: str = "",
    note: str = "",
    failures: Sequence[Failure] = (),
    warn_title: str = "",
    footer: str,
    period_rows: Sequence[PeriodRow] = (),
) -> str:
    lines = [f"{item.label}：{item.reason}" for item in failures]
    return render_template(
        "paper_trades.html",
        width=PAGE_W,
        panel_pad=PANEL_PAD,
        eyebrow=eyebrow,
        title=title,
        subtitle=subtitle,
        badge=badge,
        badge_tone=badge_tone,
        metrics_values=metrics,
        svg=svg,
        empty=empty,
        chart_caption=chart_caption,
        trade_rows=trade_rows,
        trades_title=trades_title,
        note=note,
        warn_title=warn_title,
        warning_lines=lines,
        footer=footer,
        period_rows=period_rows,
    )


@dataclass(frozen=True, slots=True)
class PeriodRow:
    span: str
    state: str
    prices: str
    move: str
    move_tone: str
    cost: str
    pnl: str
    pnl_tone: str
    ret: str
    ret_tone: str
