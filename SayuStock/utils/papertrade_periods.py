"""持仓区间回放与汇总统计：成交流水按交易口径切段（仅标准库，供无 Core 环境单测）。"""

from __future__ import annotations

from typing import Protocol
from datetime import datetime
from dataclasses import dataclass
from collections.abc import Mapping, Sequence


class TradeFill(Protocol):
    @property
    def side(self) -> str: ...

    @property
    def price(self) -> float: ...

    @property
    def qty(self) -> int: ...

    @property
    def amount(self) -> float: ...

    @property
    def fee(self) -> float: ...

    @property
    def realized_pnl(self) -> float: ...

    @property
    def executed_at(self) -> datetime: ...

    @property
    def stock_code(self) -> str: ...

    @property
    def stock_name(self) -> str: ...


@dataclass(frozen=True, slots=True)
class HoldingPeriod:
    opened_at: datetime
    closed_at: datetime | None
    entry_price: float
    exit_price: float | None
    buys: int
    sells: int
    cost: float
    pnl: float | None

    @property
    def move_pct(self) -> float | None:
        if self.exit_price is None or self.entry_price <= 0:
            return None
        return (self.exit_price - self.entry_price) / self.entry_price * 100.0

    @property
    def return_pct(self) -> float | None:
        if self.pnl is None or self.cost <= 0:
            return None
        return self.pnl / self.cost * 100.0


@dataclass(slots=True)
class _PeriodAcc:
    opened_at: datetime
    entry_price: float
    buys: int = 0
    sells: int = 0
    cost: float = 0.0
    realized: float = 0.0


def holding_periods(
    fills: Sequence[TradeFill], *, mark_price: float | None, open_avg_cost: float
) -> list[HoldingPeriod]:
    """把按时间升序的成交流水回放成持仓区间段；无开着段时的卖出视为脏数据跳过。"""
    periods: list[HoldingPeriod] = []
    acc: _PeriodAcc | None = None
    qty = 0
    for fill in fills:
        if fill.side == "buy":
            if qty <= 0 or acc is None:
                acc = _PeriodAcc(opened_at=fill.executed_at, entry_price=float(fill.price))
            acc.buys += 1
            acc.cost += float(fill.amount) + float(fill.fee)
            qty += int(fill.qty)
        else:
            if acc is None or qty <= 0:
                continue
            acc.sells += 1
            acc.realized += float(fill.realized_pnl)
            qty -= int(fill.qty)
            if qty <= 0:
                periods.append(
                    HoldingPeriod(
                        opened_at=acc.opened_at,
                        closed_at=fill.executed_at,
                        entry_price=acc.entry_price,
                        exit_price=float(fill.price),
                        buys=acc.buys,
                        sells=acc.sells,
                        cost=acc.cost,
                        pnl=acc.realized,
                    )
                )
                acc = None
                qty = 0
    if acc is not None and qty > 0:
        open_pnl = acc.realized + (mark_price - open_avg_cost) * qty if mark_price is not None else None
        periods.append(
            HoldingPeriod(
                opened_at=acc.opened_at,
                closed_at=None,
                entry_price=acc.entry_price,
                exit_price=mark_price,
                buys=acc.buys,
                sells=acc.sells,
                cost=acc.cost,
                pnl=open_pnl,
            )
        )
    return periods


@dataclass(frozen=True, slots=True)
class SegmentStats:
    """一组持仓区间的汇总：已清仓段的胜率、盈亏比与平均持有天数。"""

    closed: int
    open_count: int
    wins: int
    win_rate_pct: float | None
    profit_factor: float | None
    avg_days: float | None


def segment_stats(periods: Sequence[HoldingPeriod]) -> SegmentStats:
    """已清仓且盈亏可算的段参与统计；盈亏比 = 盈利段总额 ÷ 亏损段总额绝对值。"""
    closed = [item for item in periods if item.closed_at is not None and item.pnl is not None]
    wins = sum(1 for item in closed if item.pnl is not None and item.pnl > 0)
    win_gain = sum(item.pnl for item in closed if item.pnl is not None and item.pnl > 0)
    loss = sum(item.pnl for item in closed if item.pnl is not None and item.pnl < 0)
    factor = win_gain / abs(loss) if loss < 0 else None
    spans = [item.closed_at - item.opened_at for item in closed if item.closed_at is not None]
    days = [span.total_seconds() / 86400.0 for span in spans]
    return SegmentStats(
        closed=len(closed),
        open_count=len(periods) - len(closed),
        wins=wins,
        win_rate_pct=wins / len(closed) * 100.0 if closed else None,
        profit_factor=factor,
        avg_days=sum(days) / len(days) if days else None,
    )


