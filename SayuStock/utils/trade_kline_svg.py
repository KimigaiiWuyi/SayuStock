"""模拟盘日 K 线 + 买卖点标注（内联 SVG，供 HTML 页面直接插入）。

只负责几何：``KlineSeries`` 的 bars 与成交点都在这里映射成 SVG 坐标。
成交价是**真实成交价**，日 K 不一定是前复权（以 ``KlineSeries.adjusted`` 为准），
两者口径可能不同，所以买卖点不落在价格轴上（前复权时实测约 22% 的成交价
会漂出当日高低区间），而是贴在当日蜡烛的下沿（买）/ 上沿（卖）。

标注分四种行为：**建仓（空心▲）/ 买入（实心▲）/ 卖出（实心▼）/ 清仓（空心▼）**，
框里同时写行为、时间和「均价 × 股数」；框的排布沿用 ``render/compare.py``
的候选位 + 重叠代价做法，密集时自动上下错、左右让位，并用虚线引到三角。
同一天同方向的成交合并成一个框（带笔数），成交变多也不会刷满整张图。
"""

from __future__ import annotations

from math import isfinite
from bisect import bisect_left
from dataclasses import dataclass
from collections.abc import Sequence

from .market.models import Bar
from ..render.charts import ticks
from ..render.palette import (
    UP,
    BLUE,
    DOWN,
    FLAT,
    GRID,
    PAGE,
    PINK,
    MUTED,
    BORDER,
    TEXT_SOFT,
    rgba,
)
from ..render.chart_page import sample_indices

RIGHT_AXIS_W = 72.0
BOTTOM_AXIS_H = 26.0
TOP_PAD = 16.0
VOLUME_H = 96.0
VOLUME_GAP = 18.0
BAR_MAX_W = 16.0
BAR_MIN_W = 1.4
MARK_GAP = 10.0
MARK_SIZE = 6.0
BIG_MARK_SIZE = 7.5
BOX_FONT = 12.0
BOX_LINE_H = 15.0
BOX_PAD_X = 9.0
BOX_PAD_Y = 5.0
BOX_GAP = 16.0


@dataclass(frozen=True, slots=True)
class TradePoint:
    """一笔成交在图上需要的最小信息。"""

    at_day: str
    at_time: str
    side: str
    price: float
    qty: int


@dataclass(frozen=True, slots=True)
class ActionMark:
    """同日同向合并后的一个标记，带上四态行为与发生时间。"""

    index: int
    side: str
    action: str
    price: float
    qty: int
    count: int
    at: str


@dataclass(slots=True)
class _Group:
    amount: float
    qty: int
    count: int
    first: str
    last: str
    start_qty: int
    end_qty: int


def _valid_sorted(trades: Sequence[TradePoint]) -> list[TradePoint]:
    """方向合法、价格有限的成交按时间正序；marks 与 spans 共用同一趟回放。"""
    return [
        trade
        for trade in sorted(trades, key=lambda item: (item.at_day, item.at_time))
        if trade.side in ("buy", "sell") and isfinite(trade.price)
    ]


def place_marks(bars: Sequence[Bar], trades: Sequence[TradePoint]) -> list[ActionMark]:
    """成交 → 四态标记。0 → 正为建仓、归零为清仓，其余买/卖为买入/卖出。"""
    if not bars:
        return []
    by_day: dict[str, int] = {}
    for index, bar in enumerate(bars):
        by_day.setdefault(bar.ts.date().isoformat(), index)
    groups: dict[tuple[int, str], _Group] = {}
    qty = 0
    for trade in _valid_sorted(trades):
        start_qty = qty
        qty += trade.qty if trade.side == "buy" else -trade.qty
        index = by_day.get(trade.at_day)
        # 日期不在 K 线里的成交（停牌/缓存未更新）只不画，持仓累计必须照算，
        # 否则其后的清仓会被误判成卖出、建仓被误判成买入。
        if index is None:
            continue
        key = (index, trade.side)
        bucket = groups.get(key)
        if bucket is None:
            groups[key] = _Group(trade.price * trade.qty, trade.qty, 1, trade.at_time, trade.at_time, start_qty, qty)
            continue
        bucket.amount += trade.price * trade.qty
        bucket.qty += trade.qty
        bucket.count += 1
        bucket.last = trade.at_time
        bucket.end_qty = qty

    marks: list[ActionMark] = []
    for (index, side), bucket in sorted(groups.items()):
        price = bucket.amount / bucket.qty if bucket.qty else 0.0
        if side == "buy":
            action = "建仓" if bucket.start_qty == 0 else "买入"
            at = bucket.first
        else:
            closes = bucket.end_qty == 0
            action = "清仓" if closes else "卖出"
            at = bucket.last if closes else bucket.first
        marks.append(
            ActionMark(
                index=index,
                side=side,
                action=action,
                price=price,
                qty=bucket.qty,
                count=bucket.count,
                at=f"{bars[index].ts.date().isoformat()[5:]} {at}",
            )
        )
    return marks


