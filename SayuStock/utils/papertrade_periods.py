"""持仓区间回放：把成交流水按交易口径切成建仓→清仓段（仅标准库，供无 Core 环境单测）。"""

from __future__ import annotations

from typing import Protocol
from datetime import datetime
from dataclasses import dataclass
from collections.abc import Sequence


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