def monthly_realized(fills: Sequence[TradeFill]) -> list[tuple[str, float]]:
    """按月聚合已实现盈亏（仅卖出笔），返回 ``("YYYY-MM", pnl)`` 升序。"""
    months: dict[str, float] = {}
    for fill in fills:
        if fill.side != "sell":
            continue
        key = fill.executed_at.strftime("%Y-%m")
        months[key] = months.get(key, 0.0) + float(fill.realized_pnl)
    return sorted(months.items())


@dataclass(frozen=True, slots=True)
class Drawdown:
    """最大回撤：深度为负的百分比，peak/trough 为序列下标。"""

    depth_pct: float
    peak_index: int
    trough_index: int


def max_drawdown(values: Sequence[float]) -> Drawdown | None:
    """回撤 = 谷值相对其**之前**峰值的跌幅；少于 2 个有效点时返回 None。"""
    finite = [index for index, value in enumerate(values) if value > 0]
    if len(finite) < 2:
        return None
    peak_index = finite[0]
    best: Drawdown | None = None
    for index in finite:
        if values[index] > values[peak_index]:
            peak_index = index
            continue
        depth = (values[index] / values[peak_index] - 1.0) * 100.0
        if depth < 0 and (best is None or depth < best.depth_pct):
            best = Drawdown(depth, peak_index, index)
    return best


@dataclass(frozen=True, slots=True)
class StockSummary:
    """单只票跨段汇总；pnl = 已实现 + 开着段浮盈（无 mark 的段按 0 计并置 has_unpriced）。"""

    code: str
    name: str
    segments: tuple[HoldingPeriod, ...]
    buys: int
    sells: int
    cost: float
    realized: float
    pnl: float
    open_qty: int
    has_unpriced: bool

    @property
    def closed_wins(self) -> int:
        return sum(1 for item in self.segments if item.closed_at is not None and item.pnl is not None and item.pnl > 0)

    @property
    def closed_count(self) -> int:
        return sum(1 for item in self.segments if item.closed_at is not None)

    @property
    def return_pct(self) -> float | None:
        if self.cost <= 0:
            return None
        return self.pnl / self.cost * 100.0


def stock_summaries(fills: Sequence[TradeFill], *, marks: Mapping[str, tuple[float, float]]) -> list[StockSummary]:
    """按 stock_code 分组逐票回放。marks: code → (现价, 持仓均价)，仅仍持仓的票需要。"""
    grouped: dict[str, list[TradeFill]] = {}
    order: list[str] = []
    for fill in fills:
        code = str(fill.stock_code)
        if code not in grouped:
            grouped[code] = []
            order.append(code)
        grouped[code].append(fill)
    out: list[StockSummary] = []
    for code in order:
        rows = grouped[code]
        mark_price, open_avg_cost = marks.get(code, (0.0, 0.0))
        mark: float | None = mark_price if mark_price > 0 else None
        segments = holding_periods(rows, mark_price=mark, open_avg_cost=open_avg_cost)
        realized = sum(float(row.realized_pnl) for row in rows if row.side == "sell")
        pnl = sum(item.pnl or 0.0 for item in segments)
        open_qty = sum(int(row.qty) if row.side == "buy" else -int(row.qty) for row in rows)
        name = rows[-1].stock_name or code
        out.append(
            StockSummary(
                code=code,
                name=name,
                segments=tuple(segments),
                buys=sum(1 for row in rows if row.side == "buy"),
                sells=sum(1 for row in rows if row.side == "sell"),
                cost=sum(item.cost for item in segments),
                realized=realized,
                pnl=pnl,
                open_qty=max(open_qty, 0),
                has_unpriced=any(item.pnl is None for item in segments),
            )
        )
    return out
