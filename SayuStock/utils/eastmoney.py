import re
import json
import time
import random
import asyncio
from typing import Any, Dict, List, Tuple, Union, Literal, Mapping, Optional, TypedDict

import pandas as pd
from yarl import URL
from aiohttp import (
    FormData,
    TCPConnector,
    ClientSession,
    ClientTimeout,
    ContentTypeError,
    ClientConnectionError,
    ServerDisconnectedError,
)

from gsuid_core.logger import logger

from .constant import (
    DESKTOP_UA,
    SINGLE_LINE_FIELDS1,
    SINGLE_LINE_FIELDS2,
    SINGLE_STOCK_FIELDS,
    US_EXT_STOCK_FIELDS,
    ErroText,
    market_dict,
    header_simple,
    chinese_stocks,
    request_header,
    trade_detail_dict,
)
from .stock.utils import async_file_cache
from ..stock_config.stock_config import STOCK_CONFIG


def eastmoney_headers(headers: dict[str, str]) -> dict[str, str]:
    """在接口请求头选定后叠加东财 UA 和 Cookie。"""
    merged = dict(headers)
    ua = STOCK_CONFIG.get_config("eastmoney_user_agent").data.strip() or DESKTOP_UA
    merged["User-Agent"] = ua
    cookie = STOCK_CONFIG.get_config("eastmoney_cookie").data.strip()
    if cookie:
        merged["Cookie"] = cookie
    if chrome := re.search(r"Chrome/(\d+)", ua):
        version = chrome[1]
        merged["sec-ch-ua"] = f'"Chromium";v="{version}", "Google Chrome";v="{version}", "Not_A Brand";v="99"'
    return merged


EastMoneyResponse = Union[Dict[str, Any], int]
EastMoneyParams = Union[Dict[str, Any], List[Tuple[str, Any]], Tuple[Tuple[str, Any], ...], None]
EastMoneyValueType = Literal["pe", "pb", "dy"]
EastMoneyKlineCode = Literal[
    "5",
    "15",
    "30",
    "60",
    "100",
    "101",
    "102",
    "103",
    "104",
    "105",
    "106",
    "111",
]

EASTMONEY_VALUE_URL = "https://datacenter.eastmoney.com/securities/api/data/v1/get"
EASTMONEY_BOARD_MEMBER_URLS: Tuple[str, ...] = (
    "https://datacenter.eastmoney.com/securities/api/data/v1/get",
    "https://datacenter-web.eastmoney.com/api/data/v1/get",
)
EASTMONEY_VALUE_FIELD_MAP: Dict[EastMoneyValueType, str] = {
    "pe": "PE_TTM",
    "pb": "PB_MRQ",
}
EASTMONEY_VALUE_NAME_MAP: Dict[EastMoneyValueType, str] = {
    "pe": "市盈率(PE_TTM)",
    "pb": "市净率(PB_MRQ)",
    "dy": "股息率(滚动12月)",
}
EASTMONEY_KLINE_DEFAULT_DAYS: Dict[str, int] = {
    "5": 30,
    "15": 40,
    "30": 60,
    "60": 100,
    "100": 50,
    "101": 400,
    "102": 1000,
    "103": 2400,
    "104": 4500,
    "105": 7000,
    "106": 13000,
    "111": 365,
}

# 单个域名的一次请求超时（秒）。普通 push2 链两域名最坏 20s；
# 美股 highdec 链有三个域名，单次收紧到 7.5s，最坏 22.5s 仍低于链上 25s 封顶。
_EM_ATTEMPT_TIMEOUT_S = 10
_EM_HIGHDEC_ATTEMPT_TIMEOUT_S = 7.5
_EM_HIGHDEC_FAIL_THRESHOLD = 2
_EM_HIGHDEC_COOLDOWN_S = 180.0
_EM_PUSH_FAIL_THRESHOLD = 3
_EM_PUSH_COOLDOWN_S = 30.0


def _format_em_error(code: int) -> str:
    if code == -400016:
        return "[SayuStock] 请求失败（连接断开/限流 -400016）"
    return f"[SayuStock] 请求错误, 错误码: {code}！"


class EastMoneyStockItem(TypedDict):
    secid: str
    code: str
    name: str
    sec_type: str


class EastMoneyValueSeriesData(TypedDict):
    code: str
    secid: str
    name: str
    sec_type: str
    value_type: EastMoneyValueType
    value_name: str
    rows: List[Dict[str, Union[str, float]]]


