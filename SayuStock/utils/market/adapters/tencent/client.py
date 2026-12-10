"""腾讯财经行情 HTTP：实时盘口 / K线 / 分时。"""

from __future__ import annotations

import re
from typing import Mapping

from aiohttp import ClientError, ClientSession, ClientTimeout

from gsuid_core.logger import logger

from ...errors import MarketError, parse_error, network_error
from ....constant import DESKTOP_UA
from ....stock.utils import async_file_cache

PROVIDER = "tencent"
_HEADERS = {
    "User-Agent": DESKTOP_UA,
    "Accept": "*/*",
    "Referer": "https://gu.qq.com/",
}
QUOTE_URL = "https://qt.gtimg.cn/q="
FQKLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
HKFQKLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/hkfqkline/get"
MKLINE_URL = "https://ifzq.gtimg.cn/appstock/app/kline/mkline"
MINUTE_URL = "https://web.ifzq.gtimg.cn/appstock/app/minute/query"
FDAYS_URL = "https://web.ifzq.gtimg.cn/appstock/app/day/query"
# hf_XAU 这类外盘符号带下划线；只认字母数字会把整行丢掉。
_QT_RE = re.compile(r'v_(?P<sym>[A-Za-z0-9_]+)="(?P<line>[^"]*)"')


async def _get_text(url: str) -> str | MarketError:
    timeout = ClientTimeout(total=20)
    try:
        async with ClientSession(headers=_HEADERS, timeout=timeout) as sess:
            async with sess.get(url) as res:
                if res.status != 200:
                    return network_error(f"腾讯 HTTP {res.status}", provider=PROVIDER)
                return await res.text(encoding="gb18030", errors="replace")
    except (ClientError, TimeoutError) as e:
        logger.warning(f"[SayuStock][腾讯] 请求失败: {e}")
        return network_error(str(e), provider=PROVIDER)


async def _get_json(url: str, params: Mapping[str, str]) -> object | MarketError:
    timeout = ClientTimeout(total=20)
    try:
        async with ClientSession(headers=_HEADERS, timeout=timeout) as sess:
            async with sess.get(url, params=dict(params)) as res:
                if res.status != 200:
                    return network_error(f"腾讯 HTTP {res.status}", provider=PROVIDER)
                try:
                    payload: object = await res.json(content_type=None)
                except (ValueError, TypeError) as e:
                    return parse_error(f"腾讯 JSON 无效: {e}", provider=PROVIDER)
                return payload
    except (ClientError, TimeoutError) as e:
        logger.warning(f"[SayuStock][腾讯] 请求失败: {e}")
        return network_error(str(e), provider=PROVIDER)


async def fetch_qt_lines(symbols: list[str]) -> dict[str, str] | MarketError:
    """实时盘口原始 ~ 分隔行（GBK 解码后）；返回 {腾讯符号: 行}。"""
    if not symbols:
        return {}
    text = await _get_text(QUOTE_URL + ",".join(symbols))
    if isinstance(text, MarketError):
        return text
    out: dict[str, str] = {}
    for m in _QT_RE.finditer(text):
        out[m.group("sym")] = m.group("line")
    if not out:
        return parse_error("腾讯盘口响应无数据", provider=PROVIDER)
    return out


@async_file_cache(market="{symbol}", sector="tencent-kline-{unit}", suffix="json", sp="{datalen}", minutes=2)
async def fetch_fqkline(symbol: str, unit: str, datalen: int) -> object | str:
    """日/周/月 K（前复权）；unit ∈ day|week|month。"""
    params = {"param": f"{symbol},{unit},,,{datalen},qfq"}
    payload = await _get_json(FQKLINE_URL, params)
    if isinstance(payload, MarketError):
        return payload.message
    return payload


@async_file_cache(market="{symbol}", sector="tencent-hk-kline-{unit}", suffix="json", sp="{datalen}", minutes=2)
async def fetch_hk_fqkline(symbol: str, unit: str, datalen: int) -> object | str:
    """港股日/周/月 K（前复权，独立端点，标准 fqkline 对港股返回 WAF 501）。"""
    params = {"param": f"{symbol},{unit},,,{datalen},qfq"}
    payload = await _get_json(HKFQKLINE_URL, params)
    if isinstance(payload, MarketError):
        return payload.message
    return payload


@async_file_cache(market="{symbol}", sector="tencent-mkline-{unit}", suffix="json", sp="{datalen}", minutes=2)
async def fetch_mkline(symbol: str, unit: str, datalen: int) -> object | str:
    """分钟 K；unit ∈ m5|m15|m30|m60。"""
    params = {"param": f"{symbol},{unit},,,{datalen}"}
    payload = await _get_json(MKLINE_URL, params)
    if isinstance(payload, MarketError):
        return payload.message
    return payload


@async_file_cache(market="{symbol}", sector="tencent-minute", suffix="json", minutes=1)
async def fetch_minute(symbol: str) -> object | str:
    """当日分时；data.<sym>.data.data 为 "HHMM price 累计量(手) 累计额" 列表。"""
    payload = await _get_json(MINUTE_URL, {"code": symbol})
    if isinstance(payload, MarketError):
        return payload.message
    return payload


@async_file_cache(market="{symbol}", sector="tencent-fdays", suffix="json", minutes=2)
async def fetch_fdays(symbol: str) -> object | str:
    """五日分时；data.<sym>.data 为按交易日倒序的每日分时（含 prec 昨收）。"""
    payload = await _get_json(FDAYS_URL, {"code": symbol})
    if isinstance(payload, MarketError):
        return payload.message
    return payload
