"""各市场休市日（不含周末）。按当地日历、按年份即时生成，不必每年手改。

优先用 ``holidays`` 库（A 股含国务院调休、美股用 NYSE 日历）。
未安装时仅保留外汇元旦/圣诞的固定月日判断。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from functools import lru_cache
from collections.abc import Iterable

from .time_range import Market

_BJT = ZoneInfo("Asia/Shanghai")
_NY = ZoneInfo("America/New_York")
_LON = ZoneInfo("Europe/London")
_TKY = ZoneInfo("Asia/Tokyo")
_SEL = ZoneInfo("Asia/Seoul")

try:
    import holidays as _holidays  # pyright: ignore[reportMissingImports]
except ImportError:  # pragma: no cover
    _holidays = None

_MARKET_CAL: dict[Market, str] = {
    Market.A_SHARE: "CN",
    Market.BOND: "CN",
    Market.CN_FUTURE_DAY: "CN",
    Market.CN_FUTURE_NIGHT: "CN",
    Market.TLM: "CN",
    Market.SPOT: "CN",
    Market.HK_STOCK: "HK",
    Market.US_STOCK: "US",
    Market.US_INDEX: "US",
    Market.US_FUTURE: "US",
    Market.US_BOND: "US_FED",
    Market.COMMODITY: "US",
    Market.COMMODITY_SPOT: "US",
    Market.CA_INDEX: "US",
    Market.LATAM_INDEX: "US",
    Market.JP_INDEX: "JP",
    Market.KR_INDEX: "KR",
    Market.KR_STOCK: "KR",
    Market.EU_INDEX: "EU",
    Market.FX: "FX",
}


def _as_bjt(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=_BJT)
    return now.astimezone(_BJT)


def holiday_local_date(market: Market, now_bjt: datetime) -> date:
    aware = _as_bjt(now_bjt)
    if market in {
        Market.US_STOCK,
        Market.US_INDEX,
        Market.US_FUTURE,
        Market.US_BOND,
        Market.COMMODITY,
        Market.COMMODITY_SPOT,
        Market.CA_INDEX,
        Market.LATAM_INDEX,
        Market.FX,
    }:
        return aware.astimezone(_NY).date()
    if market == Market.EU_INDEX:
        return aware.astimezone(_LON).date()
    if market == Market.JP_INDEX:
        return aware.astimezone(_TKY).date()
    if market in {Market.KR_INDEX, Market.KR_STOCK}:
        return aware.astimezone(_SEL).date()
    return aware.date()


def _calendar_iso_dates(cal: object) -> frozenset[str]:
    if not isinstance(cal, Iterable):
        return frozenset()
    iso: list[str] = []
    for day in cal:
        if isinstance(day, datetime):
            iso.append(day.date().isoformat())
        elif isinstance(day, date):
            iso.append(day.isoformat())
    return frozenset(iso)


@lru_cache(maxsize=64)
def _holiday_dates(cal_id: str, year: int) -> frozenset[str]:
    if _holidays is None:
        return frozenset()
    if cal_id == "US":
        return _calendar_iso_dates(_holidays.NYSE(years=year))
    if cal_id == "US_FED":
        return _calendar_iso_dates(_holidays.country_holidays("US", years=year))
    if cal_id == "EU":
        gb = _holidays.country_holidays("GB", years=year)
        de = _holidays.country_holidays("DE", years=year)
        return _calendar_iso_dates(gb) | _calendar_iso_dates(de)
    return _calendar_iso_dates(_holidays.country_holidays(cal_id, years=year))


# 亚洲上午已开盘、美东仍是前一晚的近 24h 品种。BJT 日期可能才是美国交易日。
_OVERNIGHT_US = {
    Market.US_FUTURE,
    Market.US_BOND,
    Market.COMMODITY,
    Market.COMMODITY_SPOT,
    Market.FX,
}


def _date_is_holiday(market: Market, local: date) -> bool:
    if market == Market.FX:
        return (local.month, local.day) in {(1, 1), (12, 25)}
    if market not in _MARKET_CAL:
        return False
    return local.isoformat() in _holiday_dates(_MARKET_CAL[market], local.year)


def is_market_holiday(market: Market, now_bjt: datetime) -> bool:
    """该市场在 now 对应的当地日历日是否因节假日休市（不含周末）。"""
    if market in {Market.CRYPTO, Market.UNKNOWN}:
        return False
    local = holiday_local_date(market, now_bjt)
    if _date_is_holiday(market, local):
        return True
    if market in _OVERNIGHT_US:
        bjt_d = _as_bjt(now_bjt).date()
        if bjt_d != local and _date_is_holiday(market, bjt_d):
            return True
    return False


def us_extended_trade_day_et(ts_et: datetime, *, end_inclusive: bool = False) -> date:
    """美东时刻对应的 23/5 交易日；end_inclusive 时 20:00:00 仍归当日盘后。"""
    after_cut = (ts_et.hour, ts_et.minute, ts_et.second) > (20, 0, 0) if end_inclusive else ts_et.hour >= 20
    return ts_et.date() + timedelta(days=1) if after_cut else ts_et.date()


def us_extended_trade_day(now_bjt: datetime) -> date:
    """美股 23/5 交易日：美东 20:00 起归属次日交易日。"""
    return us_extended_trade_day_et(_as_bjt(now_bjt).astimezone(_NY))


def is_us_stock_trading_day(day: date) -> bool:
    """该美东日期是否为美股交易日（不含周末与 NYSE 节假日）。"""
    return day.weekday() < 5 and not _date_is_holiday(Market.US_STOCK, day)
