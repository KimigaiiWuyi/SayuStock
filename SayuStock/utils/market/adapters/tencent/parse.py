"""腾讯原始响应 → 领域模型（供应商字段仅本文件解析）。"""

from __future__ import annotations

from math import isfinite
from typing import Any, Mapping, Sequence
from datetime import datetime

from .._base import BJ_CODE_PREFIXES
from .client import PROVIDER
from ...enums import AssetClass, KlinePeriod
from ...errors import MarketError, empty_error, parse_error
from ...models import Bar, Quote, SymbolRef, KlineSeries, IntradayPoint, IntradaySeries

# 东财 100.* 美股指数 → 腾讯符号（注意东财 NDX 实为纳斯达克综合，对应 .IXIC）
_US_INDEX_SYMBOLS: dict[str, str] = {
    "SPX": "usINX",
    "DJIA": "usDJI",
    "NDX": "usIXIC",
}

# 全天候里东财 secid 与腾讯符号不同名，且只有盘口。2026-10-09 实采。
# 122.XAU 是伦敦金 hf_XAU，不是 COMEX hf_GC，也不是沪金99。
_TENCENT_QUOTE_ONLY: dict[str, str] = {
    "100.HSI": "hkHSI",
    "122.XAU": "hf_XAU",
    "122.XAG": "hf_XAG",
    "102.CL00Y": "hf_CL",
    "109.LCPT": "hf_CAD",
    "119.USDJPY": "fxUSDJPY",
    "119.USDCHF": "fxUSDCHF",
}


def tencent_quote_only(secid: str) -> bool:
    """该 secid 在腾讯只有盘口。"""
    return secid in _TENCENT_QUOTE_ONLY


def is_tencent_hk_stock(qt_sym: str) -> bool:
    """港股个股/ETF（hk + 纯数字代码），区别于港股指数 hkHSI。"""
    return qt_sym.startswith("hk") and qt_sym[2:].isdigit()


def tencent_symbol_from_secid(secid: str) -> str | None:
    """东财 secid → 腾讯符号：1.600519→sh600519，0.920000→bj920000，116.03900→hk03900。

    北交所 secid 与深市同为 ``0.`` 前缀，但腾讯行情用 ``bj`` 符号
    （``sz920000`` 返回空值）；不区分会把北交所股票误报成「不存在」。
    """
    if secid in _TENCENT_QUOTE_ONLY:
        return _TENCENT_QUOTE_ONLY[secid]
    if "." not in secid:
        return None
    prefix, code = secid.split(".", 1)
    if prefix == "1":
        return f"sh{code}"
    # 东财 2. 是中证指数市场。2026-10-09 腾讯 qt 与检索都没有 932000。
    if prefix == "2":
        return None
    if prefix == "0":
        return f"bj{code}" if code.startswith(BJ_CODE_PREFIXES) else f"sz{code}"
    if prefix == "116" and code.isdigit():
        return f"hk{code}"
    if prefix in ("105", "106", "107", "153"):
        # 美股纳斯达克/纽交所/美交所/粉单；腾讯仅盘口可用（K线/分时无数据）
        return f"us{code}"
    if prefix == "100":
        # 美股指数：盘口可用，代码与东财不同名（SPX→INX、DJIA→DJI、NDX→IXIC）
        return _US_INDEX_SYMBOLS.get(code.upper())
    return None


def _f(parts: Sequence[str], idx: int) -> float | None:
    if idx >= len(parts):
        return None
    raw = parts[idx].strip()
    if not raw or raw == "-":
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _a_share_volume_scale(code: str, *, tencent_symbol: str = "") -> float:
    """科创板 688 与港股个股腾讯成交量单位均为股，主板/ETF/指数为手。"""
    if is_tencent_hk_stock(tencent_symbol) or code.startswith("688"):
        return 1.0
    return 100.0


