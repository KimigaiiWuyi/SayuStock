from time import monotonic
from itertools import count
from collections import OrderedDict
from dataclasses import dataclass

from gsuid_core.sv import SV
from gsuid_core.aps import scheduler
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event

from .draw_info import draw_info_img
from .draw_future import draw_future_img
from .etf_compare import (
    MAX_COMPARE,
    SearchResult,
    load_baskets,
    resolve_target,
    resolve_etf_code,
    expand_fund_theme,
    search_listed_funds,
    latest_etf_trading_day,
)
from .draw_my_info import draw_my_stock_img
from .draw_fund_info import draw_fund_info
from .draw_etf_compare import draw_etf_search, draw_etf_comparison
from .draw_market_rank import draw_market_rank, parse_rank_command

sv_stock_info = SV("大盘概览")
sv_my_stock = SV("我的自选")
sv_fund_info = SV("基金持仓信息")
sv_etf_compare = SV("场内基金对比")
sv_market_rank = SV("成交排行")

_SEARCH_TTL = 600.0
_SEARCH_LIMIT = 128
_SEARCH_ORDER = count()


@dataclass(frozen=True, slots=True)
class _SearchContext:
    sequence: int
    expires_at: float
    result: SearchResult


_SEARCHES: OrderedDict[tuple[str, str], _SearchContext] = OrderedDict()


def _fund_search_key(ev: Event) -> tuple[str, str]:
    return ev.session_id, ev.user_id


def _recent_fund_search(ev: Event) -> SearchResult | None:
    key = _fund_search_key(ev)
    recent = _SEARCHES[key] if key in _SEARCHES else None
    if recent is not None and monotonic() >= recent.expires_at:
        _SEARCHES.pop(key, None)
        return None
    return recent.result if recent is not None else None


@sv_etf_compare.on_command(
    ("场内找股", "ETF找股", "etf找股"),
    block=True,
    to_ai="""按目标股票反查持有它的场内 ETF，并按主题对比当日申赎篮子权重

    当用户询问"哪些ETF持有贵州茅台"、"买什么ETF能买到工业富联"、"反查重仓宁德时代的ETF"时调用。
    返回各主题 ETF 的目标股权重区间，之后可配合「ETF展开」对比具体主题。

    Args:
        text: 沪深 A 股名称或六位代码，例如 "工业富联"、"600519"、"贵州茅台"
    """,
)
async def send_listed_fund_search(bot: Bot, ev: Event) -> None:
    """按目标股票查场内基金，展示当天申赎篮子的主题权重。"""
    query = ev.text.strip()
    if not query:
        await bot.send("用法：ETF找股 工业富联")
        return
    sequence = next(_SEARCH_ORDER)
    stock = await resolve_target(query)
    if stock is None:
        await bot.send("未识别到沪深 A 股，请输入股票名称或六位代码。")
        return
    result = await search_listed_funds(stock, latest_etf_trading_day())
    if isinstance(result, str):
        await bot.send(result)
        return
    message = await draw_etf_search(result)
    key = _fund_search_key(ev)
    if key in _SEARCHES and sequence < _SEARCHES[key].sequence:
        return
    _SEARCHES[key] = _SearchContext(sequence, monotonic() + _SEARCH_TTL, result)
    _SEARCHES.move_to_end(key)
    if len(_SEARCHES) > _SEARCH_LIMIT:
        _SEARCHES.popitem(last=False)
    await bot.send(message)


@sv_etf_compare.on_command(
    ("ETF展开", "etf展开", "场内展开"),
    block=True,
    to_ai="""展开最近一次「ETF找股」结果中的指定主题，并排对比该主题下最多四只 ETF

    在调用过「ETF找股」后，用户要求展开或对比其中某个主题（如"展开食品饮料主题"、"看看宽基ETF对比"）时调用。

    Args:
        text: 找股结果中的主题名，例如 "食品饮料"、"通信与5G"、"宽基"
    """,
)
async def send_listed_fund_theme(bot: Bot, ev: Event) -> None:
    """对比当前成员最近一次找股结果中指定主题的 ETF。"""
    theme = "".join(ev.text.split())
    if not theme:
        await bot.send("用法：ETF展开 食品饮料")
        return
    search = _recent_fund_search(ev)
    if search is None:
        await bot.send("请先发送「ETF找股 股票名称」，再发送「ETF展开 主题名」。")
        return
    result = await expand_fund_theme(search, theme, latest_etf_trading_day())
    if isinstance(result, str):
        await bot.send(result)
        return
    await bot.send(await draw_etf_comparison(result, f"{theme} ETF 申赎篮子对比", search.stock))