def _price_text(value: float) -> str:
    return f"{value:.2f}" if abs(value) >= 1 else f"{value:.3f}"


def _text_width(text: str) -> float:
    return sum(BOX_FONT if ord(char) > 0x2E80 else BOX_FONT * 0.55 for char in text)


@dataclass(frozen=True, slots=True)
class _Box:
    anchor_x: float
    anchor_y: float
    lines: tuple[tuple[str, str], ...]
    color: str
    above: bool


@dataclass(frozen=True, slots=True)
class _PlacedBox:
    x: float
    y: float
    width: float
    height: float
    anchor_x: float
    anchor_y: float
    lines: tuple[tuple[str, str], ...]
    color: str


def _place_boxes(boxes: Sequence[_Box], *, right: float, bottom: float) -> list[_PlacedBox]:
    """候选位 + 重叠代价：与 render/compare.py 的 TagBox 排布同一思路。"""
    placed: list[tuple[float, float, float, float]] = []
    out: list[_PlacedBox] = []
    min_x, max_x = 6.0, right - 10.0
    min_y, max_y = TOP_PAD + 4.0, bottom - 4.0
    for box in boxes:
        width = max(_text_width(text) for text, _ in box.lines) + BOX_PAD_X * 2
        height = len(box.lines) * BOX_LINE_H + BOX_PAD_Y * 2
        base_dy = -height - BOX_GAP if box.above else BOX_GAP
        flip_dy = BOX_GAP if box.above else -height - BOX_GAP
        step = -1.0 if box.above else 1.0
        dxs = (-width / 2, -width - 10.0, 10.0, -width - 48.0, 48.0)
        dys = (
            base_dy,
            flip_dy,
            base_dy + 34.0 * step,
            flip_dy - 36.0 * step,
            base_dy + 68.0 * step,
            flip_dy - 72.0 * step,
            flip_dy - 108.0 * step,
            flip_dy - 144.0 * step,
        )
        best = (
            max(min_x, min(max_x - width, box.anchor_x - width / 2)),
            max(min_y, min(max_y - height, box.anchor_y + base_dy)),
        )
        best_cost = float("inf")
        for dy in dys:
            for dx in dxs:
                bx = max(min_x, min(max_x - width, box.anchor_x + dx))
                by = max(min_y, min(max_y - height, box.anchor_y + dy))
                overlap = 0.0
                for px, py, pw, ph in placed:
                    ox = max(0.0, min(bx + width + 8, px + pw) - max(bx - 8, px))
                    oy = max(0.0, min(by + height + 8, py + ph) - max(by - 8, py))
                    overlap += ox * oy
                dist = abs(bx + width / 2 - box.anchor_x) + abs(by + height / 2 - box.anchor_y) * 0.4
                cost = overlap * 100.0 + dist
                if cost < best_cost:
                    best_cost = cost
                    best = (bx, by)
                    if overlap == 0.0:
                        break
        bx, by = best
        placed.append((bx, by, width, height))
        out.append(_PlacedBox(bx, by, width, height, box.anchor_x, box.anchor_y, box.lines, box.color))
    return out


def _moving_average(closes: Sequence[float | None], period: int) -> list[float | None]:
    out: list[float | None] = []
    window: list[float] = []
    for value in closes:
        if value is None:
            out.append(None)
            continue
        window.append(value)
        if len(window) > period:
            window.pop(0)
        out.append(sum(window) / len(window) if len(window) == period else None)
    return out


def _polyline(xs: Sequence[float], values: Sequence[float | None]) -> str:
    parts: list[str] = []
    open_segment = False
    for x, value in zip(xs, values, strict=True):
        if value is None:
            open_segment = False
            continue
        parts.append(f"{'L' if open_segment else 'M'}{x:.2f},{value:.2f}")
        open_segment = True
    return " ".join(parts)