def parse_qt_line(
    line: str,
    *,
    symbol: SymbolRef,
    require_price: bool = False,
    check_code: bool = False,
) -> Quote | MarketError:
    """qt.gtimg.cn ~ 分隔行 → Quote。

    列序（~ 分隔）：1 名称, 2 代码, 3 现价, 4 昨收, 5 今开, 30 时间,
    31 涨跌, 32 涨跌%, 33 最高, 34 最低, 36 量(手/688 为股), 37 额(万), 38 换手%,
    39 PE, 44 流通市值(亿), 45 总市值(亿), 46 PB, 47 涨停, 48 跌停。
    """
    parts = line.split("~")
    if len(parts) < 38:
        return parse_error("腾讯盘口字段不足", provider=PROVIDER)
    if (require_price or check_code) and parts[2].strip() != symbol.code:
        return parse_error("腾讯盘口代码与请求不一致", provider=PROVIDER)
    name = parts[1].strip() or symbol.name
    price = _f(parts, 3)
    prev_close = _f(parts, 4)
    open_px = _f(parts, 5)
    if require_price and (price is None or not isfinite(price) or price <= 0):
        return empty_error("腾讯盘口缺少有效现价", provider=PROVIDER)
    if price is None or price == 0.0:
        price = prev_close or open_px
    if price is None:
        return parse_error("腾讯盘口缺少现价", provider=PROVIDER)
    if price <= 0:
        # 转板/退市代码可能返回全零占位行：按空数据报错，让优先级链顺延而非
        # 用一个 0 价 Quote 阻断后续数据源。
        return empty_error("腾讯盘口无有效报价（疑似转板/退市占位）", provider=PROVIDER)
    as_of = None
    raw_ts = parts[30].strip() if len(parts) > 30 else ""
    if len(raw_ts) >= 14 and raw_ts[:14].isdigit():
        try:
            as_of = datetime.strptime(raw_ts[:14], "%Y%m%d%H%M%S")
        except ValueError:
            as_of = None
    volume_raw = _f(parts, 36)
    amount_wan = _f(parts, 37)
    float_cap_yi = _f(parts, 44)
    total_cap_yi = _f(parts, 45)
    return Quote(
        symbol=SymbolRef(
            code=symbol.code,
            name=name,
            asset_class=symbol.asset_class,
            exchange=symbol.exchange,
            provider_symbol=symbol.provider_symbol,
            sec_type=symbol.sec_type,
        ),
        price=price,
        open=open_px,
        high=_f(parts, 33),
        low=_f(parts, 34),
        prev_close=prev_close,
        change_pct=_f(parts, 32),
        change_amount=_f(parts, 31),
        volume=volume_raw * _a_share_volume_scale(symbol.code) if volume_raw is not None else None,
        amount=amount_wan * 10000.0 if amount_wan is not None else None,
        turnover_rate=_f(parts, 38),
        pe=_f(parts, 39),
        pb=_f(parts, 46),
        market_cap=total_cap_yi * 100000000.0 if total_cap_yi is not None else None,
        float_market_cap=float_cap_yi * 100000000.0 if float_cap_yi is not None else None,
        industry=None,
        limit_up=_f(parts, 47),
        limit_down=_f(parts, 48),
        as_of=as_of,
    )


def parse_qt_line_us(line: str, *, symbol: SymbolRef) -> Quote | MarketError:
    """qt.gtimg.cn 美股 ~ 分隔行 → Quote。

    与 A 股同源的核心列序一致：1 名称, 2 代码.后缀, 3 现价, 4 昨收, 5 今开,
    30 时间(美东 "YYYY-MM-DD HH:MM:SS"), 31 涨跌, 32 涨跌%, 33 最高, 34 最低,
    35 币种, 36 量(股), 37 额(币种元)。差异：38 换手%, 39 PE, 43 PB,
    44/45 流通/总市值(亿), 46 英文名；美股无涨跌停。量额单位与东财美股口径
    一致（股/元），不做手/万换算。
    """
    parts = line.split("~")
    if len(parts) < 38:
        return parse_error("腾讯美股盘口字段不足", provider=PROVIDER)
    name = parts[1].strip() or symbol.name
    price = _f(parts, 3)
    prev_close = _f(parts, 4)
    open_px = _f(parts, 5)
    if price is None or price == 0.0:
        price = prev_close or open_px
    if price is None:
        return parse_error("腾讯美股盘口缺少现价", provider=PROVIDER)
    float_cap_yi = _f(parts, 44)
    total_cap_yi = _f(parts, 45)
    return Quote(
        symbol=SymbolRef(
            code=symbol.code,
            name=name,
            asset_class=symbol.asset_class,
            exchange=symbol.exchange,
            provider_symbol=symbol.provider_symbol,
            sec_type=symbol.sec_type,
        ),
        price=price,
        open=open_px,
        high=_f(parts, 33),
        low=_f(parts, 34),
        prev_close=prev_close,
        change_pct=_f(parts, 32),
        change_amount=_f(parts, 31),
        volume=_f(parts, 36),
        amount=_f(parts, 37),
        turnover_rate=_f(parts, 38),
        pe=_f(parts, 39),
        pb=_f(parts, 43),
        market_cap=total_cap_yi * 100000000.0 if total_cap_yi is not None else None,
        float_market_cap=float_cap_yi * 100000000.0 if float_cap_yi is not None else None,
        industry=None,
        limit_up=None,
        limit_down=None,
        # 东财主源美股 Quote 也不带 as_of；腾讯美股时间戳为美东时间，保持一致置空
        as_of=None,
    )