@sv_etf_compare.on_command(
    ("ETF对比", "etf对比", "场内对比"),
    block=True,
    to_ai="""并排对比两至四只沪深 A 股 ETF 的当日申赎篮子重点股权重与申万二级行业构成

    当用户询问多只 ETF 的持仓对比、成分股重合度、行业权重分布（可指定一只关注股票）时调用。
    支持输入 ETF 六位代码或简称（空格或逗号分隔），末尾可追加「关注 股票名」。

    Args:
        text: 两至四只 ETF 代码或简称，可选追加 "关注 股票名"，如 "515170 516900 159843 159862 关注 贵州茅台"
    """,
)
async def send_etf_comparison(bot: Bot, ev: Event) -> None:
    """按代码或名称对比两至四只 ETF，可指定一只关注股票。"""
    raw_codes, _, query = ev.text.partition("关注")
    codes: list[str] = []
    for token in raw_codes.replace(",", " ").replace("，", " ").split():
        code = await resolve_etf_code(token)
        if code is None:
            await bot.send(f"「{token}」不是有效的沪深 ETF 代码或名称，请检查后重试。")
            return
        if code not in codes:
            codes.append(code)
    if not 2 <= len(codes) <= MAX_COMPARE:
        await bot.send("用法：ETF对比 515170 516900 159843 159862，可追加「关注 贵州茅台」。")
        return
    stock = await resolve_target(query) if query.strip() else None
    if query.strip() and stock is None:
        await bot.send("未识别到关注的沪深 A 股，请检查名称或代码。")
        return
    result = await load_baskets(codes, day=latest_etf_trading_day())
    await bot.send(await draw_etf_comparison(result, "ETF 申赎篮子对比", stock))


@sv_fund_info.on_command(
    ("基金持仓", "持仓分布"),
    block=True,
    to_ai="""查询基金持仓股票分布信息

    当用户询问某只基金买了什么股票、基金持仓、重仓股、基金持仓分布时调用。
    例如"帮我看看000001的持仓"、"沪深300ETF重仓了哪些股票"。

    Args:
        text: 基金代码或名称，例如 "000001"、"沪深300ETF"、"易方达蓝筹精选"
    """,
)
async def send_fund_info(bot: Bot, ev: Event) -> None:
    logger.info("[SayuStock] 开始执行[基金持仓信息]")
    im = await draw_fund_info(ev.text.strip())
    await bot.send(im)


@sv_market_rank.on_command(
    (
        "成交排行",
        "成交排行榜",
        "成交榜",
        "成交额排行榜",
        "成交额排行",
        "成交额榜",
        "成交量排行榜",
        "成交量排行",
        "成交量榜",
    ),
    block=True,
    to_ai="""查看当日个股成交额或成交量排行榜图片（单列展示前排，支持全市场、交易板块及具体行业概念）

    当用户询问今天个股成交额排行、成交量排行、成交榜、创业板/科创板/北交所/港股/美股成交排行，
    或查询某个行业/概念（如半导体、人工智能）内成交额/成交量前排股票图片时调用。
    默认单列展示沪深A股成交额前 20 名（若传入行业/概念/地域板块总榜则双列展示前 10 / 末 10）。

    Args:
        text: 可选参数，自由组合市场/具体板块名、榜单类型（"成交额"/"成交量"）与条数（1~20，个股默认 20），
            例如 ""、"成交量"、"成交额 15"、"创业板 20"、"科创板 成交量 15"、"半导体"、"港股 10"
    """,
)
async def send_market_rank(bot: Bot, ev: Event) -> None:
    logger.info("[SayuStock] 开始执行[成交排行]")
    parsed = parse_rank_command(ev.command, ev.text)
    if isinstance(parsed, str):
        await bot.send(parsed)
        return
    rank_by, limit, board = parsed
    await bot.send(await draw_market_rank(rank_by, limit=limit, board=board))


