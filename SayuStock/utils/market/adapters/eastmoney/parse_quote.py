"""stock/get 原始 JSON → Quote。"""

from __future__ import annotations

from typing import Mapping

from .._base import BJ_CODE_PREFIXES, is_index_secid
from ...enums import AssetClass
from ...errors import MarketError, empty_error, parse_error
from ...models import Quote, SymbolRef
from .json_util import opt_str, opt_float, as_mapping, require_mapping
from .map_fields import PROVIDER, QUOTE_FIELD
from ...models.quote import ExtSession


def _asset_class(sec_type: str, *, secid: str = "") -> AssetClass:
    t = sec_type.lower()
    if "etf" in t or "基金" in sec_type:
        return AssetClass.ETF
    if "指数" in sec_type or "index" in t or is_index_secid(secid):
        return AssetClass.INDEX
    if "期货" in sec_type or "future" in t:
        return AssetClass.FUTURE
    if "债" in sec_type or "bond" in t:
        return AssetClass.BOND
    if "港" in sec_type or "hk" in t:
        return AssetClass.EQUITY
    return AssetClass.EQUITY


def _exchange(provider_symbol: str, sec_type: str) -> str:
    if provider_symbol.startswith("1."):
        return "SSE"
    if "京" in sec_type or (provider_symbol.startswith("0.") and provider_symbol[2:].startswith(BJ_CODE_PREFIXES)):
        return "BSE"
    if provider_symbol.startswith("0."):
        return "SZSE"
    if provider_symbol.startswith("116.") or "港" in sec_type:
        return "HKEX"
    if provider_symbol.startswith(("105.", "106.", "107.", "153.")) or "美" in sec_type:
        return "US"
    if provider_symbol.startswith("177.") or "韩" in sec_type:
        return "KRX"
    return "EM"