def _quote_plain(
    symbol: SymbolRef,
    *,
    name: str,
    price: float,
    open_px: float | None,
    high: float | None,
    low: float | None,
    prev_close: float | None,
    change_pct: float | None,
    change_amount: float | None,
    as_of: datetime | None,
) -> Quote:
    if change_pct is None and prev_close:
        change_amount = price - prev_close
        change_pct = round(change_amount / prev_close * 100, 3)
    return Quote(
        symbol=SymbolRef(
            code=symbol.code,
            name=name,
            asset_class=symbol.asset_class,
            exchange=symbol.exchange,
            provider_symbol=symbol.provider_symbol,
            sec_type=symbol.sec_type,
        ),
        price=price,
        open=open_px,
        high=high,
        low=low,
        prev_close=prev_close,
        change_pct=change_pct,
        change_amount=change_amount,
        volume=None,
        amount=None,
        turnover_rate=None,
        pe=None,
        pb=None,
        market_cap=None,
        float_market_cap=None,
        industry=None,
        limit_up=None,
        limit_down=None,
        as_of=as_of,
    )


def parse_qt_line_hf(line: str, *, symbol: SymbolRef) -> Quote | MarketError:
    """外盘 hf_ 逗号行。2026-10-09 与新浪 hf_XAU 同列。

    0 现价, 4 最高, 5 最低, 6 时间, 7 昨收, 8 今开, 12 日期, 13 名称。
    """
    parts = line.split(",")
    if len(parts) < 14:
        return parse_error("腾讯外盘盘口字段不足", provider=PROVIDER)
    price = _f(parts, 0)
    prev_close = _f(parts, 7)
    open_px = _f(parts, 8)
    if price is None or price <= 0:
        price = prev_close or open_px
    if price is None or price <= 0:
        return empty_error("腾讯外盘盘口无有效报价", provider=PROVIDER)
    as_of = None
    date_raw = parts[12].strip() if len(parts) > 12 else ""
    time_raw = parts[6].strip()
    if date_raw and time_raw:
        if len(time_raw) == 5:
            time_raw = f"{time_raw}:00"
        try:
            as_of = datetime.strptime(f"{date_raw} {time_raw}", "%Y-%m-%d %H:%M:%S")
        except ValueError:
            as_of = None
    name = parts[13].strip() or symbol.name
    return _quote_plain(
        symbol,
        name=name,
        price=price,
        open_px=open_px,
        high=_f(parts, 4),
        low=_f(parts, 5),
        prev_close=prev_close,
        change_pct=None,
        change_amount=None,
        as_of=as_of,
    )