@sv_market_rank.on_command(
    (
        "板块成交排行",
        "板块成交排行榜",
        "板块成交榜",
        "板块成交额排行榜",
        "板块成交额排行",
        "板块成交额榜",
        "板块成交量排行榜",
        "板块成交量排行",
        "板块成交量榜",
    ),
    block=True,
    to_ai="""查看当日行业板块、概念板块或地域板块的成交额/成交量排行榜图片（双列并排展示前排最高与后排最低）

    当用户询问今天哪些行业板块/概念板块/地域板块成交额或成交量最大与最小、板块成交量排行、板块成交额排行，
    或想看不同板块的当日成交前后排对比图片时调用。默认双列展示行业板块成交额前 10 名与末 10 名。

    Args:
        text: 可选参数，指定板块维度（"行业"/"概念"/"地域"，默认行业）或具体板块名、
            榜单类型（"成交额"/"成交量"）与每列条数（1~20，默认 10），
            例如 ""、"概念"、"概念 成交量 15"、"地域 10"、"半导体"
    """,
)
async def send_board_market_rank(bot: Bot, ev: Event) -> None:
    logger.info("[SayuStock] 开始执行[板块成交排行]")
    parsed = parse_rank_command(ev.command, ev.text)
    if isinstance(parsed, str):
        await bot.send(parsed)
        return
    rank_by, limit, board = parsed
    await bot.send(await draw_market_rank(rank_by, limit=limit, board=board))


@sv_stock_info.on_fullmatch(
    ("大盘概览", "大盘概况"),
    to_ai="""查看A股大盘整体概览

    当用户询问今天大盘怎么样、A股行情、市场概况、"帮我看看大盘"、
    "今天市场整体表现如何"、"涨跌分布"时调用。
    包括主要指数行情、涨跌分布统计、成交额、领涨领跌行业板块等。
    无需参数，留空即可。

    Args:
        text: 无需参数，留空即可
    """,
)
async def send_stock_info(bot: Bot, ev: Event) -> None:
    logger.info("[SayuStock] 开始执行[大盘概览]")
    im = await draw_info_img()
    await bot.send(im)


@sv_my_stock.on_fullmatch(
    ("我的自选", "我的持仓", "我的股票"),
    to_ai="""查看自选股当日行情概览

    当用户询问"我的股票今天怎么样"、"我的持仓"、"自选股表现"、
    "帮我看看我的股票"、"自选股涨跌"时调用。
    自动读取当前用户的自选股列表，显示每只股票的价格、涨跌幅、换手率、成交额。
    无需参数，留空即可。

    Args:
        text: 无需参数，留空即可
    """,
)
async def send_my_stock(bot: Bot, ev: Event) -> None:
    logger.info("[SayuStock] 开始执行[我的自选]")
    await bot.send(await draw_my_stock_img(ev))


@sv_my_stock.on_fullmatch(
    ("全天候", "全天候板块"),
    to_ai="""查看全天候策略板块综合行情

    当用户询问全天候策略、全球市场概况、"帮我看看全球市场"、
    "大宗商品和国债怎么样"、"加密货币行情"、"全球股市指数"时调用。
    包括全球股市指数、大宗商品、国债收益率、外汇、加密货币等综合行情。
    无需参数，留空即可。

    Args:
        text: 无需参数，留空即可
    """,
)
async def send_future_stock(bot: Bot, ev: Event) -> None:
    logger.info("[SayuStock] 开始执行[全天候板块]")
    await bot.send(await draw_future_img())


# 每日晚上十一点保存当天数据
@scheduler.scheduled_job("cron", hour=23, minute=0, id="sayustock_info_save_data", replace_existing=True)
async def save_data_sayustock() -> None:
    await draw_info_img(is_save=True)
