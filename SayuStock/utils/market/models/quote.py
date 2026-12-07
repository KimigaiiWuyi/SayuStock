"""现货/盘口行情。"""

from __future__ import annotations

from typing import Literal
from datetime import datetime
from dataclasses import dataclass

from .symbol import SymbolRef

ExtSession = Literal["夜盘", "盘前", "盘后"]


@dataclass(frozen=True, slots=True)
class Quote:
    """语义化盘口；change_pct 为百分比数值（1.23 表示 +1.23%）。"""

    symbol: SymbolRef
    price: float
    open: float | None
    high: float | None
    low: float | None
    prev_close: float | None
    change_pct: float | None
    change_amount: float | None
    volume: float | None
    amount: float | None
    turnover_rate: float | None
    pe: float | None
    pb: float | None
    market_cap: float | None
    float_market_cap: float | None
    industry: str | None
    limit_up: float | None
    limit_down: float | None
    as_of: datetime | None
    # sourceBy：命中数据源 id。渲染层用它画图角，已有值不覆盖。
    provider: str | None = None
    # 美股延展时段（夜盘 / 盘前 / 盘后）报价；常规盘或无延展数据时均为 None
    ext_session: ExtSession | None = None
    ext_price: float | None = None
    ext_change_pct: float | None = None
    ext_change_amount: float | None = None