def parse_qt_line_hk_stock(line: str, *, symbol: SymbolRef) -> Quote | MarketError:
    """港股个股/ETF ~ 行（实采 hk03900/hk00700/hk00100 与东财交叉核验）。

    列序：1 名称, 3 现价, 4 昨收, 5 今开, 30 时间(YYYY/MM/DD HH:MM:SS),
    31 涨跌, 32 涨跌%, 33 高, 34 低, 36 量(股), 37 额(港元),
    44 流通市值(亿港元), 45 总市值(亿港元), 57 PE(TTM), 58 PB, 59 换手%。
    """
    parts = line.split("~")
    if len(parts) < 38:
        return parse_error("腾讯港股盘口字段不足", provider=PROVIDER)
    name = parts[1].strip() or symbol.name
    price = _f(parts, 3)
    prev_close = _f(parts, 4)
    open_px = _f(parts, 5)
    if price is None or price == 0.0:
        price = prev_close or open_px
    if price is None:
        return parse_error("腾讯港股盘口缺少现价", provider=PROVIDER)
    if price <= 0:
        return empty_error("腾讯港股盘口无有效报价", provider=PROVIDER)
    as_of = None
    raw_ts = parts[30].strip() if len(parts) > 30 else ""
    if raw_ts:
        try:
            as_of = datetime.strptime(raw_ts, "%Y/%m/%d %H:%M:%S")
        except ValueError:
            as_of = None
    float_cap_yi = _f(parts, 44)
    total_cap_yi = _f(parts, 45)
    pe = _f(parts, 57)
    if pe is None:
        pe = _f(parts, 39)
    return Quote(
        symbol=SymbolRef(
            code=symbol.code,
            name=name,
            asset_class=symbol.asset_class,
            exchange=symbol.exchange,
            provider_symbol=symbol.provider_symbol,
            sec_type=symbol.sec_type,
        ),
        price=price,
        open=open_px,
        high=_f(parts, 33),
        low=_f(parts, 34),
        prev_close=prev_close,
        change_pct=_f(parts, 32),
        change_amount=_f(parts, 31),
        volume=_f(parts, 36),
        amount=_f(parts, 37),
        turnover_rate=_f(parts, 59),
        pe=pe,
        pb=_f(parts, 58),
        market_cap=total_cap_yi * 100000000.0 if total_cap_yi is not None else None,
        float_market_cap=float_cap_yi * 100000000.0 if float_cap_yi is not None else None,
        industry=None,
        limit_up=None,
        limit_down=None,
        as_of=as_of,
    )


def parse_qt_line_hk(line: str, *, symbol: SymbolRef) -> Quote | MarketError:
    """港股指数 ~ 行。2026-10-09 hkHSI。价位列与 A 股相同，量额不是手/万。"""
    parts = line.split("~")
    if len(parts) < 35:
        return parse_error("腾讯港股指数盘口字段不足", provider=PROVIDER)
    price = _f(parts, 3)
    prev_close = _f(parts, 4)
    open_px = _f(parts, 5)
    if price is None or price <= 0:
        price = prev_close or open_px
    if price is None or price <= 0:
        return empty_error("腾讯港股指数盘口无有效报价", provider=PROVIDER)
    as_of = None
    raw_ts = parts[30].strip() if len(parts) > 30 else ""
    if raw_ts:
        try:
            as_of = datetime.strptime(raw_ts, "%Y/%m/%d %H:%M:%S")
        except ValueError:
            as_of = None
    return _quote_plain(
        symbol,
        name=parts[1].strip() or symbol.name,
        price=price,
        open_px=open_px,
        high=_f(parts, 33),
        low=_f(parts, 34),
        prev_close=prev_close,
        change_pct=_f(parts, 32),
        change_amount=_f(parts, 31),
        as_of=as_of,
    )


def parse_qt_line_fx(line: str, *, symbol: SymbolRef) -> Quote | MarketError:
    """外汇 ~ 行。2026-10-09 fxUSDJPY / fxUSDCHF。

    1 名称, 3 现价, 5 时间, 6 昨收, 7 今开, 8 高, 9 低, 12 涨跌, 13 涨跌%。
    """
    parts = line.split("~")
    if len(parts) < 14:
        return parse_error("腾讯外汇盘口字段不足", provider=PROVIDER)
    price = _f(parts, 3)
    prev_close = _f(parts, 6)
    open_px = _f(parts, 7)
    if price is None or price <= 0:
        price = prev_close or open_px
    if price is None or price <= 0:
        return empty_error("腾讯外汇盘口无有效报价", provider=PROVIDER)
    as_of = None
    raw_ts = parts[5].strip()
    if len(raw_ts) >= 14 and raw_ts[:14].isdigit():
        try:
            as_of = datetime.strptime(raw_ts[:14], "%Y%m%d%H%M%S")
        except ValueError:
            as_of = None
    return _quote_plain(
        symbol,
        name=parts[1].strip() or symbol.name,
        price=price,
        open_px=open_px,
        high=_f(parts, 8),
        low=_f(parts, 9),
        prev_close=prev_close,
        change_pct=_f(parts, 13),
        change_amount=_f(parts, 12),
        as_of=as_of,
    )


