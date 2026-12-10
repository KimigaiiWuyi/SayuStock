"""模拟盘汇总页：净值曲线 + 月度盈亏 + 按票汇总表，风格沿用买卖点页模板。

净值与基准都按各自首值归一化成百分比，几何只依赖 ``render/charts`` 的
纯计算件；最大回撤区间用竖向色带标在净值曲线上。
"""

from __future__ import annotations

from math import isfinite
from dataclasses import dataclass
from collections.abc import Sequence

from .warn_box import Failure
from ..render.charts import Scale, ticks, bar_width, line_path, sample_indices, symmetric_limit
from ..render.palette import UP, BLUE, DOWN, GRID, AMBER, MUTED, TEXT_SOFT, rgba
from ..render.extras_ui import Metric
from ..render.templates import render_template

PAGE_W = 1130
PAD_X = 30
PANEL_PAD = 18
CHART_W = PAGE_W - PAD_X * 2 - PANEL_PAD * 2

_PAD_L = 52.0
_PAD_R = 12.0
_PAD_T = 14.0
_PAD_B = 26.0


@dataclass(frozen=True, slots=True)
class EquityPoint:
    """归一化后的一个点：pct 为相对各自首值的百分比，None 表示当日缺数据。"""

    day: str
    pct: float | None


@dataclass(frozen=True, slots=True)
class MonthBar:
    label: str
    value: float


@dataclass(frozen=True, slots=True)
class SummaryRow:
    name: str
    code: str
    segments: str
    win_loss: str
    cost: str
    pnl: str
    pnl_tone: str
    ret: str
    ret_tone: str


def _pct_label(value: float) -> str:
    return "0%" if abs(value) < 0.05 else f"{value:+.1f}%"


def build_equity_svg(
    equity: Sequence[EquityPoint],
    bench: Sequence[EquityPoint] = (),
    *,
    dd: tuple[int, int] | None = None,
    dd_label: str = "",
    width: float = CHART_W,
    height: float = 300.0,
) -> str:
    """净值曲线（蓝）+ 基准（灰），均按首值归一；dd = (峰值索引, 谷值索引) 画回撤色带。"""
    if not equity:
        return ""
    values = [point.pct for point in equity if point.pct is not None and isfinite(point.pct)]
    values += [point.pct for point in bench if point.pct is not None and isfinite(point.pct)]
    if not values:
        return ""
    lo = min(0.0, min(values))
    hi = max(0.0, max(values))
    span = max(hi - lo, 1.0)
    lo -= span * 0.08
    hi += span * 0.08

    plot_w = width - _PAD_L - _PAD_R
    plot_h = height - _PAD_T - _PAD_B
    count = len(equity)
    scale = Scale(lo, hi, height - _PAD_B, _PAD_T)

    def x_of(index: int) -> float:
        return _PAD_L + (index + 0.5) * plot_w / count

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" height="{height:.0f}" '
        f'viewBox="0 0 {width:.0f} {height:.0f}">'
    ]
    for tick in ticks(lo, hi, 5):
        y = scale(tick)
        if _PAD_T - 4 <= y <= height - _PAD_B + 4:
            grid = f'<line x1="{_PAD_L:.1f}" y1="{y:.1f}" x2="{width - _PAD_R:.1f}" y2="{y:.1f}" stroke="{GRID}"/>'
            parts.append(grid)
            parts.append(
                f'<text x="{_PAD_L - 7:.1f}" y="{y + 4:.1f}" font-size="11" fill="{MUTED}" text-anchor="end">'
                f"{_pct_label(tick)}</text>"
            )
    if lo < 0 < hi:
        zero_y = scale(0.0)
        parts.append(
            f'<line x1="{_PAD_L:.1f}" y1="{zero_y:.1f}" x2="{width - _PAD_R:.1f}" y2="{zero_y:.1f}" '
            f'stroke="{AMBER}" stroke-width="1" stroke-dasharray="4 3" opacity="0.7"/>'
        )
    if dd is not None and 0 <= dd[0] <= dd[1] < count:
        left = x_of(dd[0]) - plot_w / count / 2
        right = x_of(dd[1]) + plot_w / count / 2
        parts.append(
            f'<rect x="{left:.1f}" y="{_PAD_T:.1f}" width="{max(right - left, 2.0):.1f}" height="{plot_h:.1f}" '
            f'fill="{rgba(DOWN, 0.10)}"/>'
        )
        if dd_label:
            parts.append(
                f'<text x="{(left + right) / 2:.1f}" y="{_PAD_T + 13:.1f}" font-size="11" fill="{DOWN}" '
                f'text-anchor="middle">{dd_label}</text>'
            )
    xs = [x_of(index) for index in range(count)]
    if bench:
        bench_ys = [point.pct if point.pct is not None else None for point in bench]
        parts.append(
            f'<path d="{line_path(xs, [scale(v) if v is not None else None for v in bench_ys])}" '
            f'fill="none" stroke="{MUTED}" stroke-width="1.4" opacity="0.85"/>'
        )
    equity_ys = [scale(point.pct) if point.pct is not None and isfinite(point.pct) else None for point in equity]
    parts.append(f'<path d="{line_path(xs, equity_ys)}" fill="none" stroke="{BLUE}" stroke-width="2"/>')
    last_y = next((y for y in reversed(equity_ys) if y is not None), None)
    last_x = xs[-1]
    if last_y is not None:
        parts.append(f'<circle cx="{last_x:.1f}" cy="{last_y:.1f}" r="3" fill="{BLUE}"/>')
    for index in sample_indices(count, 6):
        parts.append(
            f'<text x="{x_of(index):.1f}" y="{height - 7:.1f}" font-size="11" fill="{MUTED}" text-anchor="middle">'
            f"{equity[index].day}</text>"
        )
    parts.append("</svg>")
    return "".join(parts)


