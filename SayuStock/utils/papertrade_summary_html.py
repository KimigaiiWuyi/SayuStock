"""模拟盘汇总页：左栏净值/日收益/月度盈亏，右栏双列按票汇总。

净值与基准都按各自首值归一化成百分比，几何只依赖 ``render/charts`` 的
纯计算件；最大回撤区间用竖向色带标在净值曲线上。
"""

from __future__ import annotations

from math import isfinite
from datetime import date, timedelta
from dataclasses import dataclass
from collections.abc import Sequence

from .warn_box import Failure
from ..render.charts import Scale, ticks, bar_width, line_path, sample_indices, symmetric_limit
from ..render.palette import (
    UP,
    BLUE,
    DOWN,
    GRID,
    PAGE,
    AMBER,
    MUTED,
    GRID_SOFT,
    TEXT_SOFT,
    mix,
    rgba,
)
from ..render.extras_ui import Metric
from ..render.templates import render_template

PAGE_W = 1130
PANEL_PAD = 18
COL_GAP = 14
LEFT_W = 596
CHART_W = LEFT_W - PANEL_PAD * 2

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
class DayReturn:
    """一个快照日的日收益率（%）；None 表示该日没有可比的前一快照。"""

    day: date
    pct: float | None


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
    trades: str = ""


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
            center = max((left + right) / 2, _PAD_L + 48)
            parts.append(
                f'<text x="{center:.1f}" y="{_PAD_T + 30:.1f}" font-size="11" fill="{DOWN}" '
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
        anchor = "start" if index == 0 else "end" if index == count - 1 else "middle"
        label_x = x_of(index)
        if index == 0:
            label_x = _PAD_L
        elif index == count - 1:
            label_x = width - _PAD_R
        parts.append(
            f'<text x="{label_x:.1f}" y="{height - 7:.1f}" font-size="11" fill="{MUTED}" text-anchor="{anchor}">'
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


_HEAT_GAP = 4.0
_HEAT_TOP = 18.0
_HEAT_ROWS = 5


def _heat_color(pct: float | None, cap: float) -> str:
    if pct is None or not isfinite(pct):
        return GRID_SOFT
    if abs(pct) < 0.005:
        return GRID
    share = min(abs(pct) / cap, 1.0) if cap > 0 else 0.0
    return mix(UP if pct > 0 else DOWN, PAGE, 0.16 + 0.72 * share)


def build_daily_heatmap_svg(points: Sequence[DayReturn], *, width: float = CHART_W, height: float = 148.0) -> str:
    """日收益热力图：工作日为行、周为列，红涨绿跌，颜色深浅按幅度归一。"""
    if not points:
        return ""
    first = min(point.day for point in points)
    last = max(point.day for point in points)
    start = first - timedelta(days=first.weekday())
    weeks = max((last - start).days // 7 + 1, 1)
    values = [abs(point.pct) for point in points if point.pct is not None and isfinite(point.pct)]
    cap = max(values) if values else 0.0
    cell = min(
        (width - _HEAT_GAP * (weeks - 1)) / weeks,
        (height - _HEAT_TOP - _HEAT_GAP * (_HEAT_ROWS - 1)) / _HEAT_ROWS,
    )
    cell = max(cell, 4.0)
    grid_w = cell * weeks + _HEAT_GAP * (weeks - 1)
    x0 = (width - grid_w) / 2

    def x_of(column: int) -> float:
        return x0 + column * (cell + _HEAT_GAP)

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" height="{height:.0f}" '
        f'viewBox="0 0 {width:.0f} {height:.0f}">'
    ]
    by_day = {point.day: point.pct for point in points}
    for index in range(weeks):
        monday = start + timedelta(days=index * 7)
        for row in range(_HEAT_ROWS):
            day = monday + timedelta(days=row)
            if day > last:
                continue
            y = _HEAT_TOP + row * (cell + _HEAT_GAP)
            parts.append(
                f'<rect x="{x_of(index):.1f}" y="{y:.1f}" width="{cell:.1f}" height="{cell:.1f}" '
                f'rx="2" fill="{_heat_color(by_day.get(day), cap)}"/>'
            )
    labelled = -3
    for point in sorted(points, key=lambda item: item.day):
        column = (point.day - start).days // 7
        if point.day.day > 7 or column - labelled < 3:
            continue
        labelled = column
        parts.append(
            f'<text x="{x_of(column):.1f}" y="{_HEAT_TOP - 5:.1f}" font-size="10.5" fill="{MUTED}">'
            f"{point.day.month:02d}月</text>"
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
    heatmap_svg: str = "",
    heatmap_stats: Sequence[Metric] = (),
    heatmap_caption: str = "",
    stock_rows: Sequence[SummaryRow] = (),
    stocks_title: str = "",
    note: str = "",
    failures: Sequence[Failure] = (),
    warn_title: str = "",
    footer: str,
) -> str:
    lines = [f"{item.label}：{item.reason}" for item in failures]
    rows = list(stock_rows)
    half = (len(rows) + 1) // 2
    return render_template(
        "paper_summary.html",
        width=PAGE_W,
        panel_pad=PANEL_PAD,
        left_w=LEFT_W,
        col_gap=COL_GAP,
        eyebrow=eyebrow,
        title=title,
        subtitle=subtitle,
        badge=badge,
        badge_tone=badge_tone,
        metrics_values=metrics,
        equity_svg=equity_svg,
        equity_caption=equity_caption,
        monthly_svg=monthly_svg,
        heatmap_svg=heatmap_svg,
        heatmap_stats=heatmap_stats,
        heatmap_caption=heatmap_caption,
        stock_cols=(rows[:half], rows[half:]) if rows else (),
        stock_rows=rows,
        stocks_title=stocks_title,
        note=note,
        warn_title=warn_title,
        warning_lines=lines,
        footer=footer,
    )