def _parse_bar_ts(raw: str) -> datetime | None:
    text = raw.strip()
    for fmt in ("%Y%m%d%H%M", "%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    if " " in text:
        try:
            return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    return None


def _opt_row_float(row: Sequence[Any], idx: int) -> float | None:
    if idx >= len(row):
        return None
    raw = row[idx]
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    return val if isfinite(val) else None


def _bars_from_rows(
    rows: Sequence[Any],
    *,
    vol_scale: float = 100.0,
    hk_extras: bool = False,
) -> list[Bar]:
    """腾讯 K 行 [时间,开,收,高,低,量(手/688·港股为股),...] → Bar。注意列序为开、收、高、低。"""
    bars: list[Bar] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        ts = _parse_bar_ts(str(row[0]))
        if ts is None:
            continue
        try:
            open_px = float(row[1])
            close = float(row[2])
            high = float(row[3])
            low = float(row[4])
            volume_raw = float(row[5])
        except (TypeError, ValueError):
            continue
        # hkfqkline 扩展列：[7]=换手%，[8]=成交额(万港元)
        turnover_rate = _opt_row_float(row, 7) if hk_extras else None
        amount_wan = _opt_row_float(row, 8) if hk_extras else None
        bars.append(
            Bar(
                ts=ts,
                open=open_px,
                high=high,
                low=low,
                close=close,
                volume=volume_raw * vol_scale,
                amount=amount_wan * 10000.0 if amount_wan is not None else None,
                amplitude=None,
                change_pct=None,
                change_amount=None,
                turnover_rate=turnover_rate,
            )
        )
    return bars


def _payload_rows(payload: object, symbol_key: str, unit: str) -> list[Any] | MarketError:
    """取 data.<sym>.qfq<unit>（个股，前复权）或 data.<sym>.<unit>（指数）。"""
    if not isinstance(payload, Mapping):
        return parse_error("腾讯K线 payload 非对象", provider=PROVIDER)
    data = payload.get("data")
    if not isinstance(data, Mapping) or symbol_key not in data:
        return empty_error("腾讯K线 data 为空", provider=PROVIDER)
    node = data[symbol_key]
    if not isinstance(node, Mapping):
        return parse_error("腾讯K线节点非对象", provider=PROVIDER)
    for key in (f"qfq{unit}", unit):
        rows = node.get(key)
        if isinstance(rows, list) and rows:
            return rows
    return empty_error(f"腾讯K线缺少 {unit} 行", provider=PROVIDER)


def parse_kline_payload(
    payload: object,
    *,
    symbol: SymbolRef,
    tencent_symbol: str,
    period: KlinePeriod,
    unit: str,
    adjusted: bool,
) -> KlineSeries | MarketError:
    rows = _payload_rows(payload, tencent_symbol, unit)
    if isinstance(rows, MarketError):
        return rows
    bars = _bars_from_rows(
        rows,
        vol_scale=_a_share_volume_scale(symbol.code, tencent_symbol=tencent_symbol),
        hk_extras=is_tencent_hk_stock(tencent_symbol),
    )
    if not bars:
        return empty_error("腾讯K线解析后为空", provider=PROVIDER)
    return KlineSeries(symbol=symbol, period=period, bars=tuple(bars), adjusted=adjusted)


def _quote_from_intraday(
    symbol: SymbolRef,
    points: Sequence[IntradayPoint],
    ref_close: float | None,
) -> Quote:
    """报价接口失败时，用最后一节分时填页眉，避免今日涨跌和成交额显示成 0。"""
    last_day = points[-1].ts.date()
    day_pts = [p for p in points if p.ts.date() == last_day]
    earlier = [p for p in points if p.ts.date() < last_day]
    if earlier:
        base = earlier[-1].price
    elif ref_close is not None and ref_close > 0:
        base = ref_close
    else:
        base = day_pts[0].open
    last = day_pts[-1]
    change_pct = round((last.price - base) / base * 100, 3) if base else None
    change_amount = last.price - base if base else None
    raw_amounts = [p.amount for p in day_pts]
    # 分钟线经常没有成交额，全 0 不能写成「成交额 0」
    amount = sum(raw_amounts) if any(value > 0 for value in raw_amounts) else None
    return Quote(
        symbol=symbol,
        price=last.price,
        open=day_pts[0].open,
        high=max(p.high for p in day_pts),
        low=min(p.low for p in day_pts),
        prev_close=base,
        change_pct=change_pct,
        change_amount=change_amount,
        volume=sum(p.volume for p in day_pts),
        amount=amount,
        turnover_rate=None,
        pe=None,
        pb=None,
        market_cap=None,
        float_market_cap=None,
        industry=None,
        limit_up=None,
        limit_down=None,
        as_of=last.ts,
    )


def _minute_rows(payload: object, tencent_symbol: str) -> list[str] | MarketError:
    if not isinstance(payload, Mapping):
        return parse_error("腾讯分时 payload 非对象", provider=PROVIDER)
    data = payload.get("data")
    if not isinstance(data, Mapping) or tencent_symbol not in data:
        return empty_error("腾讯分时 data 为空", provider=PROVIDER)
    node = data[tencent_symbol]
    if not isinstance(node, Mapping):
        return parse_error("腾讯分时节点非对象", provider=PROVIDER)
    inner = node.get("data")
    if not isinstance(inner, Mapping):
        return parse_error("腾讯分时缺少 data", provider=PROVIDER)
    rows = inner.get("data")
    if not isinstance(rows, list) or not rows:
        return empty_error("腾讯分时为空", provider=PROVIDER)
    return [r for r in rows if isinstance(r, str)]


def parse_minute_payload(
    payload: object,
    *,
    symbol: SymbolRef,
    tencent_symbol: str,
    quote: Quote | None,
    trade_date: str,
) -> IntradaySeries | MarketError:
    """分时 "HHMM price 累计量(手/688 为股) 累计额(元)" → IntradaySeries（分钟差分）。"""
    rows = _minute_rows(payload, tencent_symbol)
    if isinstance(rows, MarketError):
        return rows
    vol_scale = _a_share_volume_scale(symbol.code, tencent_symbol=tencent_symbol)
    points: list[IntradayPoint] = []
    open_px: float | None = None
    day_high: float | None = None
    day_low: float | None = None
    prev_cum_vol = 0.0
    prev_cum_amount = 0.0
    cum_vol = 0.0
    cum_amount = 0.0
    for row in rows:
        parts = row.split()
        if len(parts) < 4:
            continue
        hhmm = parts[0].strip()
        if len(hhmm) != 4 or not hhmm.isdigit():
            continue
        try:
            price = float(parts[1])
            cum_vol = float(parts[2]) * vol_scale
            cum_amount = float(parts[3])
        except ValueError:
            continue
        if price <= 0:
            continue
        try:
            ts = datetime.strptime(f"{trade_date} {hhmm[:2]}:{hhmm[2:]}", "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        minute_vol = max(0.0, cum_vol - prev_cum_vol)
        minute_amount = max(0.0, cum_amount - prev_cum_amount)
        prev_cum_vol, prev_cum_amount = cum_vol, cum_amount
        if open_px is None:
            open_px = price
        day_high = price if day_high is None else max(day_high, price)
        day_low = price if day_low is None else min(day_low, price)
        # 指数累计成交额/成交量算出来是全市场均价（约十几元），与指数点位不在同一量纲
        if symbol.asset_class == AssetClass.INDEX:
            avg_price = price
        else:
            avg_price = cum_amount / cum_vol if cum_vol > 0 else price
        points.append(
            IntradayPoint(
                ts=ts,
                price=price,
                open=open_px,
                high=day_high,
                low=day_low,
                volume=minute_vol,
                amount=minute_amount,
                avg_price=avg_price,
            )
        )
    if not points:
        return empty_error("腾讯分时解析后为空", provider=PROVIDER)
    return IntradaySeries(symbol=symbol, points=tuple(points), quote=quote, ndays=1)


def _fdays_entries(payload: object, tencent_symbol: str) -> list[Mapping[str, object]] | MarketError:
    if not isinstance(payload, Mapping):
        return parse_error("腾讯五日分时 payload 非对象", provider=PROVIDER)
    data = payload["data"] if "data" in payload else None
    if not isinstance(data, Mapping) or tencent_symbol not in data:
        return empty_error("腾讯五日分时 data 为空", provider=PROVIDER)
    node = data[tencent_symbol]
    if not isinstance(node, Mapping):
        return parse_error("腾讯五日分时节点非对象", provider=PROVIDER)
    raw_days = node["data"] if "data" in node else None
    if not isinstance(raw_days, list) or not raw_days:
        return empty_error("腾讯五日分时为空", provider=PROVIDER)
    entries = [item for item in raw_days if isinstance(item, Mapping)]
    if not entries:
        return empty_error("腾讯五日分时缺少交易日条目", provider=PROVIDER)
    return entries


def _parse_positive_float(raw: object) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if isfinite(val) and val > 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text or text == "-":
            return None
        try:
            val = float(text)
        except ValueError:
            return None
        return val if isfinite(val) and val > 0 else None
    return None


def _parse_day_minute_rows(
    rows: Sequence[str],
    *,
    trade_date: str,
    vol_scale: float,
    max_hhmm: str = "1500",
    is_index: bool = False,
) -> list[IntradayPoint]:
    """单日 "HHMM price 累计量 [累计额]" → 分钟差分点列（过滤收盘后固定价）。"""
    points: list[IntradayPoint] = []
    open_px: float | None = None
    day_high: float | None = None
    day_low: float | None = None
    prev_cum_vol = 0.0
    prev_cum_amount = 0.0
    for row in rows:
        parts = row.split()
        if len(parts) < 3:
            continue
        hhmm = parts[0].strip()
        if len(hhmm) != 4 or not hhmm.isdigit() or hhmm > max_hhmm:
            continue
        try:
            price = float(parts[1])
            cum_vol = float(parts[2]) * vol_scale
            cum_amount = float(parts[3]) if len(parts) >= 4 else None
        except ValueError:
            continue
        if not isfinite(price) or price <= 0:
            continue
        try:
            ts = datetime.strptime(f"{trade_date} {hhmm[:2]}:{hhmm[2:]}", "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        minute_vol = max(0.0, cum_vol - prev_cum_vol)
        prev_cum_vol = cum_vol
        if cum_amount is not None and isfinite(cum_amount):
            minute_amount = max(0.0, cum_amount - prev_cum_amount)
            prev_cum_amount = cum_amount
            avg_price = price if is_index else (cum_amount / cum_vol if cum_vol > 0 else price)
        else:
            minute_amount = 0.0
            avg_price = price
        if open_px is None:
            open_px = price
        day_high = price if day_high is None else max(day_high, price)
        day_low = price if day_low is None else min(day_low, price)
        points.append(
            IntradayPoint(
                ts=ts,
                price=price,
                open=open_px,
                high=day_high,
                low=day_low,
                volume=minute_vol,
                amount=minute_amount,
                avg_price=avg_price,
            )
        )
    return points


def parse_fdays_payload(
    payload: object,
    *,
    symbol: SymbolRef,
    tencent_symbol: str,
    quote: Quote | None,
    ndays: int = 5,
) -> IntradaySeries | MarketError:
    """腾讯 day/query 五日分时 → IntradaySeries（升序拼接，带窗口前收 prec 与分钟额）。"""
    entries = _fdays_entries(payload, tencent_symbol)
    if isinstance(entries, MarketError):
        return entries
    by_date: dict[str, tuple[float | None, list[str]]] = {}
    for entry in entries:
        date_raw = str(entry["date"]).strip() if "date" in entry else ""
        if len(date_raw) != 8 or not date_raw.isdigit():
            continue
        raw_rows = entry["data"] if "data" in entry else None
        if not isinstance(raw_rows, list) or not raw_rows:
            continue
        rows = [r for r in raw_rows if isinstance(r, str)]
        if not rows:
            continue
        prec = _parse_positive_float(entry["prec"]) if "prec" in entry else None
        by_date[date_raw] = (prec, rows)
    sorted_dates = sorted(by_date)
    limit = 5 if ndays > 5 else max(2, ndays)
    selected_dates = sorted_dates[-limit:]
    vol_scale = _a_share_volume_scale(symbol.code, tencent_symbol=tencent_symbol)
    max_hhmm = "1600" if is_tencent_hk_stock(tencent_symbol) else "1500"
    all_points: list[IntradayPoint] = []
    valid_days: list[tuple[str, float | None]] = []
    for date_key in selected_dates:
        prec, rows = by_date[date_key]
        trade_date = f"{date_key[:4]}-{date_key[4:6]}-{date_key[6:]}"
        day_points = _parse_day_minute_rows(
            rows,
            trade_date=trade_date,
            vol_scale=vol_scale,
            max_hhmm=max_hhmm,
            is_index=symbol.asset_class == AssetClass.INDEX,
        )
        if day_points:
            valid_days.append((date_key, prec))
            all_points.extend(day_points)
    if len(valid_days) < 2 or not all_points:
        return empty_error("腾讯五日分时不足两个交易日", provider=PROVIDER)
    ref_close = valid_days[0][1]
    header = quote if quote is not None else _quote_from_intraday(symbol, all_points, ref_close)
    return IntradaySeries(
        symbol=symbol,
        points=tuple(all_points),
        quote=header,
        ndays=min(limit, len(valid_days)),
        ref_close=ref_close,
    )