def build_monthly_bars_svg(bars: Sequence[MonthBar], *, width: float = CHART_W, height: float = 170.0) -> str:
    """月度已实现盈亏柱状图：红正绿负，零轴居中，柱顶标数值。"""
    if not bars:
        return ""
    values = [item.value for item in bars if isfinite(item.value)]
    if not values:
        return ""
    limit = symmetric_limit(values, minimum=1.0)
    plot_w = width - _PAD_L - _PAD_R
    scale = Scale(-limit, limit, height - _PAD_B, _PAD_T)
    zero_y = scale(0.0)
    count = len(bars)
    bw = bar_width(count, plot_w, fill=0.6)

    def x_of(index: int) -> float:
        return _PAD_L + (index + 0.5) * plot_w / count

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" height="{height:.0f}" '
        f'viewBox="0 0 {width:.0f} {height:.0f}">'
    ]
    for tick in ticks(-limit, limit, 4):
        if abs(tick) < 1e-9:
            continue
        y = scale(tick)
        if _PAD_T - 4 <= y <= height - _PAD_B + 4:
            grid = f'<line x1="{_PAD_L:.1f}" y1="{y:.1f}" x2="{width - _PAD_R:.1f}" y2="{y:.1f}" stroke="{GRID}"/>'
            parts.append(grid)
    parts.append(
        f'<line x1="{_PAD_L:.1f}" y1="{zero_y:.1f}" x2="{width - _PAD_R:.1f}" y2="{zero_y:.1f}" '
        f'stroke="{TEXT_SOFT}" stroke-width="1" opacity="0.6"/>'
    )
    for index, item in enumerate(bars):
        x = x_of(index) - bw / 2
        y_value = scale(item.value)
        top = min(y_value, zero_y)
        bar_h = max(abs(y_value - zero_y), 1.0)
        color = UP if item.value >= 0 else DOWN
        parts.append(f'<rect x="{x:.1f}" y="{top:.1f}" width="{bw:.1f}" height="{bar_h:.1f}" fill="{color}" rx="1"/>')
        label = f"{item.value / 10000:.1f}万" if abs(item.value) >= 10000 else f"{item.value:+,.0f}"
        label_y = top - 4 if item.value >= 0 else top + bar_h + 11
        parts.append(
            f'<text x="{x_of(index):.1f}" y="{label_y:.1f}" font-size="10.5" fill="{color}" text-anchor="middle">'
            f"{label}</text>"
        )
        parts.append(
            f'<text x="{x_of(index):.1f}" y="{height - 7:.1f}" font-size="11" fill="{MUTED}" text-anchor="middle">'
            f"{item.label}</text>"
        )
    parts.append("</svg>")
    return "".join(parts)


def build_papertrade_summary_html(
    *,
    eyebrow: str,
    title: str,
    subtitle: str,
    badge: str,
    badge_tone: str,
    metrics: Sequence[Metric],
    equity_svg: str,
    equity_caption: str,
    monthly_svg: str,
    stock_rows: Sequence[SummaryRow] = (),
    stocks_title: str = "",
    note: str = "",
    failures: Sequence[Failure] = (),
    warn_title: str = "",
    footer: str,
) -> str:
    lines = [f"{item.label}：{item.reason}" for item in failures]
    return render_template(
        "paper_summary.html",
        width=PAGE_W,
        panel_pad=PANEL_PAD,
        eyebrow=eyebrow,
        title=title,
        subtitle=subtitle,
        badge=badge,
        badge_tone=badge_tone,
        metrics_values=metrics,
        equity_svg=equity_svg,
        equity_caption=equity_caption,
        monthly_svg=monthly_svg,
        stock_rows=stock_rows,
        stocks_title=stocks_title,
        note=note,
        warn_title=warn_title,
        warning_lines=lines,
        footer=footer,
    )