class EastMoneyRequester:
    """东方财富 API 请求封装。

    该类集中管理东方财富相关 HTTP 请求、请求日志、Cookie 注入、备用域名
    切换和文件缓存。每个公开接口方法对应一个东方财富 API 语义请求，最终
    都通过 `stock_request` 请求工厂发起网络访问。
    """

    def __init__(self) -> None:
        self.now_queue = 0
        self.menu_cache: Dict[str, Dict[int, Dict[str, str]]] = {}
        self.preferred_push_domain: Literal["push2", "push2delay"] = "push2"
        self._highdec_fail_streak = 0
        self._highdec_cooldown_until = 0.0
        self._push_fail_streak = 0
        self._push_cooldown_until = 0.0
        self._pushhis_fail_streak = 0
        self._pushhis_cooldown_until = 0.0

    @staticmethod
    def _push_group(url: str) -> Optional[Literal["push", "pushhis"]]:
        if "push2his.eastmoney.com" in url:
            return "pushhis"
        if "push2.eastmoney.com" in url or "push2delay.eastmoney.com" in url or "push2highdec.eastmoney.com" in url:
            return "push"
        return None

    def _is_group_cooling(self, group: Optional[Literal["push", "pushhis"]]) -> bool:
        now = time.monotonic()
        if group == "push":
            return now < self._push_cooldown_until
        if group == "pushhis":
            return now < self._pushhis_cooldown_until
        return False

    def _record_group_success(self, group: Optional[Literal["push", "pushhis"]]) -> None:
        if group == "push":
            self._push_fail_streak = 0
            self._push_cooldown_until = 0.0
        elif group == "pushhis":
            self._pushhis_fail_streak = 0
            self._pushhis_cooldown_until = 0.0

    def _record_group_failure(
        self,
        group: Optional[Literal["push", "pushhis"]],
        *,
        immediate: bool = False,
    ) -> None:
        if group == "push":
            self._push_fail_streak = _EM_PUSH_FAIL_THRESHOLD if immediate else self._push_fail_streak + 1
            if self._push_fail_streak >= _EM_PUSH_FAIL_THRESHOLD:
                self._push_cooldown_until = time.monotonic() + _EM_PUSH_COOLDOWN_S
                logger.warning(
                    f"[SayuStock][EM] push2/push2delay 连续失败，冷却 {_EM_PUSH_COOLDOWN_S:.0f}s 让源链快速顺延"
                )
        elif group == "pushhis":
            self._pushhis_fail_streak = _EM_PUSH_FAIL_THRESHOLD if immediate else self._pushhis_fail_streak + 1
            if self._pushhis_fail_streak >= _EM_PUSH_FAIL_THRESHOLD:
                self._pushhis_cooldown_until = time.monotonic() + _EM_PUSH_COOLDOWN_S
                logger.warning(f"[SayuStock][EM] push2his 连续失败，冷却 {_EM_PUSH_COOLDOWN_S:.0f}s 让源链快速顺延")

    def _record_highdec_failure(self) -> None:
        self._highdec_fail_streak += 1
        if self._highdec_fail_streak >= _EM_HIGHDEC_FAIL_THRESHOLD:
            self._highdec_cooldown_until = time.monotonic() + _EM_HIGHDEC_COOLDOWN_S
            logger.warning("[SayuStock][EM] push2highdec 连续失败，短时冷却并改走 push2 双域")

    def _record_highdec_success(self) -> None:
        self._highdec_fail_streak = 0
        self._highdec_cooldown_until = 0.0

    def _update_preferred_domain(self, req_url: str) -> None:
        """根据失败的 URL 更新首选域名。"""
        if "push2highdec.eastmoney.com" in req_url:
            self._record_highdec_failure()
        elif "push2.eastmoney.com" in req_url and "push2delay" not in req_url:
            self.preferred_push_domain = "push2delay"
            logger.info("[SayuStock][EM] push2 失败，后续优先使用 push2delay")
        elif "push2delay.eastmoney.com" in req_url:
            self.preferred_push_domain = "push2"
            logger.info("[SayuStock][EM] push2delay 失败，后续优先使用 push2")

    async def stock_request(
        self,
        url: str,
        method: Literal["GET", "POST"] = "GET",
        header: Dict[str, str] = request_header,
        params: EastMoneyParams = None,
        _json: Optional[Dict[str, Any]] = None,
        data: Optional[FormData] = None,
    ) -> EastMoneyResponse:
        """东方财富请求工厂。

        Args:
            url: 请求地址。
            method: HTTP 方法。
            header: 请求头。
            params: 查询参数。
            _json: JSON 请求体。
            data: 表单请求体。

        Returns:
            成功时返回东方财富接口 JSON 字典；失败时返回负数错误码。
        """
        logger.debug(f"[SayuStock][EM] 请求: {url}")
        logger.debug(f"[SayuStock][EM] Params: {params}")

        group = self._push_group(url)
        if self._is_group_cooling(group):
            logger.debug(f"[SayuStock][EM] {group} 冷却中，快速顺延其他源: {url}")
            return -400016

        request_headers = dict(header)
        if url.startswith(
            (
                "https://quote.eastmoney.com/center/api/sidemenu_new.json",
                "https://quote.eastmoney.com/stockhotmap/api/getquotedata",
                "https://quotederivates.eastmoney.com",
            )
        ):
            request_headers = dict(header_simple)

        request_headers = eastmoney_headers(request_headers)

        urls = [url]
        if "push2.eastmoney.com" in url:
            delay_url = url.replace("push2.eastmoney.com", "push2delay.eastmoney.com", 1)
            if self.preferred_push_domain == "push2delay":
                urls = [delay_url, url]
            else:
                urls = [url, delay_url]
        elif "push2highdec.eastmoney.com" in url:
            # 美股高精度/夜盘域失败时继续走常规 push2 双域名，连续失败后短时冷却跳过。
            fallback = url.replace("push2highdec.eastmoney.com", "push2.eastmoney.com", 1)
            delay_fallback = url.replace("push2highdec.eastmoney.com", "push2delay.eastmoney.com", 1)
            push_chain = (
                [delay_fallback, fallback] if self.preferred_push_domain == "push2delay" else [fallback, delay_fallback]
            )
            urls = push_chain if time.monotonic() < self._highdec_cooldown_until else [url, *push_chain]
        elif "push2his.eastmoney.com" in url:
            # push2his 无备用域名，瞬断/超时给一次重试（总时长仍 ≤ 20s）
            urls = [url, url]

        timeout_s = _EM_HIGHDEC_ATTEMPT_TIMEOUT_S if len(urls) > 2 else _EM_ATTEMPT_TIMEOUT_S
        async with ClientSession(
            connector=TCPConnector(verify_ssl=True),
            headers=request_headers,
        ) as client:
            for idx, req_url in enumerate(urls):
                if idx > 0 and req_url == urls[idx - 1]:
                    # push2his 同址重试前的退避放在循环顶部：不占并发槽位、不握响应连接
                    await asyncio.sleep(random.uniform(0.15, 0.35))
                is_last = idx == len(urls) - 1
                final_url = str(URL(req_url).with_query(params or {}))
                logger.debug(f"[SayuStock][EM] 最终请求URL：{final_url}")

                while self.now_queue >= 6:
                    await asyncio.sleep(random.uniform(0.4, 0.9))

                try:
                    self.now_queue += 1
                    async with client.request(
                        method,
                        url=req_url,
                        headers=request_headers,
                        params=params,
                        json=_json,
                        data=data,
                        # 原先 300s 会拖死整条源链；push2 限流时 push2delay 往往可通。
                        # 三段 highdec 链单次 7.5s，最坏约 22.5s，仍低于链上 25s 封顶。
                        timeout=ClientTimeout(total=timeout_s),
                    ) as resp:
                        try:
                            raw_data = await resp.json(content_type=None)
                        except (ContentTypeError, json.decoder.JSONDecodeError):
                            raw_text = await resp.text()
                            logger.debug(f"[SayuStock][EM] 非JSON响应: {raw_text[:500]}")
                            raw_data = -999
                        logger.debug(raw_data)

                        if resp.status != 200:
                            logger.error(
                                f"[SayuStock][EM] 访问 {req_url} 失败, 错误码: {resp.status}, 错误返回: {raw_data}"
                            )
                            self._update_preferred_domain(req_url)
                            if not is_last:
                                continue
                            self._record_group_failure(group)
                            return -999
                        if isinstance(raw_data, int):
                            self._update_preferred_domain(req_url)
                            if not is_last:
                                continue
                            self._record_group_failure(group)
                            return raw_data
                        # 限流码换域名没用，立刻交给源链。再试 push2delay 会吃掉备用源的时间。
                        if isinstance(raw_data, dict) and "rc" in raw_data and raw_data["rc"] == -400016:
                            logger.warning(f"[SayuStock][EM] 限流 -400016，不再重试备用域名: {req_url}")
                            self._record_group_failure(group, immediate=True)
                            return -400016
                        if "push2highdec.eastmoney.com" in req_url:
                            self._record_highdec_success()
                        self._record_group_success(group)
                        return raw_data
                except ServerDisconnectedError:
                    logger.warning(f"[SayuStock][EM] 请求 {req_url} 连接断开。")
                    self._update_preferred_domain(req_url)
                except (ClientConnectionError, asyncio.TimeoutError) as error:
                    # 超时必须也走「切备用域名」这条路。aiohttp 的
                    # ClientTimeout(total=) 抛的是**裸 asyncio.TimeoutError**
                    # （不是 ServerTimeoutError，因而不属于 ClientConnectionError），
                    # 漏掉它就等于超时直接冲出 stock_request：备用域名一次都轮不到，
                    # 全 A 翻页里一页超时就让整个任务失败。
                    logger.error(f"[SayuStock][EM] 请求 {req_url} 失败: {type(error).__name__}: {error}")
                    self._update_preferred_domain(req_url)
                finally:
                    self.now_queue -= 1
                if is_last:
                    self._record_group_failure(group)
                    return -400016
                if urls[idx + 1] == req_url:
                    logger.warning(f"[SayuStock][EM] 请求 {req_url} 失败, 准备重试...")
                else:
                    logger.warning(f"[SayuStock][EM] 请求 {req_url} 失败, 尝试切换到备用域名...")
        return -400016

    async def resolve_stock(self, query: str) -> Optional[EastMoneyStockItem]:
        """解析股票名称或代码为东方财富证券标识。

        Args:
            query: 股票名称、简称、代码或带市场后缀的输入，例如 `茅台`、`600519`、`0700.hk`、`005930.kr`。

        Returns:
            解析成功时返回标准股票条目，包含 `secid`、纯代码、名称和证券类型；失败时返回 `None`。
        """
        from .load_data import get_full_security_code
        from .stock.request_utils import get_code_id

        code_info = await get_code_id(query)
        if code_info is None:
            return None
        secid, name, sec_type = code_info
        full_secid = get_full_security_code(secid)
        return {
            "secid": full_secid,
            "code": full_secid.split(".")[-1],
            "name": name or secid,
            "sec_type": sec_type,
        }

    async def parse_stock_input(self, raw_input: str) -> List[EastMoneyStockItem]:
        """解析多个股票输入为标准股票条目列表。

        Args:
            raw_input: 以空格、中文逗号或英文逗号分隔的股票名称/代码。

        Returns:
            去重后的标准股票条目列表，供 PE/PB、对比图等数据层复用。
        """
        normalized_input = raw_input.replace("，", " ").replace(",", " ")
        stock_list: List[EastMoneyStockItem] = []
        seen: set[str] = set()
        for query in normalized_input.split():
            stock = await self.resolve_stock(query)
            if stock is None:
                logger.warning(f"[SayuStock][EM] 未找到股票: {query}")
                continue
            if stock["code"] in seen:
                continue
            seen.add(stock["code"])
            stock_list.append(stock)
        return stock_list

    async def get_menu(self, mode: int = 3) -> Dict[str, str]:
        """获取东方财富侧边栏板块菜单。

        Args:
            mode: `2` 表示行业板块，`3` 表示概念板块。

        Returns:
            板块名称到板块代码的映射，例如 `{ "人工智能": "BKxxxx" }`。
        """
        from datetime import datetime

        today_key = datetime.now().strftime("%Y%m%d")
        if today_key in self.menu_cache:
            return self.menu_cache[today_key][mode]

        url = "https://quote.eastmoney.com/center/api/sidemenu_new.json"
        data_resp = await self.stock_request(url)
        if isinstance(data_resp, int):
            raise RuntimeError(f"[SayuStock] 请求错误：{data_resp}")

        industry_result: Dict[str, str] = {}
        concept_result: Dict[str, str] = {}
        bk_list = data_resp["bklist"]
        for item in bk_list:
            item_type = item["type"]
            if item_type == 2:
                industry_result[item["name"]] = item["code"]
            elif item_type == 3:
                concept_result[item["name"]] = item["code"]

        self.menu_cache[today_key] = {2: industry_result, 3: concept_result}
        if len(self.menu_cache) > 1:
            keys_to_remove = list(self.menu_cache.keys())[:-1]
            for key in keys_to_remove:
                del self.menu_cache[key]

        return self.menu_cache[today_key][mode]

    @async_file_cache(market="{sec_id}", sector="single-stock-trends-{ndays}", suffix="json", minutes=2)
    async def get_stock_trends(
        self, sec_id: str, ndays: int = 1
    ) -> Union[List[Dict[str, Union[str, float, int]]], str]:
        """获取个股分时走势。

        Args:
            sec_id: 东方财富完整证券 ID，例如 `1.600519`。
            ndays: 交易日天数。1 为当日分时；5 为五日分时（走 push2his）。

        Returns:
            分时点列表。每个点包含时间、价格、开盘、最高、最低、成交量、
            成交额和均价；请求失败时返回错误文本。
        """
        days = ndays if ndays > 1 else 1
        if days > 5:
            days = 5
        params: List[Tuple[str, Any]] = []
        # push2 实时接口会忽略 ndays>1；多日分时必须走 push2his
        if days > 1:
            url = "https://push2his.eastmoney.com/api/qt/stock/trends2/get"
        else:
            url = "https://push2.eastmoney.com/api/qt/stock/trends2/get"
        params.append(("fields1", ",".join(SINGLE_LINE_FIELDS1)))
        params.append(("fields2", ",".join(SINGLE_LINE_FIELDS2)))
        params.append(("secid", sec_id))
        if days > 1:
            params.append(("ndays", str(days)))
            params.append(("iscr", "0"))
        resp = await self.stock_request(url, params=params)

        if isinstance(resp, int):
            return _format_em_error(resp)
        if resp["data"] is None:
            return ErroText["notStock"]

        stock_line_data: List[str] = resp["data"]["trends"]
        stock_data: List[Dict[str, Union[str, float, int]]] = []
        for item in stock_line_data:
            parts = item.split(",")
            # 保留完整 "YYYY-MM-DD HH:MM"。跨天品种（美期/美股）若只留 HH:MM，
            # 渲染层会把会话前半段错贴到「次日」。
            raw_dt = parts[0].strip() if parts else ""
            stock_data.append(
                {
                    "datetime": raw_dt,
                    "price": float(parts[1]),
                    "open": float(parts[2]),
                    "high": float(parts[3]),
                    "low": float(parts[4]),
                    "amount": int(parts[5]),
                    "money": float(parts[6]),
                    "avg_price": float(parts[7]),
                }
            )
        return stock_data

    @staticmethod
    def _stock_quote_request(sec_id: str) -> Tuple[str, Tuple[Tuple[str, str], ...]]:
        """构建个股盘口请求；美股个股/ETF 走 push2highdec 以获取夜盘字段。"""
        is_us_equity = sec_id.startswith(("105.", "106.", "107.", "153."))
        fields = [*SINGLE_STOCK_FIELDS, *US_EXT_STOCK_FIELDS] if is_us_equity else SINGLE_STOCK_FIELDS
        params: list[tuple[str, str]] = [
            ("pz", "200"),
            ("po", "1"),
            ("np", "1"),
            ("fltt", "2"),
            ("invt", "2"),
            ("fid", "f3"),
            ("pn", "1"),
            ("secid", sec_id),
            ("fields", ",".join(fields)),
        ]
        if is_us_equity:
            params.append(("dect", "1"))
            return "https://push2highdec.eastmoney.com/api/qt/stock/get", tuple(params)
        return "https://push2.eastmoney.com/api/qt/stock/get", tuple(params)

    @async_file_cache(market="{sec_id}", sector="single-stock", suffix="json", minutes=2)
    async def get_single_stock(self, sec_id: str, sec_type: str) -> Union[Dict[str, Any], str]:
        """获取个股实时盘口并合并当日分时。

        Args:
            sec_id: 东方财富完整证券 ID，例如 `0.300750`。
            sec_type: 证券类型名称，例如 `沪深A`、`ETF`、`港股`。

        Returns:
            东方财富个股实时行情 JSON，并附加 `trends` 分时数组；找不到标的
            或请求失败时返回错误文本。
        """
        url, params = self._stock_quote_request(sec_id)
        resp = await self.stock_request(url, "GET", params=params)
        if isinstance(resp, int):
            return _format_em_error(resp)
        if resp["data"] is None:
            return ErroText["notStock"]

        trends = await self.get_stock_trends(sec_id)
        if isinstance(trends, str):
            return "东财分时暂无数据" if trends == ErroText["notStock"] else trends
        resp["trends"] = trends
        resp["data"]["f58"] = f"{resp['data']['f58']} ({sec_type})"
        return resp

    @async_file_cache(market="{sec_id}", sector="single-stock-quote", suffix="json", minutes=2)
    async def get_single_stock_quote(self, sec_id: str, sec_type: str) -> Union[Dict[str, Any], str]:
        """仅获取个股实时盘口，不附带当日分时（供多日分时复用，减少冗余 trends2 请求）。"""
        url, params = self._stock_quote_request(sec_id)
        resp = await self.stock_request(url, "GET", params=params)
        if isinstance(resp, int):
            return _format_em_error(resp)
        if resp["data"] is None:
            return ErroText["notStock"]
        resp["data"]["f58"] = f"{resp['data']['f58']} ({sec_type})"
        return resp

    @async_file_cache(
        market="{sec_id}",
        sector="single-stock-kline-{kline_code}",
        suffix="json",
        sp="{start_time}-{end_time}",
        minutes=1440,
    )
    async def get_stock_kline(
        self,
        sec_id: str,
        sec_type: str,
        kline_code: Union[str, int],
        start_time: str,
        end_time: str,
    ) -> Union[Dict[str, Any], str]:
        """获取个股历史 K 线。

        Args:
            sec_id: 东方财富完整证券 ID。
            sec_type: 证券类型名称。
            kline_code: K 线周期代码：`5`=5分钟K，`15`=15分钟K，`30`=30分钟K，`60`=60分钟K，
                `100`=最近K线，`101`=日K，`102`=周K，`103`=月K，`104`=季K，
                `105`=半年K，`106`=年K，`111`=一年日K对比专用。
            start_time: 开始日期，格式 `YYYYMMDD`。
            end_time: 结束日期，格式 `YYYYMMDD`。

        Returns:
            东方财富 K 线 JSON，`data.klines` 为逗号分隔的 K 线字符串列表；
            找不到标的或请求失败时返回错误文本。历史财务/估值类数据缓存
            周期较长，此处按日缓存。
        """
        url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        params: List[Tuple[str, Any]] = [
            ("fields1", "f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13"),
            ("fields2", "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"),
            ("rtntype", "6"),
            ("klt", kline_code),
            ("fqt", "1"),
            ("secid", sec_id),
            ("beg", start_time),
            ("end", end_time),
        ]
        resp = await self.stock_request(url, "GET", params=params)
        if isinstance(resp, int):
            return _format_em_error(resp)
        if resp["data"] is None:
            return ErroText["notStock"]

        resp["data"]["name"] = f"{resp['data']['name']} ({sec_type})"
        return resp

    async def get_intraday_by_query(self, query: str) -> Union[Dict[str, Any], str]:
        """按股票输入获取当日分时图数据。

        Args:
            query: 股票名称或代码。

        Returns:
            实时行情 JSON，包含 `data` 与 `trends`。`trends` 为分时点列表，适合 `个股 茅台` 或多股分时图。
        """
        stock = await self.resolve_stock(query)
        if stock is None:
            return ErroText["notStock"]
        return await self.get_single_stock(stock["secid"], stock["sec_type"])

    async def get_kline_by_query(
        self,
        query: str,
        kline_code: EastMoneyKlineCode,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
    ) -> Union[Dict[str, Any], str]:
        """按股票输入和周期获取历史 K 线。

        Args:
            query: 股票名称或代码。
            kline_code: K 线周期代码：`5`=5分钟K，`15`=15分钟K，`30`=30分钟K，`60`=60分钟K，
                `100`=最近K线，`101`=日K，`102`=周K，`103`=月K，`104`=季K，
                `105`=半年K，`106`=年K，`111`=一年日K对比专用。
            start_time: 可选开始日期，格式 `YYYYMMDD`。
            end_time: 可选结束日期，格式 `YYYYMMDD`。

        Returns:
            东方财富 K 线 JSON，`data.klines` 为 K 线字符串列表；失败时返回错误文本。
        """
        from datetime import datetime, timedelta

        stock = await self.resolve_stock(query)
        if stock is None:
            return ErroText["notStock"]
        request_code: Union[str, int] = 101 if kline_code in ("100", "111") else kline_code
        if start_time is None:
            days = EASTMONEY_KLINE_DEFAULT_DAYS[kline_code]
            start_time = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
        if end_time is None:
            end_time = datetime.now().strftime("%Y%m%d")
        return await self.get_stock_kline(stock["secid"], stock["sec_type"], request_code, start_time, end_time)

    async def get_5min_kline(self, query: str) -> Union[Dict[str, Any], str]:
        """获取 5 分钟 K 线；返回 `data.klines` 分钟 K 字符串列表。"""
        return await self.get_kline_by_query(query, "5")

    async def get_15min_kline(self, query: str) -> Union[Dict[str, Any], str]:
        """获取 15 分钟 K 线；返回 `data.klines` 分钟 K 字符串列表。"""
        return await self.get_kline_by_query(query, "15")

    async def get_30min_kline(self, query: str) -> Union[Dict[str, Any], str]:
        """获取 30 分钟 K 线；返回 `data.klines` 分钟 K 字符串列表。"""
        return await self.get_kline_by_query(query, "30")

    async def get_60min_kline(self, query: str) -> Union[Dict[str, Any], str]:
        """获取 60 分钟 K 线；返回 `data.klines` 小时级 K 线字符串列表。"""
        return await self.get_kline_by_query(query, "60")

    async def get_daily_kline(self, query: str) -> Union[Dict[str, Any], str]:
        """获取日 K；返回 `data.klines` 日线字符串列表。"""
        return await self.get_kline_by_query(query, "101")

    async def get_weekly_kline(self, query: str) -> Union[Dict[str, Any], str]:
        """获取周 K；返回 `data.klines` 周线字符串列表。"""
        return await self.get_kline_by_query(query, "102")

    async def get_monthly_kline(self, query: str) -> Union[Dict[str, Any], str]:
        """获取月 K；返回 `data.klines` 月线字符串列表。"""
        return await self.get_kline_by_query(query, "103")

    async def get_quarterly_kline(self, query: str) -> Union[Dict[str, Any], str]:
        """获取季 K；返回 `data.klines` 季线字符串列表。"""
        return await self.get_kline_by_query(query, "104")

    async def get_halfyear_kline(self, query: str) -> Union[Dict[str, Any], str]:
        """获取半年 K；返回 `data.klines` 半年线字符串列表。"""
        return await self.get_kline_by_query(query, "105")

    async def get_yearly_kline(self, query: str) -> Union[Dict[str, Any], str]:
        """获取年 K；返回 `data.klines` 年线字符串列表。"""
        return await self.get_kline_by_query(query, "106")

    @async_file_cache(market="{code}", sector="eastmoney-value-{value_type}", suffix="json", sp="5000", minutes=4320)
    async def get_value_series(
        self,
        code: str,
        secid: str,
        name: str,
        sec_type: str,
        value_type: EastMoneyValueType,
    ) -> Union[EastMoneyValueSeriesData, str]:
        """获取东方财富 PE/PB 历史估值序列。

        Args:
            code: 股票纯代码，例如 `600519`。
            secid: 东方财富证券 ID，例如 `1.600519`。
            name: 股票名称。
            sec_type: 证券类型。
            value_type: `pe` 表示市盈率 PE_TTM，`pb` 表示市净率 PB_MRQ。

        Returns:
            标准估值序列字典：`rows` 为按日期升序排列的 `{date, value}` 列表；
            无数据或失败时返回错误文本。估值数据缓存 3 天。
        """
        value_field = EASTMONEY_VALUE_FIELD_MAP[value_type]
        params: Dict[str, str] = {
            "reportName": "RPT_VALUEANALYSIS_DET",
            "columns": "ALL",
            "filter": f'(SECURITY_CODE="{code}")',
            "pageNumber": "1",
            "pageSize": "5000",
            "sortColumns": "TRADE_DATE",
            "sortTypes": "-1",
            "source": "WEB",
            "client": "WEB",
        }
        resp = await self.stock_request(EASTMONEY_VALUE_URL, params=params)
        if isinstance(resp, int):
            return f"[SayuStock] 错误代码: {resp}"
        result = resp["result"] if resp["result"] else {"data": []}
        rows: List[Dict[str, Any]] = result["data"]
        date_value_map: Dict[str, float] = {}
        for row in rows:
            trade_date = row["TRADE_DATE"] if "TRADE_DATE" in row else None
            raw_value = row[value_field] if value_field in row else None
            if trade_date is None or raw_value is None:
                continue
            value = float(raw_value)
            if value <= 0:
                continue
            date_value_map[str(trade_date)[:10]] = value
        if not date_value_map:
            return f"❌未获取到{EASTMONEY_VALUE_NAME_MAP[value_type]}历史数据，可能该标的不支持东方财富估值接口。"
        sorted_rows = [{"date": date, "value": date_value_map[date]} for date in sorted(date_value_map)]
        return {
            "code": code,
            "secid": secid,
            "name": name,
            "sec_type": sec_type,
            "value_type": value_type,
            "value_name": EASTMONEY_VALUE_NAME_MAP[value_type],
            "rows": sorted_rows,
        }

    async def get_pe_series(self, stock: EastMoneyStockItem) -> Union[EastMoneyValueSeriesData, str]:
        """获取单只股票 PE_TTM 历史序列；返回标准估值序列字典。"""
        return await self.get_value_series(stock["code"], stock["secid"], stock["name"], stock["sec_type"], "pe")

    async def get_pb_series(self, stock: EastMoneyStockItem) -> Union[EastMoneyValueSeriesData, str]:
        """获取单只股票 PB_MRQ 历史序列；返回标准估值序列字典。"""
        return await self.get_value_series(stock["code"], stock["secid"], stock["name"], stock["sec_type"], "pb")

    async def get_dividend_history(
        self,
        code: str,
    ) -> Union[List[Dict[str, Any]], str]:
        """获取东方财富分红历史数据。

        Args:
            code: 股票纯代码，例如 `600519`。

        Returns:
            分红记录列表；失败或无数据时返回错误文本。
        """
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
        params: Dict[str, str] = {
            "reportName": "RPT_SHAREBONUS_DET",
            "columns": "ALL",
            "filter": f'(SECURITY_CODE="{code}")',
            "pageNumber": "1",
            "pageSize": "50",
            "sortColumns": "REPORT_DATE",
            "sortTypes": "-1",
            "source": "WEB",
            "client": "WEB",
        }
        resp = await self.stock_request(url, params=params)
        if isinstance(resp, int):
            return f"[SayuStock] 分红数据请求错误: {resp}"
        result = resp["result"] if resp["result"] else {"data": []}
        return result["data"]

    async def get_dy_series(self, stock: EastMoneyStockItem) -> Union[EastMoneyValueSeriesData, str]:
        """获取单只股票滚动12个月股息率(DY)历史序列。

        核心算法：按报告期(REPORT_DATE)对齐。

        原因：一家公司“一年分一次”还是“一年分两次”只是不同分拆方式，
        把同一报告期的多次分红先累加为“该财年的每股总分红”，再以该财年
        所有除权日中的最早一天为“分子生效日”，在生效日及之后锁定金额。
        这样：
            - 同一财年多次除权不会重复计入（避免 TTM 窗口里分子错位）；
            - 分子在每个财年只跳变一次，曲线更平滑；
            - 跨年转型期隐含覆盖到最近 4 个财年（覆盖一个完整财年披露周期）。

        公式：
            股息率(t) = (sum of 生效日 <= t 的 报告期总分红) / 收盘价(t) * 100

        Returns:
            标准估值序列字典；无数据或失败时返回错误文本。
        """
        from datetime import datetime, timedelta

        code = stock["code"]
        secid = stock["secid"]
        name = stock["name"]
        sec_type = stock["sec_type"]

        # 1. 获取分红历史
        dividend_resp = await self.get_dividend_history(code)
        if isinstance(dividend_resp, str):
            return dividend_resp
        if not dividend_resp:
            return "❌未获取到分红历史数据，无法计算股息率。"

        # 1.1 解析每条分红为 (报告期, 除权日/公告日, 每股分红)
        #     当 EX_DIVIDEND_DATE 为空（尚未除权）但方案已确定时，
        #     用 PLAN_NOTICE_DATE 作为 fallback 日期，确保"董事会决议通过"
        #     等状态的分红记录也能纳入计算。
        raw_events: List[Dict[str, Any]] = []
        for row in dividend_resp:
            bonus = row.get("PRETAX_BONUS_RMB")
            report_date_str = row.get("REPORT_DATE")
            if bonus is None:
                continue
            # 优先用除权日，其次用公告日
            ex_date_str = row.get("EX_DIVIDEND_DATE")
            fallback_date_str = row.get("PLAN_NOTICE_DATE") or row.get("NOTICE_DATE")
            date_str = ex_date_str or fallback_date_str
            if not date_str:
                continue
            try:
                ex_date_candidate = pd.Timestamp(str(date_str)[:10])
                bonus_per_share = float(bonus) / 10.0
            except (ValueError, TypeError):
                continue
            if not isinstance(ex_date_candidate, pd.Timestamp) or bonus_per_share <= 0:
                continue
            ex_date: pd.Timestamp = ex_date_candidate
            report_date: Optional[pd.Timestamp] = None
            if report_date_str:
                parsed_report: Any = None
                try:
                    parsed_report = pd.Timestamp(str(report_date_str)[:10])
                except (ValueError, TypeError):
                    parsed_report = None
                if isinstance(parsed_report, pd.Timestamp):
                    report_date = parsed_report
            raw_events.append(
                {
                    "ex_date": ex_date,
                    "bonus_per_share": bonus_per_share,
                    "report_date": report_date,
                    "is_planned": not bool(ex_date_str),  # 标记是否为预披露/未除权
                }
            )

        if not raw_events:
            return "❌分红记录中无可用的除权除息日或分红金额，无法计算股息率。"

        # 1.2 按报告期归并。同一 REPORT_DATE 下多次分红金额加总，
        #     以该财年所有除权日中的最早一天为“分子生效日”，使同年多次
        #     除权只会让曲线跳变一次。
        #     对于没有 REPORT_DATE 的记录（接口特例）退化为按“报告期 = 每年1月1日 + 除权日年份”归并。
        #     为避免 NaT 在字典键里出警告， key 使用字符串 'YYYY-MM-DD'。
        period_groups: Dict[str, Dict[str, Any]] = {}
        for ev in raw_events:
            ex_date_val: pd.Timestamp = ev["ex_date"]
            report_date_val = ev["report_date"]
            if isinstance(report_date_val, pd.Timestamp):
                report_key_ts = report_date_val
            else:
                # 接口未提供 REPORT_DATE 时，退化为以除权日所在年 1月1日 为报告期。
                fallback_ts = pd.Timestamp(f"{ex_date_val.year}-01-01")
                assert isinstance(fallback_ts, pd.Timestamp), "固定格式日期恒可解析"
                report_key_ts = fallback_ts
            key_str: str = report_key_ts.strftime("%Y-%m-%d")
            bucket = period_groups.setdefault(
                key_str,
                {
                    "report_date": report_key_ts,
                    "ex_events": [],  # list of (ex_date, bonus_per_share)
                },
            )
            bucket["ex_events"].append((ex_date_val, ev["bonus_per_share"], ev.get("is_planned", False)))

        # 1.3 转为 period_records：同一报告期可能多次除权，原样保留每次除权。
        period_records: List[Dict[str, Any]] = []
        for key_str, bucket in period_groups.items():
            ex_events = sorted(bucket["ex_events"], key=lambda x: x[0])
            if not ex_events:
                continue
            total_bonus = float(sum(b for _, b, _ in ex_events))
            if total_bonus <= 0:
                continue
            # 若该报告期下所有事件均无真实除权日（is_planned=True），
            # 则视为预披露/未实施，不参与实际股息率计算与标注。
            is_all_planned = all(planned for _, _, planned in ex_events)
            period_records.append(
                {
                    "report_date": bucket["report_date"],
                    "ex_events": ex_events,
                    "bonus_per_share": total_bonus,
                    # effective_date = 该报告期"最后一次"除权日，代表该报告期已完整披露的临界点。
                    "effective_date": ex_events[-1][0],
                    "is_planned": is_all_planned,
                }
            )
        period_records.sort(key=lambda r: r["effective_date"])

        # 2. 获取日K线（约10年历史）
        end_time = datetime.now().strftime("%Y%m%d")
        start_time = (datetime.now() - timedelta(days=3650)).strftime("%Y%m%d")
        kline_resp = await self.get_stock_kline(secid, sec_type, "101", start_time, end_time)
        if isinstance(kline_resp, str):
            return kline_resp
        klines = kline_resp.get("data", {}).get("klines", [])
        if not klines:
            return "❌未获取到日K线数据，无法计算股息率。"

        daily_data: List[Tuple[Any, float]] = []
        for line in klines:
            parts = line.split(",")
            if len(parts) < 3:
                continue
            try:
                trade_date = pd.Timestamp(parts[0])
                close_price = float(parts[2])
                daily_data.append((trade_date, close_price))
            except (ValueError, IndexError):
                continue

        if not daily_data:
            return "❌日K线数据解析失败，无法计算股息率。"

        # 3. 按自然年锁定的固定算法：逐日计算股息率
        #
        # 语义:
        #   分子 = 当前自然年 trade_date.year 内“已完整除权”的、且
        #         “报告期年份 == trade_date.year - 1”的所有报告期金额之和。
        #   含义：投资者在 2026 年内能拿到的，是 2025 财年的分红。
        #         （不论 2025 财年是通过 年报 还是 中期 分几次披露。）
        #
        # 关键点:
        #   1. effective_date (该报告期“最后一次除权日”) <= trade_date
        #      表示该报告期已完整披露、所有除权动作均已发生。
        #   2. 报告期归属 = current_year - 1：不是按 effective_date 所在年，
        #      而是按 REPORT_DATE 所在年。这样：
        #        - 2025 年报 报告期 2025-12-31，除权可能 2026-07-11，
        #          在 2026-07-11 之前认为“未完整”，分子不包含；
        #        - 2026 年内分子锁定“上一财年”的所有报告期。
        #   3. 跨年重置：current_year 切换时，分子换算到新一财年。
        #
        # 优点:
        #   - 严格按报告期对齐，抹平“一年分两次”与“一年分一次”的差异；
        #   - 跨年不累加，分子不会随时间漂移地越来越长；
        #   - 年内固定，曲线仅在除权日跳变。
        sorted_daily = sorted(daily_data, key=lambda x: x[0])
        rows: List[Dict[str, Any]] = []
        debug_count = 0
        for trade_date, close in sorted_daily:
            if close <= 0:
                continue
            current_year = trade_date.year
            target_report_year = current_year - 1
            applicable = [
                r
                for r in period_records
                if r["effective_date"] <= trade_date and r["report_date"].year == target_report_year
            ]
            if applicable:
                rolling_div = float(sum(r["bonus_per_share"] for r in applicable))
                dy_value = rolling_div / close * 100
                # 事件明细：本年内全部生效报告期。
                event_details: List[Dict[str, Any]] = [
                    {
                        "ex_date": r["effective_date"].strftime("%Y-%m-%d"),
                        "report_date": r["report_date"].strftime("%Y-%m-%d"),
                        "ex_dates": [d.strftime("%Y-%m-%d") for d, _, _ in r["ex_events"]],
                        "bonus_per_share": float(r["bonus_per_share"]),
                        "contribution_pct": float(r["bonus_per_share"]) / float(close) * 100,
                        "is_planned": r.get("is_planned", False),
                    }
                    for r in applicable
                ]
                rows.append(
                    {
                        "date": trade_date.strftime("%Y-%m-%d"),
                        "value": dy_value,
                        "events": event_details,
                    }
                )
                events_str = "; ".join(
                    f"[报告期:{r['report_date'].strftime('%Y-%m-%d')} "
                    f"生效:{r['effective_date'].strftime('%Y-%m-%d')} "
                    f"金额:{r['bonus_per_share']:.4f}]"
                    for r in applicable
                )
                logger.debug(
                    f"[SayuStock][DY] {name}({code}) 股息率计算(按自然年-上一年财年): "
                    f"日期={trade_date.strftime('%Y-%m-%d')}, "
                    f"自然年={current_year}, "
                    f"目标财年={target_report_year}, "
                    f"命中报告期数={len(applicable)}, "
                    f"命中报告期=[{events_str}], "
                    f"分子={rolling_div:.4f}, "
                    f"收盘价={close:.4f}, "
                    f"股息率={rolling_div:.4f}/{close:.4f}*100={dy_value:.4f}%"
                )
                debug_count += 1
            else:
                logger.debug(
                    f"[SayuStock][DY] {name}({code}) 跳过(按自然年-上一年财年): "
                    f"日期={trade_date.strftime('%Y-%m-%d')}, "
                    f"自然年={current_year}, "
                    f"目标财年={current_year - 1}, "
                    f"该财年尚无已完整除权的报告期, 分子=0"
                )

        logger.debug(
            f"[SayuStock][DY] {name}({code}) 股息率计算完成(按自然年-上一年财年): "
            f"原始分红事件={len(raw_events)}, "
            f"归并后报告期数={len(period_records)}, "
            f"K线天数={len(sorted_daily)}, "
            f"输出有效天数={len(rows)}, "
            f"调试日志条数={debug_count}"
        )

        if not rows:
            return "❌未计算出有效的股息率数据。"

        return {
            "code": code,
            "secid": secid,
            "name": name,
            "sec_type": sec_type,
            "value_type": "dy",
            "value_name": "股息率(按自然年-上一年财年 报告期对齐)",
            "rows": rows,
        }

    @async_file_cache(market="{market}", sector="{po}", suffix="json", sp="{is_loop}-{pz}", minutes=5)
    async def get_market_list(
        self,
        market: str,
        is_loop: bool = False,
        po: int = 1,
        pz: int = 20,
    ) -> Union[Dict[str, Any], str]:
        """获取行情列表/板块成分列表。

        Args:
            market: 市场或板块名称，也可以是东方财富 `fs` 表达式。
            is_loop: 是否循环拉取全部分页。
            po: 东财排序方向，`0` 为升序(低值在前/跌幅榜)，`1` 为降序(高值在前/涨幅榜)。
            pz: 每页数量。

        Returns:
            东方财富行情列表 JSON，`data.diff` 为股票/板块明细数组；失败时
            返回错误文本。
        """
        params: List[Tuple[str, Any]] = [
            ("pz", str(pz)),
            ("po", str(po)),
            ("np", "1"),
            ("fltt", "2"),
            ("invt", "2"),
            ("fid", "f3"),
            ("pn", "1"),
        ]
        url = "https://push2.eastmoney.com/api/qt/clist/get"
        fs = market_dict[market] if market in market_dict else market
        if fs.startswith(("bk", "BK")):
            fs = f"b:{fs}"
        params.append(("fs", fs))
        params.append(("fields", ",".join(trade_detail_dict.keys())))

        resp = await self.stock_request(url, "GET", params=params)
        if isinstance(resp, int):
            return f"[SayuStock] 错误代码: {resp}"

        data = resp["data"] if "data" in resp and isinstance(resp["data"], dict) else None
        if is_loop and data is not None and "diff" in data:
            raw_diff = data["diff"]
            if isinstance(raw_diff, dict):
                data["diff"] = list(raw_diff.values())
            if isinstance(data["diff"], list) and data["diff"]:
                first_len = len(data["diff"])
                raw_total = data["total"] if "total" in data else 0
                if isinstance(raw_total, (int, float)) and not isinstance(raw_total, bool):
                    total = int(raw_total)
                elif isinstance(raw_total, str) and raw_total.isdigit():
                    total = int(raw_total)
                else:
                    total = 0
                if total > 0:
                    max_pn = min((total + first_len - 1) // first_len, 60)
                elif first_len >= pz:
                    max_pn = 60
                else:
                    max_pn = 1
                if max_pn > 1:
                    stop_event = asyncio.Event()
                    failed_event = asyncio.Event()
                    base_params = [(k, v) for k, v in params if k not in ("pn", "pz")]
                    base_params.append(("pz", str(first_len)))
                    # 按 total 精确分页并限制每批 2 并发，避免盲目 10 并发触发 push2 风控
                    for batch_start in range(2, max_pn + 1, 2):
                        if stop_event.is_set():
                            break
                        batch_end = min(batch_start + 2, max_pn + 1)
                        tasks = [
                            self._append_market_page(
                                resp,
                                url,
                                [*base_params, ("pn", str(pn))],
                                stop_event,
                                page_size=first_len,
                                failed_event=failed_event,
                                expect_nonempty=total > 0,
                            )
                            for pn in range(batch_start, batch_end)
                        ]
                        await asyncio.gather(*tasks)
                    got_count = len(data["diff"])
                    expected_complete = total > 0 and total <= max_pn * first_len
                    if failed_event.is_set() or (expected_complete and got_count < total):
                        # 残缺分页结果必须返回错误文本，防止 @async_file_cache 缓存半成品
                        suffix = f"/{total}" if total > 0 else ""
                        logger.warning(f"[SayuStock][EM] {market} 分页拉取不完整: {got_count}{suffix}")
                        return f"[SayuStock] 行情列表分页拉取不完整（{got_count}{suffix}）"

        return resp

    async def _append_market_page(
        self,
        resp: Dict[str, Any],
        url: str,
        params: List[Tuple[str, Any]],
        stop_event: asyncio.Event,
        *,
        page_size: int = 100,
        failed_event: Optional[asyncio.Event] = None,
        expect_nonempty: bool = False,
    ) -> None:
        """追加行情列表分页数据。

        Args:
            resp: 第一页响应，会被原地追加 `data.diff`。
            url: 行情列表 API 地址。
            params: 当前页查询参数。
            stop_event: 停止分页拉取的异步事件。
            page_size: 单页条数，用于判断是否已达尾页。
            failed_event: 遇到网络/限流/畸形或提前空页时置位，防止缓存残缺结果。
            expect_nonempty: 已知 total 覆盖当前页时，空页也视为异常截断。

        Returns:
            无返回值；分页数据会直接追加到 `resp`。
        """
        if stop_event.is_set():
            return
        await asyncio.sleep(random.uniform(0.35, 0.7))
        if stop_event.is_set():
            return
        resp2 = await self.stock_request(url, params=params)
        if isinstance(resp2, int):
            if failed_event is not None:
                failed_event.set()
            stop_event.set()
            return

        data2 = resp2["data"] if "code" not in resp2 and "data" in resp2 and isinstance(resp2["data"], dict) else None
        if data2 is None or "diff" not in data2:
            if failed_event is not None:
                failed_event.set()
            stop_event.set()
            return
        raw_chunk = data2["diff"]
        chunk = list(raw_chunk.values()) if isinstance(raw_chunk, dict) else raw_chunk
        if not isinstance(chunk, list):
            if failed_event is not None:
                failed_event.set()
            stop_event.set()
            return
        if chunk:
            resp["data"]["diff"].extend(chunk)
            if len(chunk) < page_size:
                stop_event.set()
            return
        if expect_nonempty and failed_event is not None:
            failed_event.set()
        stop_event.set()

    async def get_board_members(self, bk_code: str) -> Mapping[str, object] | str:
        """经东财数据中心单请求拉取板块成分代码（不走 push2 clist）。"""
        code = bk_code.strip()
        if len(code) >= 2 and code[0].lower() == "b" and code[1] == ":":
            code = code[2:]
        code = code.split("+", 1)[0].upper()

        async def _fetch_page(page: int) -> dict[str, object] | int:
            params: dict[str, str] = {
                "reportName": "RPT_F10_CORETHEME_BOARDTYPE",
                "columns": "SECURITY_CODE,IS_PRECISE",
                "filter": f'(NEW_BOARD_CODE="{code}")',
                "pageNumber": str(page),
                "pageSize": "5000",
                "source": "HSF10",
                "client": "PC",
            }
            last_err: dict[str, object] | int = -999
            for req_url in EASTMONEY_BOARD_MEMBER_URLS:
                resp = await self.stock_request(req_url, "GET", params=params)
                if isinstance(resp, int):
                    last_err = resp
                    continue
                if "result" not in resp:
                    last_err = resp
                    continue
                return resp
            return last_err

        first = await _fetch_page(1)
        if isinstance(first, int):
            return f"[SayuStock] 板块成分请求错误: {first}"
        result = first["result"] if "result" in first and isinstance(first["result"], dict) else None
        if result is None:
            return first
        raw_pages = result["pages"] if "pages" in result else 1
        pages = int(raw_pages) if isinstance(raw_pages, (int, float)) and not isinstance(raw_pages, bool) else 1
        rows = result["data"] if "data" in result and isinstance(result["data"], list) else None
        if rows is None or pages <= 1:
            return first
        # 常规板块单页 5000 即可全量覆盖，仅超 5000 成分时顺序翻页
        merged: list[object] = list(rows)
        for pn in range(2, min(pages, 5) + 1):
            more = await _fetch_page(pn)
            if isinstance(more, int):
                return f"[SayuStock] 板块成分第{pn}页请求错误: {more}"
            more_res = more["result"] if "result" in more and isinstance(more["result"], dict) else None
            if more_res is None or "data" not in more_res or not isinstance(more_res["data"], list):
                return f"[SayuStock] 板块成分第{pn}页数据异常"
            merged.extend(more_res["data"])
        return {**first, "result": {**result, "data": merged}}

    @async_file_cache(market="大盘云图", sector="大盘云图", suffix="json", sp="v2", minutes=5)
    async def get_hotmap(self) -> Union[Dict[str, Any], str]:
        """获取东方财富股票热力图原始数据并转换为云图结构。

        Returns:
            兼容原云图渲染的 JSON，`data.diff` 中包含名称、涨跌幅、市值、
            所属行业等字段；失败时返回错误文本。
        """
        url = "https://quote.eastmoney.com/stockhotmap/api/getquotedata"
        resp = await self.stock_request(url)
        if isinstance(resp, int):
            return f"[SayuStock] 错误代码: {resp}"

        result: Dict[str, Any] = {
            "rc": 0,
            "rt": 6,
            "svr": 180606397,
            "lt": 1,
            "full": 1,
            "dlmkts": "",
            "data": {"total": 0, "diff": []},
        }

        for item in resp["data"]:
            assert isinstance(item, str)
            if "|" not in item:
                continue
            data_items = item.split("|")
            code = data_items[1]
            if code in chinese_stocks:
                stock_info = chinese_stocks[code]
                name = stock_info["name"]
                industry_l1 = stock_info["industry_l1"]
            else:
                name = code
                industry_l1 = code
            # getquotedata [13]=流通市值(百万), [14]=总市值(百万)，统一换算为元对齐 clist/腾讯
            float_cap = float(data_items[13]) * 1_000_000 if data_items[13] != "-" else 0
            total_cap = (
                float(data_items[14]) * 1_000_000 if len(data_items) > 14 and data_items[14] != "-" else float_cap
            )
            diff = {
                "f2": float(data_items[12]) / 100 if data_items[12] != "-" else 0,
                "f3": float(data_items[3]) / 100 if data_items[3] != "-" else 0,
                "f6": float(data_items[10]) if data_items[10] != "-" else 0,
                "f12": code,
                "f14": name,
                "f20": total_cap,
                "f21": float_cap,
                "f100": industry_l1,
            }
            result["data"]["diff"].append(diff)

        result["data"]["total"] = len(result["data"]["diff"])
        return result

    @async_file_cache(market="新股申购", sector="cn-apply", suffix="json", minutes=60)
    async def get_cn_ipo_apply(self) -> Union[Dict[str, Any], str]:
        """datacenter 新股申购表（RPTA_APP_IPOAPPLY，按申购日倒序近 500 条）。

        供 IPO 日历解析申购日/上市日/发行价/首日表现；IPO 数据日内基本不变，
        缓存 60 分钟。
        """
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
        params: List[Tuple[str, str]] = [
            ("reportName", "RPTA_APP_IPOAPPLY"),
            ("columns", "ALL"),
            ("pageSize", "500"),
            ("pageNumber", "1"),
            ("sortColumns", "APPLY_DATE"),
            ("sortTypes", "-1"),
            ("source", "WEB"),
            ("client", "WEB"),
        ]
        resp = await self.stock_request(url, "GET", params=params)
        if isinstance(resp, int):
            return f"[SayuStock] 新股申购接口错误代码: {resp}"
        return resp

    @async_file_cache(market="新股上市", sector="{market}-{board}-clist", suffix="json", minutes=60)
    async def get_ipo_clist(self, market: str, board: str = "all") -> Union[Dict[str, Any], str]:
        """clist 港股/美股按上市日(f26)倒序，含未来上市日，供 IPO 日历用。

        港股 ``board`` 为 main / gem 时分开查询，解析层才能标板块。
        """
        # t:3 主板普通股，t:4 创业板普通股（t:1 为 ETF/基金、t:2 为人民币柜台）
        if market == "us":
            fs = "m:105,m:106,m:107"
        elif market == "hk" and board == "gem":
            fs = "m:116 t:4"
        elif market == "hk" and board == "main":
            fs = "m:116 t:3"
        elif market == "hk":
            fs = "m:116 t:3,m:116 t:4"
        else:
            return f"[SayuStock] 未知 IPO 市场: {market}"
        url = "https://push2.eastmoney.com/api/qt/clist/get"
        params: List[Tuple[str, str]] = [
            ("pn", "1"),
            ("pz", "200"),
            ("po", "1"),
            ("np", "1"),
            ("fltt", "2"),
            ("invt", "2"),
            ("fid", "f26"),
            ("fs", fs),
            ("fields", "f12,f13,f14,f26"),
        ]
        resp = await self.stock_request(url, "GET", params=params)
        if isinstance(resp, int):
            return f"[SayuStock] IPO上市列表接口错误代码: {resp}"
        return resp


EASTMONEY_REQUESTER = EastMoneyRequester()