def holding_spans(bars: Sequence[Bar], trades: Sequence[TradePoint]) -> list[tuple[int, int]]:
    """持仓区间（含当日买/卖）：按 bar 索引给出 [起, 止] 闭区间。

    成交日按 ``bisect_left`` 归到下一根 bar：窗口前 = 0、缺口日 = 次日 bar、
    晚于末根 bar 的成交不画区间；持仓累计与 ``place_marks`` 同一趟回放。
    """
    if not bars:
        return []
    bar_days = [bar.ts.date().isoformat() for bar in bars]
    events: list[tuple[int, int]] = []
    for trade in _valid_sorted(trades):
        index = bisect_left(bar_days, trade.at_day)
        if index >= len(bars):
            continue
        delta = trade.qty if trade.side == "buy" else -trade.qty
        events.append((index, delta))
    spans: list[tuple[int, int]] = []
    qty = 0
    opened = -1
    for index, delta in events:
        if qty <= 0 and delta > 0:
            opened = index
        qty += delta
        if qty <= 0 and opened >= 0:
            spans.append((opened, index))
            opened = -1
    if opened >= 0 and qty > 0:
        spans.append((opened, len(bars) - 1))
    return spans


def build_trade_kline_svg(
    bars: Sequence[Bar],
    trades: Sequence[TradePoint],
    *,
    width: float = 970.0,
    height: float = 560.0,
) -> str:
    """日 K + 成交量 + MA5/MA20 + 四态买卖点框。无 bars 时返回空串。"""
    if not bars or width <= RIGHT_AXIS_W or height <= TOP_PAD + BOTTOM_AXIS_H + VOLUME_H + VOLUME_GAP:
        return ""

    count = len(bars)
    plot_w = width - RIGHT_AXIS_W
    price_bottom = height - BOTTOM_AXIS_H - VOLUME_H - VOLUME_GAP
    volume_top = height - BOTTOM_AXIS_H - VOLUME_H

    lows = [bar.low for bar in bars if isfinite(bar.low)]
    highs = [bar.high for bar in bars if isfinite(bar.high)]
    if not lows or not highs:
        return ""
    low, high = min(lows), max(highs)
    pad = max((high - low) * 0.10, 0.01)
    low -= pad
    high += pad
    span = high - low if high > low else 1.0

    def x_of(index: int) -> float:
        return (index + 0.5) * plot_w / count

    def y_of(price: float) -> float:
        return price_bottom - (price - low) / span * (price_bottom - TOP_PAD)

    bar_w = min(BAR_MAX_W, max(BAR_MIN_W, plot_w / count * 0.70))
    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" height="{height:.0f}" '
        f'viewBox="0 0 {width:.0f} {height:.0f}">'
    ]

    for span_start, span_end in holding_spans(bars, trades):
        left = x_of(span_start) - bar_w / 2
        right = x_of(span_end) + bar_w / 2
        parts.append(
            f'<rect x="{left:.2f}" y="{TOP_PAD:.2f}" width="{max(right - left, 1.0):.2f}" '
            f'height="{price_bottom - TOP_PAD:.2f}" fill="{rgba(BLUE, 0.07)}"/>'
        )

    for value in ticks(low, high, 5):
        y = y_of(value)
        parts.append(f'<line x1="0" y1="{y:.2f}" x2="{plot_w:.2f}" y2="{y:.2f}" stroke="{GRID}" stroke-width="1"/>')
        parts.append(
            f'<text x="{plot_w + 10:.2f}" y="{y + 4.5:.2f}" fill="{MUTED}" font-size="12">{_price_text(value)}</text>'
        )

    max_volume = max((bar.volume for bar in bars if isfinite(bar.volume)), default=0.0)
    if max_volume > 0:
        for index, bar in enumerate(bars):
            if not isfinite(bar.volume) or bar.volume <= 0:
                continue
            volume_h = bar.volume / max_volume * (VOLUME_H - 6)
            color = UP if bar.close > bar.open else DOWN if bar.close < bar.open else FLAT
            parts.append(
                f'<rect x="{x_of(index) - bar_w / 2:.2f}" y="{volume_top + VOLUME_H - volume_h:.2f}" '
                f'width="{bar_w:.2f}" height="{volume_h:.2f}" fill="{color}" opacity="0.32"/>'
            )
        parts.append(
            f'<line x1="0" y1="{volume_top + VOLUME_H:.2f}" x2="{plot_w:.2f}" '
            f'y2="{volume_top + VOLUME_H:.2f}" stroke="{BORDER}" stroke-width="1"/>'
        )

    wicks: dict[str, list[str]] = {UP: [], DOWN: [], FLAT: []}
    for index, bar in enumerate(bars):
        x = x_of(index)
        color = UP if bar.close > bar.open else DOWN if bar.close < bar.open else FLAT
        wicks[color].append(f"M{x:.2f},{y_of(bar.high):.2f} L{x:.2f},{y_of(bar.low):.2f}")
        top, bottom = sorted((y_of(bar.open), y_of(bar.close)))
        parts.append(
            f'<rect x="{x - bar_w / 2:.2f}" y="{top:.2f}" width="{bar_w:.2f}" '
            f'height="{max(bottom - top, 0.9):.2f}" fill="{color}" opacity="0.90"/>'
        )
    for color, paths in wicks.items():
        if paths:
            parts.append(
                f'<path d="{" ".join(paths)}" fill="none" stroke="{color}" stroke-width="0.9" opacity="0.85"/>'
            )

    closes: list[float | None] = [bar.close if isfinite(bar.close) else None for bar in bars]
    xs = [x_of(index) for index in range(count)]
    for period, color in ((5, TEXT_SOFT), (20, PINK)):
        values = [y_of(value) if value is not None else None for value in _moving_average(closes, period)]
        path = _polyline(xs, values)
        if path:
            parts.append(f'<path d="{path}" fill="none" stroke="{color}" stroke-width="1.2" opacity="0.85"/>')

    top_limit = TOP_PAD + MARK_SIZE * 2
    bottom_limit = price_bottom - MARK_SIZE * 2
    boxes: list[_Box] = []
    for mark in place_marks(bars, trades):
        x = x_of(mark.index)
        bar = bars[mark.index]
        buy = mark.side == "buy"
        color = UP if buy else DOWN
        hollow = mark.action in ("建仓", "清仓")
        size = BIG_MARK_SIZE if hollow else MARK_SIZE
        if buy:
            tip_y = min(y_of(bar.low) + MARK_GAP + size, bottom_limit)
            base_y = tip_y + size * 1.8
            anchor_y = base_y
        else:
            tip_y = max(y_of(bar.high) - MARK_GAP - size, top_limit)
            base_y = tip_y - size * 1.8
            anchor_y = base_y
        parts.append(
            f'<path d="M{x - size:.2f},{base_y:.2f} L{x + size:.2f},{base_y:.2f} L{x:.2f},{tip_y:.2f} Z" '
            f'fill="{PAGE if hollow else color}" stroke="{color}" stroke-width="{1.7 if hollow else 0.6}"/>'
        )
        detail = f"{_price_text(mark.price)} × {mark.qty:,}股"
        if mark.count > 1:
            detail += f" · {mark.count}笔"
        boxes.append(
            _Box(
                anchor_x=x,
                anchor_y=anchor_y,
                lines=((f"{mark.action} {mark.at}", color), (detail, TEXT_SOFT)),
                color=color,
                above=not buy,
            )
        )

    for box in _place_boxes(boxes, right=plot_w, bottom=price_bottom):
        attach_x = max(box.x, min(box.x + box.width, box.anchor_x))
        attach_y = max(box.y, min(box.y + box.height, box.anchor_y))
        parts.append(
            f'<line x1="{box.anchor_x:.2f}" y1="{box.anchor_y:.2f}" x2="{attach_x:.2f}" y2="{attach_y:.2f}" '
            f'stroke="{box.color}" stroke-dasharray="3 3" stroke-width="1" opacity="0.65"/>'
        )
        parts.append(
            f'<rect x="{box.x:.2f}" y="{box.y:.2f}" width="{box.width:.2f}" height="{box.height:.2f}" '
            f'rx="4" fill="{PAGE}" stroke="{box.color}" stroke-opacity="0.55" stroke-width="1"/>'
        )
        for row, (text, color) in enumerate(box.lines):
            text_y = box.y + BOX_PAD_Y + BOX_LINE_H * row + BOX_LINE_H * 0.78
            weight = 700 if row == 0 else 500
            parts.append(
                f'<text x="{box.x + BOX_PAD_X:.2f}" y="{text_y:.2f}" fill="{color}" '
                f'font-size="{BOX_FONT:.1f}" font-weight="{weight}">{text}</text>'
            )

    first_day = bars[0].ts
    same_year = first_day.year == bars[-1].ts.year
    fmt = "%m-%d" if same_year else "%Y-%m-%d"
    for index in sample_indices(count, 7):
        x = x_of(index)
        anchor = "start" if index == 0 else "end" if index == count - 1 else "middle"
        parts.append(
            f'<text x="{x:.2f}" y="{height - 6:.2f}" fill="{MUTED}" text-anchor="{anchor}" '
            f'font-size="12">{bars[index].ts.strftime(fmt)}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)