def _last_trend_price(root: Mapping[str, object]) -> float | None:
    """从 payload.trends 取最后一个有效价（get_single_stock 会附带分时）。"""
    trends = root.get("trends")
    if not isinstance(trends, list) or not trends:
        return None
    for item in reversed(trends):
        if isinstance(item, dict):
            raw = item.get("price")
        elif isinstance(item, str):
            parts = item.split(",")
            raw = parts[1] if len(parts) > 1 else None
        else:
            continue
        if raw is None or raw == "" or raw == "-":
            continue
        try:
            value = float(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if value == value:  # not NaN
            return value
    return None


def _parse_us_extended(
    data: Mapping[str, object],
    *,
    exchange: str,
    base_price: float,
) -> tuple[ExtSession | None, float | None, float | None, float | None]:
    """解析美股延展时段（夜盘 / 盘前 / 盘后），口径对齐东财官网前端状态机。"""
    if exchange != "US":
        return None, None, None, None

    night_status = opt_float(data, QUOTE_FIELD["night_status"])
    trade_status = opt_float(data, QUOTE_FIELD["trade_status"])

    # 状态优先级与东财前端 us2.js 一致：夜盘中 > 盘前 > 盘后/休市保留最近盘后
    session: ExtSession
    if night_status == 2.0:
        session = "夜盘"
        px = opt_float(data, QUOTE_FIELD["night_price"])
        pct = opt_float(data, QUOTE_FIELD["night_change_pct"])
        amt = opt_float(data, QUOTE_FIELD["night_change_amount"])
    elif trade_status == 11.0:
        session = "盘前"
        px = opt_float(data, QUOTE_FIELD["pre_price"])
        pct = opt_float(data, QUOTE_FIELD["pre_change_pct"])
        amt = opt_float(data, QUOTE_FIELD["pre_change_amount"])
    elif trade_status in (5.0, 12.0):
        session = "盘后"
        px = opt_float(data, QUOTE_FIELD["after_price"])
        pct = opt_float(data, QUOTE_FIELD["after_change_pct"])
        amt = opt_float(data, QUOTE_FIELD["after_change_amount"])
    else:
        return None, None, None, None

    if px is None or px <= 0.0:
        return None, None, None, None
    if amt is None and base_price > 0.0:
        amt = round(px - base_price, 4)
    if pct is None and amt is not None and base_price > 0.0:
        pct = round(amt / base_price * 100.0, 2)
    return session, px, pct, amt


def parse_quote_payload(
    payload: object,
    *,
    provider_symbol: str,
    sec_type: str = "",
) -> Quote | MarketError:
    root = as_mapping(payload)
    if root is None:
        return parse_error("quote payload 非对象", provider=PROVIDER)
    data = require_mapping(root, "data")
    if data is None:
        return empty_error("quote data 为空", provider=PROVIDER)

    # 休市/连续合约未刷新时东财常把 f43 置为 "-"；回退昨收/开盘，避免整页失败。
    prev_close = opt_float(data, QUOTE_FIELD["prev_close"])
    open_px = opt_float(data, QUOTE_FIELD["open"])
    price = opt_float(data, QUOTE_FIELD["price"])
    if price is None:
        price = prev_close
    if price is None:
        price = open_px
    if price is None:
        price = _last_trend_price(root)
    if price is None:
        return parse_error("缺少现价 f43", provider=PROVIDER)

    code = opt_str(data, QUOTE_FIELD["code"]) or provider_symbol.split(".")[-1]
    name_raw = opt_str(data, QUOTE_FIELD["name"]) or code
    # get_single_stock 可能把 " (sec_type)" 拼进名称
    name = name_raw.split(" (")[0].strip() if " (" in name_raw else name_raw

    pe = opt_float(data, QUOTE_FIELD["pe"])
    if pe is None:
        pe = opt_float(data, QUOTE_FIELD["pe_dyn"])
    pb = opt_float(data, QUOTE_FIELD["pb"])
    if pb is None:
        pb = opt_float(data, QUOTE_FIELD["pb_alt"])
    industry = opt_str(data, QUOTE_FIELD["industry"])
    if industry is None:
        industry = opt_str(data, QUOTE_FIELD["industry_alt"])

    exchange = _exchange(provider_symbol, sec_type)
    ext_session, ext_price, ext_change_pct, ext_change_amount = _parse_us_extended(
        data,
        exchange=exchange,
        base_price=price,
    )
    symbol = SymbolRef(
        code=code,
        name=name,
        asset_class=_asset_class(sec_type or name_raw, secid=provider_symbol),
        exchange=exchange,
        provider_symbol=provider_symbol,
        sec_type=(sec_type or "").strip(),
    )
    return Quote(
        symbol=symbol,
        price=price,
        open=open_px,
        high=opt_float(data, QUOTE_FIELD["high"]),
        low=opt_float(data, QUOTE_FIELD["low"]),
        prev_close=prev_close,
        change_pct=opt_float(data, QUOTE_FIELD["change_pct"]),
        change_amount=opt_float(data, QUOTE_FIELD["change_amount"]),
        volume=opt_float(data, QUOTE_FIELD["volume"]),
        amount=opt_float(data, QUOTE_FIELD["amount"]),
        turnover_rate=opt_float(data, QUOTE_FIELD["turnover_rate"]),
        pe=pe,
        pb=pb,
        market_cap=opt_float(data, QUOTE_FIELD["market_cap"]),
        float_market_cap=opt_float(data, QUOTE_FIELD["float_market_cap"]),
        industry=industry,
        limit_up=opt_float(data, QUOTE_FIELD["limit_up"]),
        limit_down=opt_float(data, QUOTE_FIELD["limit_down"]),
        as_of=None,
        ext_session=ext_session,
        ext_price=ext_price,
        ext_change_pct=ext_change_pct,
        ext_change_amount=ext_change_amount,
    )


def is_sector_quote(payload: object) -> bool:
    root = as_mapping(payload)
    if root is None:
        return False
    data = require_mapping(root, "data")
    if data is None:
        return False
    flag = opt_float(data, QUOTE_FIELD["sec_type_flag"])
    return flag == 90.0
