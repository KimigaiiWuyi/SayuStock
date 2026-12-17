"""七大行情/IPO 适配器离线解析核心测试（基于 fixtures 与真实接口采样）。"""

from __future__ import annotations

import sys
import json
import asyncio
from types import ModuleType
from pathlib import Path
from datetime import date, datetime
from unittest.mock import patch

import pytest

from SayuStock.utils.render_data import build_ipo_calendar_render_data
from SayuStock.utils.render_text import ipo_calendar_text
from SayuStock.utils.stock.utils import calculate_difference
from SayuStock.stock_ipo.draw_ipo import parse_ipo_market_filter
from SayuStock.stock_ipo.ipo_html import build_ipo_calendar_html
from SayuStock.utils.market.enums import (
    RankBy,
    IpoStage,
    BoardKind,
    IpoMarket,
    AssetClass,
    KlinePeriod,
)
from SayuStock.utils.market.compat import (
    board_to_em_dict,
    kline_to_em_dict,
    quote_with_intraday_to_em,
)
from SayuStock.utils.market.errors import is_market_error
from SayuStock.utils.market.models import (
    Quote,
    IpoEvent,
    SymbolRef,
    IntradaySeries,
    MarketTurnover,
    breadth_counts as counts_of,
)
from SayuStock.utils.market.fund_route import (
    extract_fund_code,
    is_otc_fund_series,
    maybe_otc_fund_query,
)
from SayuStock.utils.market.adapters.ths import client as ths_client
from SayuStock.utils.market.convert.dataframe import board_to_df, kline_to_df, kline_to_cn_df
from SayuStock.utils.market.adapters.okx.parse import (
    candles_to_bars,
    build_kline_series,
    build_intraday_series,
    quote_from_index_ticker,
)
from SayuStock.utils.market.adapters.ths.parse import (
    parse_snapshot_item,
    parse_historical_bars,
    ths_symbol_from_secid,
)
from SayuStock.utils.market.adapters.sina.parse import (
    industry_menu,
    parse_hq_line,
    sina_quote_only,
    parse_hq_line_us,
    parse_kline_rows,
    parse_breadth_rows,
    parse_minline_rows,
    parse_us_daily_rows,
    _limit_threshold_pct,
    parse_money_flow_rank,
    parse_turnover_quotes,
    parse_hq_line_hk_stock,
    parse_industry_summary,
    parse_us_mink_intraday,
    sina_symbol_from_secid,
    parse_global_futures_mink,
    parse_global_futures_daily,
    sina_global_futures_symbol,
    parse_global_futures_minline,
)
from SayuStock.utils.market.adapters.nasdaq.parse import (
    dedupe_ipo_events,
    months_for_window,
    parse_nasdaq_calendar,
)
from SayuStock.utils.market.adapters.tencent.parse import (
    parse_qt_line,
    parse_qt_line_fx,
    parse_qt_line_hf,
    parse_qt_line_hk,
    parse_qt_line_us,
    tencent_quote_only,
    is_tencent_hk_stock,
    parse_fdays_payload,
    parse_kline_payload as parse_tencent_kline_payload,
    parse_minute_payload,
    parse_qt_line_hk_stock,
    tencent_symbol_from_secid,
)
from SayuStock.utils.market.adapters.aastocks.parse import (
    parse_mainpage,
    parse_upcoming,
    hk_ipo_events_from_extras,
)
from SayuStock.utils.market.adapters.tencent.client import _QT_RE
from SayuStock.utils.market.adapters.tiantian.parse import (
    parse_nav_rows,
    make_fund_symbol,
    quote_from_nav_rows,
    parse_search_payload,
)
from SayuStock.utils.market.adapters.eastmoney.provider import EastMoneyMarketData
from SayuStock.utils.market.adapters.eastmoney.parse_ipo import (
    parse_ipo_apply_payload,
    parse_ipo_clist_payload,
)
from SayuStock.utils.market.adapters.eastmoney.parse_board import parse_board_payload, parse_board_members_payload
from SayuStock.utils.market.adapters.eastmoney.parse_kline import parse_kline_payload
from SayuStock.utils.market.adapters.eastmoney.parse_quote import parse_quote_payload
from SayuStock.utils.market.adapters.eastmoney.parse_breadth import parse_breadth_payload
from SayuStock.utils.market.adapters.eastmoney.parse_finance import parse_financial_snapshot_payload
from SayuStock.utils.market.adapters.eastmoney.parse_intraday import (
    extract_trends_from_payload,
    parse_intraday_from_trends_list,
)

FIX = Path(__file__).resolve().parent / "fixtures"


def _load(name: str) -> object:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def _sym(secid: str = "1.600519", name: str = "贵州茅台", *, sec_type: str = "沪A") -> SymbolRef:
    return SymbolRef(
        code=secid.split(".")[-1],
        name=name,
        asset_class=AssetClass.EQUITY,
        exchange="SSE",
        provider_symbol=secid,
        sec_type=sec_type,
    )


def test_eastmoney_quote_f45_fallback_and_intraday() -> None:
    """东财 f45=最低/f170=涨跌幅、f43='-' 回退与 trends 分时解析。"""
    payload = _load("quote_600519.json")
    assert isinstance(payload, dict)
    q = parse_quote_payload(payload, provider_symbol="1.600519", sec_type="沪深A")
    assert not is_market_error(q)
    assert q.price == 1680.0 and q.low == 1660.0 and q.change_pct == 1.82
    assert q.symbol.display_name == "贵州茅台 (沪深A)" and q.prev_close == 1650.0

    trends = extract_trends_from_payload(payload)
    series = parse_intraday_from_trends_list(trends, q.symbol, q)
    assert not is_market_error(series) and len(series.points) == 2 and series.points[-1].price == 1680.0

    dash = {
        "rc": 0,
        "data": {"f57": "TLM", "f58": "三十债主连", "f43": "-", "f60": 115.4, "f170": "-"},
    }
    qd = parse_quote_payload(dash, provider_symbol="220.TLM", sec_type="国债期货")
    assert not is_market_error(qd) and qd.price == 115.4 and qd.change_pct is None

    no_name = parse_quote_payload({"data": {"f57": "609999", "f43": 106.0, "f60": 100.0}}, provider_symbol="1.609999")
    assert not is_market_error(no_name) and no_name.symbol.name == "609999" and no_name.ext_session is None
    hs300_q = parse_quote_payload(
        {"data": {"f57": "000300", "f58": "沪深300", "f43": 4000.0, "f60": 3990.0}},
        provider_symbol="1.000300",
    )
    assert not is_market_error(hs300_q)
    assert hs300_q.symbol.asset_class == AssetClass.INDEX and hs300_q.symbol.is_cn_index
    bz50_q = parse_quote_payload(
        {"data": {"f57": "899050", "f58": "北证50", "f43": 835.0, "f60": 830.0}},
        provider_symbol="0.899050",
    )
    assert not is_market_error(bz50_q)
    assert bz50_q.symbol.asset_class == AssetClass.INDEX and bz50_q.symbol.exchange == "BSE"

    # 美股延展时段（夜盘 / 盘前 / 盘后 / 休市保留盘后 / 盘中清空）
    us_base: dict[str, object] = {
        "f57": "NVDA",
        "f58": "英伟达 (美股)",
        "f43": 138.81,
        "f60": 150.57,
        "f170": -7.81,
        "f482": 140.45,
        "f483": -6.72,
        "f484": -10.12,
        "f486": 133.625,
        "f487": -3.74,
        "f488": -5.185,
        "f821": 136.8,
        "f822": -2.01,
        "f823": -1.45,
    }
    q_night = parse_quote_payload(
        {"data": {**us_base, "f292": 5, "f824": 2}}, provider_symbol="105.NVDA", sec_type="美股"
    )
    assert not is_market_error(q_night) and q_night.ext_session == "夜盘"
    assert q_night.ext_price == 136.8 and q_night.ext_change_pct == -1.45 and q_night.ext_change_amount == -2.01
    q_pre = parse_quote_payload(
        {"data": {**us_base, "f292": 11, "f824": 0}}, provider_symbol="105.NVDA", sec_type="美股"
    )
    assert not is_market_error(q_pre) and q_pre.ext_session == "盘前" and q_pre.ext_price == 140.45
    q_after = parse_quote_payload(
        {"data": {**us_base, "f292": 5, "f824": 0}}, provider_symbol="105.NVDA", sec_type="美股"
    )
    assert not is_market_error(q_after) and q_after.ext_session == "盘后" and q_after.ext_price == 133.625
    q_reg = parse_quote_payload(
        {"data": {**us_base, "f292": 2, "f824": 0}}, provider_symbol="105.NVDA", sec_type="美股"
    )
    assert not is_market_error(q_reg) and q_reg.ext_session is None and q_reg.ext_price is None


def test_eastmoney_kline_board_finance_and_sort_order() -> None:
    """东财 K 线、板块、财务快照解析与 board/rank_list po 排序参数映射。"""
    kl = parse_kline_payload(_load("kline_600519.json"), symbol=_sym(), period=KlinePeriod.D1)
    assert not is_market_error(kl) and len(kl.bars) == 3 and kl.bars[-1].close == 1650.0
    assert list(kline_to_df(kl)["close"])[-1] == 1650.0
    assert len(kline_to_em_dict(kl)["data"]["klines"]) == 3

    snap = parse_board_payload(_load("board_clist.json"), kind=BoardKind.A_SHARE, title="沪深A")
    assert not is_market_error(snap) and len(snap.rows) == 2 and snap.rows[0].code == "600519"
    assert len(board_to_df(snap)) == 2 and board_to_em_dict(snap)["data"]["total"] == 2

    fin = parse_financial_snapshot_payload("600519", _load("finance_main.json"))
    assert not is_market_error(fin) and fin.roe == 30.5 and fin.eps == 55.2 and fin.industry_type == "standard"

    provider = EastMoneyMarketData()
    recorded_po: list[int] = []
    recorded_params: list[dict[str, str]] = []

    async def _fake_list(_m: str, is_loop: bool = False, po: int = 1, pz: int = 20) -> dict[str, object]:
        _ = is_loop, pz
        recorded_po.append(po)
        return {"data": {"diff": [{"f12": "BK0437", "f14": "电子", "f2": 100.0, "f3": 2.5, "f6": 1e9}]}}

    async def _fake_req(_url: str, _method: str, params: list[tuple[str, str]]) -> dict[str, object]:
        recorded_params.append(dict(params))
        return {"data": {"diff": [{"f12": "600519", "f14": "贵州茅台", "f2": 1800.0, "f3": 1.5, "f6": 5e9}]}}

    with (
        patch.object(
            __import__(
                "SayuStock.utils.market.adapters.eastmoney.provider", fromlist=["EASTMONEY_REQUESTER"]
            ).EASTMONEY_REQUESTER,
            "get_market_list",
            side_effect=_fake_list,
        ),
        patch.object(
            __import__(
                "SayuStock.utils.market.adapters.eastmoney.provider", fromlist=["EASTMONEY_REQUESTER"]
            ).EASTMONEY_REQUESTER,
            "stock_request",
            side_effect=_fake_req,
        ),
    ):
        asyncio.run(provider.board(BoardKind.INDUSTRY, limit=20, sort_asc=True))
        asyncio.run(provider.board(BoardKind.INDUSTRY, limit=20, sort_asc=False))
        assert recorded_po == [0, 1]
        asyncio.run(provider.rank_list(RankBy.AMOUNT, limit=20, high_first=True))
        asyncio.run(provider.rank_list(RankBy.AMOUNT, limit=20, high_first=False))
        assert [p.get("po") for p in recorded_params] == ["1", "0"]

    bm_static = parse_board_members_payload(
        {
            "success": True,
            "result": {
                "pages": 1,
                "data": [
                    {"SECURITY_CODE": "300750", "IS_PRECISE": "1"},
                    {"SECURITY_CODE": "600519", "IS_PRECISE": "1"},
                    {"SECURITY_CODE": "300750", "IS_PRECISE": "1"},
                ],
            },
        },
        board_code="BK0800",
    )
    assert not is_market_error(bm_static) and bm_static.codes == ("300750", "600519") and not bm_static.is_dynamic
    bm_dyn = parse_board_members_payload(
        {"success": True, "result": {"pages": 1, "data": [{"SECURITY_CODE": "600171", "IS_PRECISE": "0"}]}},
        board_code="BK0815",
    )
    assert not is_market_error(bm_dyn) and bm_dyn.codes == ("600171",) and bm_dyn.is_dynamic
    assert is_market_error(parse_board_members_payload({"success": False, "result": None}, board_code="BK0800"))

    non_bk = asyncio.run(provider.board_members("gn_hwqc"))
    assert is_market_error(non_bk) and non_bk.code == "unsupported"
    from SayuStock.utils.market.adapters.sina.provider import SinaMarketData

    sina_inst = SinaMarketData()
    non_sina = asyncio.run(sina_inst.board_members("BK0800"))
    assert is_market_error(non_sina) and non_sina.code == "unsupported"
    with patch.object(sina_inst, "board", return_value=snap):
        sina_gn = asyncio.run(sina_inst.board_members("gn_stbk"))
        sina_hy = asyncio.run(sina_inst.board_members("hangye_ZA01"))
    assert not is_market_error(sina_gn) and sina_gn.is_dynamic is True and sina_gn.codes == ("600519", "000858")
    assert not is_market_error(sina_hy) and sina_hy.is_dynamic is False

    # get_hotmap [13]=流通市值(百万) [14]=总市值(百万)，须 ×1e6 换算为元以与腾讯 batch_quotes 同口径
    from SayuStock.utils.eastmoney import EastMoneyRequester

    hm_req = EastMoneyRequester()

    async def _fake_hm_req(_url: str) -> dict[str, object]:
        return {
            "data": [
                "0|300750|0|38|0|0|0|0|0|0|1000000|0|20580|876835|952288|0|0",
                "U2FsdGVkX1_encrypted_row_skipped",
            ]
        }

    with patch.object(hm_req, "stock_request", side_effect=_fake_hm_req):
        hm_raw = asyncio.run(hm_req.get_hotmap.__wrapped__(hm_req))
    assert isinstance(hm_raw, dict)
    hm_snap = parse_board_payload(hm_raw, kind=BoardKind.HOTMAP, title="大盘云图")
    assert not is_market_error(hm_snap) and len(hm_snap.rows) == 1
    assert hm_snap.rows[0].market_cap == 952_288_000_000.0
    assert hm_snap.rows[0].extras is not None and hm_snap.rows[0].extras.float_market_cap == 876_835_000_000.0


def test_eastmoney_breadth_turnover_and_holiday_calendar() -> None:
    """东财涨跌分布 11 档归并、两市成交额今日/差值反解及长假最近交易日计算。"""
    payload: dict[str, object] = {
        "2": [1200, 900, 600, 400, 300, 180, 120, 80, 50, 30],
        "3": [1100, 800, 500, 350, 250, 150, 100, 70, 45, 25],
        "4": 200,
        "5": 61,
        "6": 18,
    }
    bar = parse_breadth_payload(payload)
    assert not is_market_error(bar)
    counts = counts_of(bar)
    assert counts["涨停"] == 61 and counts["跌停"] == 18 and counts["平"] == 200
    assert counts["5~10"] == 460 and counts["-5~-10"] == 390
    assert is_market_error(parse_breadth_payload("<html>blocked</html>"))

    stand_in = ModuleType("SayuStock.utils.stock.request")
    today, diff = 1_000_000_000_000.0, 200_000_000_000.0

    async def _ok_hours() -> tuple[float, float, datetime | None]:
        return (today, diff, datetime(2026, 9, 30, 15, 0))

    async def _fail_hours() -> tuple[float, float, datetime | None]:
        return (0.0, 0.0, None)

    setattr(stand_in, "get_hours_from_em", _ok_hours)
    with patch.dict(sys.modules, {"SayuStock.utils.stock.request": stand_in}):
        mt = asyncio.run(EastMoneyMarketData().market_turnover())
    assert not is_market_error(mt) and mt.amount == today and mt.prev_amount == today - diff

    setattr(stand_in, "get_hours_from_em", _fail_hours)
    with patch.dict(sys.modules, {"SayuStock.utils.stock.request": stand_in}):
        err = asyncio.run(EastMoneyMarketData().market_turnover())
    assert is_market_error(err) and err.code == "network"

    trends = [
        *[f"2026-09-29 09:{30 + i:02d},0,0,0,0,0,100.0,0" for i in range(3)],
        *[f"2026-09-30 09:{30 + i:02d},0,0,0,0,0,200.0,0" for i in range(3)],
    ]
    with patch("SayuStock.utils.stock.utils.get_adjusted_date", return_value=datetime(2026, 10, 7, 10, 0)):
        amt, d_amt, actual_date = calculate_difference(trends)
    assert amt == 600.0 and d_amt == 300.0 and actual_date == datetime(2026, 9, 30)


def test_okx_parse_kline_intraday_and_index() -> None:
    """OKX candle → K 线、分时、盘口与指数行情解析。"""
    sample = [
        ["1722470400000", "60000", "61000", "59500", "60500", "10", "0", "600000"],
        ["1722470460000", "60500", "61200", "60400", "61000", "12", "0", "732000"],
        ["1722470520000", "61000", "61500", "60800", "61200", "8", "0", "489600"],
    ]
    bars = candles_to_bars(sample)
    assert len(bars) == 3 and bars[0].open == 60000.0 and bars[-1].close == 61200.0
    kl = build_kline_series("BTC-USDT", sample, KlinePeriod.D1)
    assert not is_market_error(kl) and kl.symbol.exchange == "OKX" and len(kline_to_em_dict(kl)["data"]["klines"]) == 3

    intr = build_intraday_series("BTC-USDT", sample)
    assert not is_market_error(intr) and intr.quote is not None and intr.quote.price == 61200.0
    assert len(quote_with_intraday_to_em(intr)["trends"]) == 3

    iq = quote_from_index_ticker("BTC-USD", price=100.0, open_24h=90.0, open_utc8=95.0)
    assert iq.prev_close == 95.0 and iq.change_pct is not None


def test_sina_parse_symbols_quotes_kline_and_breadth() -> None:
    """新浪北交所/美股符号、hq/K线/分时、概念资金流与涨跌停阈值归档。"""
    assert sina_symbol_from_secid("0.920000") == "bj920000"
    assert sina_symbol_from_secid("0.000001") == "sz000001"
    assert sina_symbol_from_secid("105.QQQ") == "gb_qqq"
    assert sina_symbol_from_secid("100.NDX") == "gb_ixic"
    assert sina_symbol_from_secid("116.03900") == "rt_hk03900" and sina_quote_only("116.03900")
    assert sina_symbol_from_secid("122.XAU") == "hf_XAU" and not sina_quote_only("122.XAU")
    assert sina_global_futures_symbol("122.XAU") == "XAU"

    hk_hq = (
        "GREENTOWN CHINA,绿城中国,4.600,4.600,4.945,4.600,4.850,0.250,5.435,4.850,4.860,"
        "53014022.500,10946000,144.576,0.000,6.500,3.800,2026/12/10,13:52:10,100,0,0,0,0,0"
    )
    qhk = parse_hq_line_hk_stock(hk_hq, symbol=_sym("116.03900", "绿城中国", sec_type="港股"))
    assert not is_market_error(qhk) and qhk.price == 4.85 and qhk.volume == 10946000.0
    assert qhk.amount == 53014022.5 and qhk.pe == 144.576 and qhk.as_of == datetime(2026, 12, 10, 13, 52, 10)

    gf_minline = parse_global_futures_minline(
        {
            "minLine_1d": [
                [
                    "2026-12-10",
                    "3832.580",
                    "LIFFE",
                    "",
                    "07:00",
                    "3825.010",
                    "0",
                    "0",
                    "3830.393",
                    "2026-12-10 07:00:00",
                ],
                ["07:01", "3827.950", "0", "0", "3828.284", "2026-12-10 07:01:00"],
            ]
        },
        symbol=_sym("122.XAU", "伦敦金", sec_type="现货"),
        quote=None,
    )
    assert isinstance(gf_minline, IntradaySeries) and gf_minline.ref_close == 3832.58
    assert len(gf_minline.points) == 2 and gf_minline.points[-1].ts == datetime(2026, 12, 10, 7, 1)
    assert gf_minline.points[-1].avg_price == pytest.approx(3828.284)

    gf_daily = parse_global_futures_daily(
        [
            {
                "date": "2026-12-10",
                "open": "3834.670",
                "high": "3842.700",
                "low": "3754.280",
                "close": "3786.770",
                "volume": "0",
            }
        ],
        symbol=_sym("122.XAU", "伦敦金", sec_type="现货"),
        period=KlinePeriod.D1,
        limit=10,
    )
    assert not is_market_error(gf_daily) and gf_daily.bars[0].close == 3786.77
    gf_mink = parse_global_futures_mink(
        [{"d": "2026-12-10 13:55:00", "o": "3778.250", "h": "3780.860", "l": "3778.250", "c": "3780.860", "v": "0"}],
        symbol=_sym("122.XAU", "伦敦金", sec_type="现货"),
        period=KlinePeriod.M5,
        limit=10,
    )
    assert not is_market_error(gf_mink) and gf_mink.bars[0].ts == datetime(2026, 12, 10, 13, 55)

    hq = (
        "贵州茅台,1262.990,1266.980,1257.120,1265.880,1256.100,1257.120,1257.130,"
        "2489087,3135849108.000,831,1257.120,200,1257.110,100,1257.080,200,1257.060,"
        "200,1257.050,100,1257.130,200,1257.240,100,1257.280,1600,1258.000,100,"
        "1258.280,2026-09-18,15:34:59,00"
    )
    q = parse_hq_line(hq, symbol=_sym())
    assert not is_market_error(q) and q.price == 1257.12 and q.prev_close == 1266.98

    us_hq = (
        "阿里巴巴,110.8000,-4.74,2026-09-24 16:08:34,-5.5100,112.0000,112.2800,110.5910,"
        "191.6200,91.9900,12223741,9314764,275407096431,6.41,17.290000,0.00,0.00,0.00,0.00,"
        "2485623614,40,112.2500,1.31,1.45,Sep 24 04:08AM EDT,Sep 23 04:03PM EDT,116.3100,"
        "157210,1,2026,1360968048.1589,113.1800,111.9700,17657831.0876,112.0800,110.8000"
    )
    qu = parse_hq_line_us(us_hq, symbol=_sym("106.BABA", "阿里巴巴", sec_type="美股"))
    assert not is_market_error(qu) and qu.prev_close == 116.31 and qu.as_of is None
    assert qu.ext_session == "盘前" and qu.ext_price == 112.25 and qu.ext_change_pct == 1.31

    us_night_hq = (
        "英伟达,138.8100,-7.81,2026-12-07 15:38:35,-11.7600,140.0500,141.1800,136.5100,"
        "243.1200,124.2500,345830898,367659043,3345321000000,9.34,14.860000,0.00,2.37,0.00,0.00,"
        "24100000000,69,137.0300,-1.28,-1.78,Dec 07 02:38AM EST,Dec 04 04:00PM EST,150.5700,"
        "0,1,2026,48066171572.9635"
    )
    qn = parse_hq_line_us(us_night_hq, symbol=_sym("105.NVDA", "英伟达", sec_type="美股"))
    assert not is_market_error(qn) and qn.ext_session == "夜盘"
    assert qn.ext_price == 137.03 and qn.ext_change_pct == -1.28 and qn.ext_change_amount == -1.78

    us_idx_hq = (
        "纳斯达克,24186.7792,-2.37,2026-12-05 09:16:16,-586.2402,24379.6612,24531.2175,24063.1336,"
        "27722.7480,20690.2500,7696230755,7912733667,0,0.00,--,0.00,0.00,0.00,0.00,0,0,0.0000,"
        "0.00,0.00,,Dec 04 05:15PM EST,24773.0194,0,1,2026,0.0000"
    )
    qi = parse_hq_line_us(us_idx_hq, symbol=_sym("100.NDX", "纳斯达克", sec_type="指数"))
    assert not is_market_error(qi) and qi.ext_session is None and qi.ext_price is None

    # 常规盘中 parts[25] 晚于残留的盘前 parts[24]：必须清空过期延展价
    us_reg_hq = us_night_hq.replace("Dec 07 02:38AM EST,Dec 04 04:00PM EST", "Dec 07 09:29AM EST,Dec 07 10:30AM EST")
    q_reg = parse_hq_line_us(us_reg_hq, symbol=_sym("105.NVDA", "英伟达", sec_type="美股"))
    assert not is_market_error(q_reg) and q_reg.ext_session is None and q_reg.ext_price is None

    # 周五 20:00 ET 盘后收尾、16:03 收盘集合竞价补单、跨年 Jan 02 盘前
    us_fri_close = us_night_hq.replace("Dec 07 02:38AM EST,Dec 04 04:00PM EST", "Dec 04 08:00PM EST,Dec 04 04:00PM EST")
    q_fri = parse_hq_line_us(us_fri_close, symbol=_sym("105.NVDA", "英伟达", sec_type="美股"))
    assert not is_market_error(q_fri) and q_fri.ext_session == "盘后"

    us_after_auc = us_night_hq.replace("Dec 07 02:38AM EST,Dec 04 04:00PM EST", "Dec 07 04:02PM EST,Dec 07 04:03PM EST")
    q_auc = parse_hq_line_us(us_after_auc, symbol=_sym("105.NVDA", "英伟达", sec_type="美股"))
    assert not is_market_error(q_auc) and q_auc.ext_session == "盘后"

    us_ny_pre = us_night_hq.replace(
        "Dec 07 02:38AM EST,Dec 04 04:00PM EST,150.5700,0,1,2026",
        "Jan 02 04:08AM EST,Dec 31 04:00PM EST,150.5700,0,1,2027",
    )
    q_ny = parse_hq_line_us(us_ny_pre, symbol=_sym("105.NVDA", "英伟达", sec_type="美股"))
    assert not is_market_error(q_ny) and q_ny.ext_session == "盘前"

    # 23/5 夜盘跨美东午夜切日：美东 20:00–23:59 与次日 00:00–16:00 归属同一交易日
    mink_rows = [
        {
            "d": "2026-12-06 20:05:00",
            "o": "137.0",
            "h": "137.5",
            "l": "136.8",
            "c": "137.2",
            "v": "1000",
            "a": "137200",
        },
        {
            "d": "2026-12-07 02:30:00",
            "o": "137.2",
            "h": "137.4",
            "l": "136.9",
            "c": "137.0",
            "v": "1500",
            "a": "205500",
        },
        {
            "d": "2026-12-07 09:30:00",
            "o": "137.0",
            "h": "138.0",
            "l": "136.9",
            "c": "137.8",
            "v": "5000",
            "a": "689000",
        },
    ]
    us_mink = parse_us_mink_intraday(
        mink_rows,
        symbol=_sym("105.NVDA", "英伟达", sec_type="美股"),
        quote=qn,
        today=date(2026, 12, 7),
    )
    assert not is_market_error(us_mink) and len(us_mink.points) == 3

    # 末时刻标注的 20:00:00 盘后收尾 bar 仍归当日，不得把周五整日截空成 1 根
    fri_rows = [
        {
            "d": "2026-12-04 16:00:00",
            "o": "138.0",
            "h": "139.0",
            "l": "137.8",
            "c": "138.8",
            "v": "1000",
            "a": "138800",
        },
        {"d": "2026-12-04 19:59:00", "o": "138.5", "h": "138.6", "l": "138.2", "c": "138.4", "v": "500", "a": "69200"},
        {"d": "2026-12-04 20:00:00", "o": "138.4", "h": "138.5", "l": "138.3", "c": "138.5", "v": "300", "a": "41550"},
    ]
    fri_mink = parse_us_mink_intraday(
        fri_rows,
        symbol=_sym("105.NVDA", "英伟达", sec_type="美股"),
        quote=q_fri,
        today=date(2026, 12, 5),
    )
    assert not is_market_error(fri_mink) and len(fri_mink.points) == 3

    daily = [
        {
            "day": "2026-09-18",
            "open": "1262.99",
            "high": "1265.88",
            "low": "1256.10",
            "close": "1257.12",
            "volume": "2489087",
        }
    ]
    assert not is_market_error(parse_kline_rows(daily, symbol=_sym(), period=KlinePeriod.D1))
    us_daily = [
        {
            "d": "2026-09-22",
            "o": "740.98",
            "h": "748.35",
            "l": "740.93",
            "c": "747.46",
            "v": "40128826",
            "a": "29927400000",
        },
        {
            "d": "2026-09-23",
            "o": "746.97",
            "h": "747.13",
            "l": "738.19",
            "c": "741.21",
            "v": "33191773",
            "a": "24601000000",
        },
    ]
    assert not is_market_error(
        parse_us_daily_rows(us_daily, symbol=_sym("105.QQQ", "QQQ"), period=KlinePeriod.D1, limit=2)
    )
    assert not is_market_error(
        parse_minline_rows(
            [{"m": "09:30:00", "v": "43000", "p": "1259.19", "avg_p": "1260.923"}],
            symbol=_sym(),
            quote=None,
            trade_date="2026-09-18",
        )
    )
    sina_idx = parse_minline_rows(
        [{"m": "09:30:00", "v": "1369227500", "p": "3627.159", "avg_p": "3628.093", "lx": "3633.963"}],
        symbol=SymbolRef("000001", "上证指数", AssetClass.INDEX, "SSE", "1.000001", "指数"),
        quote=None,
        trade_date="2026-12-17",
    )
    assert not is_market_error(sina_idx) and sina_idx.points[0].avg_price == pytest.approx(3633.963)
    sina_hs300 = parse_minline_rows(
        [{"m": "09:30:00", "v": "105811071", "p": "3999.251", "avg_p": "4005.228"}],
        symbol=SymbolRef("000300", "沪深300", AssetClass.INDEX, "SSE", "1.000300", "指数"),
        quote=None,
        trade_date="2026-12-17",
    )
    assert not is_market_error(sina_hs300) and sina_hs300.points[0].avg_price == pytest.approx(3999.251)

    fljk = {
        "gn_cxy": "gn_cxy,创新药,52,35.11,1.28,3.622,300266423,53116148987,sh688185,20.005,90.20,8.900,康希诺",
        "gn_bdt": "gn_bdt,半导体,120,42.50,2.10,4.820,510000000,98200000000,sh688256,11.200,520.0,52.0,寒武纪",
    }
    snap = parse_industry_summary(fljk, kind=BoardKind.CONCEPT, title="概念板块")
    assert not is_market_error(snap) and snap.rows[0].lead_name == "寒武纪"
    from SayuStock.utils.market.adapters.sina.parse import parse_board_rank_summary
    from SayuStock.utils.market.adapters.eastmoney.parse_rank import RANK_SPECS_INTERNAL, parse_rank_payload

    sina_board_rank = parse_board_rank_summary(fljk, rank_by=RankBy.AMOUNT, high_first=True, limit=2, scope="概念板块")
    assert not is_market_error(sina_board_rank) and sina_board_rank.scope == "概念板块"
    assert [r.name for r in sina_board_rank.rows] == ["半导体", "创新药"]
    assert sina_board_rank.rows[0].lead_name == "寒武纪" and sina_board_rank.rows[0].lead_change_pct == 11.2
    sina_board_bot = parse_board_rank_summary(
        {**fljk, "gn_zero": "gn_zero,零成交,1,10.0,0,0,0,0,sh600000,0,10,0,占位"},
        rank_by=RankBy.AMOUNT,
        high_first=False,
        limit=2,
        scope="概念板块",
        require_positive_metric=True,
    )
    assert not is_market_error(sina_board_bot) and [r.name for r in sina_board_bot.rows] == ["创新药", "半导体"]
    em_board_rank = parse_rank_payload(
        {
            "data": {
                "diff": [
                    {
                        "f12": "BK9999",
                        "f13": 90,
                        "f14": "停牌零额",
                        "f2": 100.0,
                        "f3": 0.0,
                        "f5": 0,
                        "f6": 0.0,
                        "f8": 0.0,
                    },
                    {
                        "f12": "BK1036",
                        "f13": 90,
                        "f14": "半导体",
                        "f2": 1480.2,
                        "f3": 4.15,
                        "f5": 6500000,
                        "f6": 1.18e11,
                        "f8": 3.42,
                        "f128": "寒武纪-U",
                        "f136": 9.81,
                    },
                ]
            }
        },
        spec=RANK_SPECS_INTERNAL[RankBy.AMOUNT],
        high_first=False,
        limit=5,
        allow_any_code=True,
        scope="行业板块",
        require_positive_metric=True,
    )
    assert not is_market_error(em_board_rank) and em_board_rank.scope == "行业板块"
    assert len(em_board_rank.rows) == 1 and em_board_rank.rows[0].secid == "90.BK1036"
    assert em_board_rank.rows[0].lead_name == "寒武纪-U"
    menu = industry_menu(fljk)
    assert not is_market_error(menu) and menu["创新药"] == "gn_cxy"
    mf = parse_money_flow_rank(
        [
            {
                "symbol": "sz002402",
                "name": "江淮汽车",
                "trade": "41.83",
                "changeratio": "0.05492",
                "amount": "1",
                "netamount": "1196600000",
            }
        ],
        rank_by=RankBy.MAIN_INFLOW,
        high_first=True,
        limit=5,
    )
    assert not is_market_error(mf) and mf.rows[0].change_pct == 5.492
    assert _limit_threshold_pct("688001") == 20.0 and _limit_threshold_pct("920000") == 30.0
    b_bar = parse_breadth_rows(
        [
            {
                "code": "000911",
                "name": "*ST广糖",
                "trade": "5.40",
                "changepercent": 9.98,
                "settlement": "4.91",
                "volume": 1,
            },
            {
                "code": "688265",
                "name": "南模生物",
                "trade": "64.98",
                "changepercent": 19.867,
                "settlement": "54.21",
                "volume": 1,
            },
        ]
    )
    assert not is_market_error(b_bar) and counts_of(b_bar)["涨停"] == 1 and counts_of(b_bar)["5~10"] == 1
    mt = parse_turnover_quotes(
        [
            Quote(
                symbol=_sym("1.000001"),
                price=1.0,
                open=None,
                high=None,
                low=None,
                prev_close=1.0,
                change_pct=0.0,
                change_amount=0.0,
                volume=None,
                amount=500.0,
                turnover_rate=None,
                pe=None,
                pb=None,
                market_cap=None,
                float_market_cap=None,
                industry=None,
                limit_up=None,
                limit_down=None,
                as_of=datetime(2026, 9, 30, 15, 0),
            )
        ]
    )
    assert isinstance(mt, MarketTurnover) and mt.amount == 500.0 and mt.prev_amount is None


def test_etf_disclosure_empty_page_and_shenzhen_creation_basket() -> None:
    from datetime import date

    from SayuStock.utils.market.adapters.etf_basket import (
        HolderPage,
        CreationBasket,
        parse_holder_page,
        parse_creation_basket,
    )

    day = date(2026, 11, 17)
    assert parse_holder_page({"success": True, "pages": 0, "data": []}, day) == HolderPage((), 0)
    assert isinstance(parse_holder_page({"success": True, "pages": 4, "data": []}, day), str)
    xml = b"""<PCF><SecurityID>159843</SecurityID><TradingDay>20261117</TradingDay><TotalRecordNum>3</TotalRecordNum>
    <Item><UnderlyingSecurityID>600519</UnderlyingSecurityID><UnderlyingSecurityIDSource>101</UnderlyingSecurityIDSource>
    <ComponentShare>300</ComponentShare></Item>
    <Item><UnderlyingSecurityID>000001</UnderlyingSecurityID><UnderlyingSecurityIDSource>102</UnderlyingSecurityIDSource>
    <ComponentShare>200</ComponentShare></Item>
    <Item><UnderlyingSecurityID>159900</UnderlyingSecurityID><ComponentShare>0</ComponentShare></Item></PCF>"""
    basket = parse_creation_basket(xml, "159843", day)
    assert isinstance(basket, CreationBasket)
    assert [(stock.symbol, stock.quantity) for stock in basket.stocks] == [("sh600519", 300), ("sz000001", 200)]
    assert not basket.zero_stocks
    assert isinstance(parse_creation_basket(xml, "159862", day), str)


def test_etf_keeps_tracked_index_distinct_from_benchmark() -> None:
    from SayuStock.utils.market.adapters.etf_basket import parse_tracked_index

    tracked = "<th>跟踪标的</th><td><a>细分食品</a></td>"
    benchmark = "<th>业绩比较基准</th><td>中证细分食品饮料产业主题指数收益率</td>"
    assert parse_tracked_index(tracked + benchmark) == "细分食品"
    assert parse_tracked_index(tracked + benchmark.replace("细分食品饮料产业主题", "白酒")) == "细分食品"
    assert parse_tracked_index(benchmark) == ""


def test_tencent_parse_qt_kline_and_ndays() -> None:
    """腾讯符号映射、qt A股/美股/全天候解析、K 线及分钟拼五日分时。"""
    assert tencent_symbol_from_secid("0.920000") == "bj920000"
    assert tencent_symbol_from_secid("100.NDX") == "usIXIC"
    assert tencent_symbol_from_secid("116.03900") == "hk03900"
    assert is_tencent_hk_stock("hk03900") and not is_tencent_hk_stock("hkHSI")
    assert tencent_symbol_from_secid("2.932000") is None and tencent_quote_only("122.XAU")
    assert {m.group("sym") for m in _QT_RE.finditer('v_hf_XAU="4190";v_sh600519="1~a";')} == {"hf_XAU", "sh600519"}

    qt_cn = "~".join(
        ["1", "贵州茅台", "600519", "1257.12", "1266.98", "1262.99", "24891", "12061", "12829"]
        + ["0"] * 20
        + [
            "",
            "20260918161436",
            "-9.86",
            "-0.78",
            "1265.88",
            "1256.10",
            "",
            "24891",
            "313585",
            "0.20",
            "19.30",
            "",
            "1265.88",
            "1256.10",
            "0.77",
            "15715.03",
            "15715.03",
            "6.25",
            "1393.68",
            "1140.28",
        ]
    )
    qc = parse_qt_line(qt_cn, symbol=_sym())
    assert not is_market_error(qc) and qc.volume == 2489100.0 and qc.amount == 3135850000.0 and qc.pb == 6.25
    assert parse_qt_line(qt_cn, symbol=_sym(), require_price=True) == qc
    missing = qt_cn.replace("~1257.12~", "~0~", 1)
    fallback = parse_qt_line(missing, symbol=_sym())
    assert not is_market_error(fallback) and fallback.price == 1266.98
    assert is_market_error(parse_qt_line(missing, symbol=_sym(), require_price=True))
    assert is_market_error(parse_qt_line(qt_cn, symbol=_sym("1.600887"), require_price=True))

    qt_us = "~".join(
        ["200", "阿里巴巴", "BABA.N", "110.80", "116.31", "112.00", "12223741", "0", "0"]
        + ["0"] * 20
        + [
            "",
            "2026-09-23 16:07:51",
            "-5.51",
            "-4.74",
            "112.28",
            "110.59",
            "USD",
            "12223741",
            "1359611049",
            "0.49",
            "25.33",
            "",
            "17.38",
            "1:8",
            "1.45",
            "2705.6",
            "2754.0",
        ]
    )
    qu = parse_qt_line_us(qt_us, symbol=_sym("106.BABA", "阿里巴巴"))
    assert not is_market_error(qu) and qu.pb == 1.45 and qu.as_of is None

    assert isinstance(
        parse_qt_line_hk(
            "100~恒生~HSI~24210.94~23785.79~23941.26~"
            + "~".join(["0"] * 24)
            + "~2026/10/09 14:15:52~425.15~1.79~24224.05~23941.26",
            symbol=_sym("100.HSI", "恒生"),
        ),
        Quote,
    )
    assert isinstance(
        parse_qt_line_hf(
            "4190.83,1.39,4190.83,4191.18,4207.46,4130.90,14:29:00,4133.46,4134.26,0,0,0,2026-10-09,伦敦金",
            symbol=_sym("122.XAU", "XAU"),
        ),
        Quote,
    )
    assert isinstance(
        parse_qt_line_fx(
            "310~美元日元~USDJPY~158.20~0~20261009143020~157.82~157.82~158.21~157.75~0~0~0.50~0.32",
            symbol=_sym("119.USDJPY", "JPY"),
        ),
        Quote,
    )

    kl = parse_tencent_kline_payload(
        {
            "code": 0,
            "data": {"sh600519": {"qfqday": [["2026-09-18", "1262.99", "1257.12", "1265.88", "1256.10", "24891"]]}},
        },
        symbol=_sym(),
        tencent_symbol="sh600519",
        period=KlinePeriod.D1,
        unit="day",
        adjusted=True,
    )
    assert not is_market_error(kl) and kl.bars[0].volume == 2489100.0

    # 688 K 线量单位同为股（2026-11-26 实盘：日量 7438663 与 m5 合计、盘口量完全一致）
    kl688 = parse_tencent_kline_payload(
        {
            "code": 0,
            "data": {"sh688001": {"qfqday": [["2026-11-26", "31.52", "30.75", "32.25", "30.01", "7438663"]]}},
        },
        symbol=_sym("1.688001", "华兴源创"),
        tencent_symbol="sh688001",
        period=KlinePeriod.D1,
        unit="day",
        adjusted=True,
    )
    assert not is_market_error(kl688) and kl688.bars[0].volume == 7438663.0

    fdays_payload = {
        "code": 0,
        "data": {
            "sh517900": {
                "data": [
                    {
                        "date": "20261126",
                        "prec": "1.658",
                        "data": ["0930 1.655 393 65042.00", "1430 1.681 1000 166000.00"],
                    },
                    {
                        "date": "20261125",
                        "prec": "1.661",
                        "data": [
                            "0930 1.661 714 118595.00",
                            "1500 1.658 125363 20719903.00",
                            "1530 1.658 125373 20721561.00",
                        ],
                    },
                    {"date": "20261124", "prec": "1.663", "data": ["0930 1.660 200 33200.00"]},
                    {"date": "20261123", "prec": "1.676", "data": ["0930 1.678 525 88095.00"]},
                    {"date": "20261120", "prec": "1.674", "data": ["0930 1.670 415 69305.00"]},
                ]
            }
        },
    }
    fdays = parse_fdays_payload(fdays_payload, symbol=_sym("1.517900", "ETF"), tencent_symbol="sh517900", quote=None)
    assert isinstance(fdays, IntradaySeries)
    assert fdays.ndays == 5 and fdays.ref_close == 1.674
    assert fdays.points[0].ts == datetime(2026, 11, 20, 9, 30)
    assert fdays.points[-1].ts == datetime(2026, 11, 26, 14, 30)
    assert all((p.ts.hour, p.ts.minute) <= (15, 0) for p in fdays.points)
    assert fdays.points[-1].amount == pytest.approx(100958.0)

    bse_fdays = parse_fdays_payload(
        {
            "code": 0,
            "data": {
                "bj920002": {
                    "data": [
                        {"date": "20261126", "prec": "42.65", "data": ["0930 42.67 100"]},
                        {"date": "20261125", "prec": "45.83", "data": ["0930 43.00 200"]},
                    ]
                }
            },
        },
        symbol=_sym("0.920002", "北交所样本"),
        tencent_symbol="bj920002",
        quote=None,
    )
    assert isinstance(bse_fdays, IntradaySeries) and bse_fdays.ndays == 2 and bse_fdays.ref_close == 45.83
    assert all(p.amount == 0.0 for p in bse_fdays.points)

    one_day_only = parse_fdays_payload(
        {"code": 0, "data": {"sh517900": {"data": [{"date": "20261126", "prec": "1.658", "data": ["0930 1.655 10"]}]}}},
        symbol=_sym("1.517900", "ETF"),
        tencent_symbol="sh517900",
        quote=None,
    )
    assert is_market_error(one_day_only) and one_day_only.code == "empty"

    # 科创板 688 量单位为股（2026-11-26 实盘核验）：分时累计量不再 ×100，
    # 且 均价=累计额/累计量 必须落在价格量级；主板仍为手
    kx_fdays = parse_fdays_payload(
        {
            "code": 0,
            "data": {
                "sh688001": {
                    "data": [
                        {"date": "20261126", "prec": "30.98", "data": ["0930 31.52 48713 1535434.00"]},
                        {"date": "20261125", "prec": "31.20", "data": ["0930 31.10 9000 280000.00"]},
                    ]
                }
            },
        },
        symbol=_sym("1.688001", "华兴源创"),
        tencent_symbol="sh688001",
        quote=None,
    )
    assert isinstance(kx_fdays, IntradaySeries)
    assert kx_fdays.points[-1].volume == pytest.approx(48713.0)
    assert kx_fdays.points[-1].avg_price == pytest.approx(31.52, abs=0.01)

    minute688 = parse_minute_payload(
        {
            "code": 0,
            "data": {"sh688001": {"data": {"data": ["0930 31.52 48713 1535434.00", "0931 31.60 49000 1549000.00"]}}},
        },
        symbol=_sym("1.688001", "华兴源创"),
        tencent_symbol="sh688001",
        quote=None,
        trade_date="2026-11-26",
    )
    assert isinstance(minute688, IntradaySeries)
    assert minute688.points[0].volume == pytest.approx(48713.0)
    assert minute688.points[0].avg_price == pytest.approx(31.52, abs=0.01)

    minute519 = parse_minute_payload(
        {"code": 0, "data": {"sh600519": {"data": {"data": ["0930 1470.00 555 81585000.00"]}}}},
        symbol=_sym(),
        tencent_symbol="sh600519",
        quote=None,
        trade_date="2026-11-26",
    )
    assert isinstance(minute519, IntradaySeries)
    assert minute519.points[0].volume == pytest.approx(55500.0)
    assert minute519.points[0].avg_price == pytest.approx(1470.0, abs=0.01)

    minute_idx = parse_minute_payload(
        {"code": 0, "data": {"sh000001": {"data": {"data": ["0930 3627.66 3700071 5023672554.20"]}}}},
        symbol=SymbolRef("000001", "上证指数", AssetClass.INDEX, "SSE", "1.000001", "指数"),
        tencent_symbol="sh000001",
        quote=None,
        trade_date="2026-12-17",
    )
    assert isinstance(minute_idx, IntradaySeries) and minute_idx.points[0].avg_price == pytest.approx(3627.66)

    qt688 = parse_qt_line(qt_cn.replace("600519", "688001"), symbol=_sym("1.688001", "华兴源创"))
    assert not is_market_error(qt688) and qt688.volume == 24891.0

    # 港股个股（116.*）：量=股、额=港元、换手=[59]、PE=[57]、PB=[58]、五日分时延至 16:00
    qt_hk = "~".join(
        ["100", "绿城中国", "03900", "4.910", "4.600", "4.600"]
        + ["0"] * 24
        + [
            "2026/12/10 13:36:41",
            "0.310",
            "6.74",
            "4.945",
            "4.600",
            "4.910/10540500/51037577.500",
            "10540500.0",
            "51037577.500",
            "0",
            "-189.33",
            "",
            "",
            "",
            "",
            "124.51",
            "124.51",
        ]
        + [""] * 11
        + ["-189.33", "0.31", "0.42"]
    )
    qhk_tx = parse_qt_line_hk_stock(qt_hk, symbol=_sym("116.03900", "绿城中国", sec_type="港股"))
    assert not is_market_error(qhk_tx) and qhk_tx.volume == 10540500.0 and qhk_tx.amount == 51037577.5
    assert qhk_tx.turnover_rate == 0.42 and qhk_tx.pe == -189.33 and qhk_tx.pb == 0.31
    assert qhk_tx.as_of == datetime(2026, 12, 10, 13, 36, 41)

    hk_min = parse_minute_payload(
        {"code": 0, "data": {"hk03900": {"data": {"data": ["0930 4.600 500 2300.000"]}}}},
        symbol=_sym("116.03900", "绿城中国", sec_type="港股"),
        tencent_symbol="hk03900",
        quote=None,
        trade_date="2026-12-10",
    )
    assert isinstance(hk_min, IntradaySeries) and hk_min.points[0].volume == pytest.approx(500.0)
    assert hk_min.points[0].avg_price == pytest.approx(4.60, abs=0.01)

    hk_fdays = parse_fdays_payload(
        {
            "code": 0,
            "data": {
                "hk03900": {
                    "data": [
                        {
                            "date": "20261210",
                            "prec": "4.600",
                            "data": ["0930 4.600 500 2300.0", "1600 4.910 1000 4800.0"],
                        },
                        {
                            "date": "20261209",
                            "prec": "4.550",
                            "data": ["0930 4.560 300 1368.0", "1600 4.600 800 3660.0"],
                        },
                    ]
                }
            },
        },
        symbol=_sym("116.03900", "绿城中国", sec_type="港股"),
        tencent_symbol="hk03900",
        quote=None,
    )
    assert isinstance(hk_fdays, IntradaySeries) and hk_fdays.points[-1].ts == datetime(2026, 12, 10, 16, 0)
    assert hk_fdays.points[-1].volume == pytest.approx(500.0)

    hk_kl = parse_tencent_kline_payload(
        {
            "code": 0,
            "data": {
                "hk03900": {
                    "qfqday": [
                        ["2026-11-27", "4.510", "4.790", "4.845", "4.510", "4643169.000", {}, "0.180", "2207.551"]
                    ]
                }
            },
        },
        symbol=_sym("116.03900", "绿城中国", sec_type="港股"),
        tencent_symbol="hk03900",
        period=KlinePeriod.D1,
        unit="day",
        adjusted=True,
    )
    assert not is_market_error(hk_kl) and hk_kl.bars[0].volume == pytest.approx(4643169.0)
    assert hk_kl.bars[0].turnover_rate == pytest.approx(0.18) and hk_kl.bars[0].amount == pytest.approx(22075510.0)


def test_ths_parse_snapshot_bars_and_errors() -> None:
    """同花顺符号映射、快照与历史日 K 解析、envelope 错误码分类。"""
    assert ths_symbol_from_secid("1.600519", AssetClass.EQUITY) == ("600519.SH", "stock")
    assert ths_symbol_from_secid("1.000300", AssetClass.EQUITY) == ("000300.SH", "index")
    assert ths_symbol_from_secid("105.QQQ", AssetClass.EQUITY) is None

    q = parse_snapshot_item(
        {
            "thscode": "600519.SH",
            "volume": 2636630,
            "turnover": 3260057900,
            "last_price": 1235.58,
            "price_change": -8.3,
            "price_change_ratio_pct": -0.667,
            "open_price": 1244.6,
            "high_price": 1245.87,
            "low_price": 1230.88,
            "prev_price": 1243.88,
        },
        symbol=_sym(),
        timestamp_ms=1790676533000,
    )
    assert not is_market_error(q) and q.price == 1235.58 and q.volume == 2636630.0
    bars = parse_historical_bars(
        {
            "item": [
                {
                    "date_ms": 1753632000000,
                    "volume": 3858632.0,
                    "turnover": 5560966385.77,
                    "open_price": 1401.0,
                    "high_price": 1403.0,
                    "low_price": 1384.0,
                    "close_price": 1386.6,
                }
            ]
        }
    )
    assert len(bars) == 1 and (bars[0].ts.year, bars[0].ts.month, bars[0].ts.day) == (2025, 7, 28)
    assert ths_client._envelope_error(2003, "bad key").code == "network"
    assert ths_client._envelope_error(3001, "missing").code == "unsupported"
    assert ths_client._envelope_error(3002, "wait").code == "empty"
    assert ths_client._envelope_error(1002, "bad code").code == "parse"


def test_tiantian_fund_route_search_nav_and_quote() -> None:
    """天天基金场外路由、搜索、单位净值日 K 与盘口解析。"""
    assert maybe_otc_fund_query("720001") and not maybe_otc_fund_query("510300")
    assert extract_fund_code("150.720001") == "720001" and extract_fund_code("财通") is None

    search_raw = _load("tiantian_search_720001.json")
    nav_raw = _load("tiantian_nav_720001.json")
    assert isinstance(search_raw, dict) and isinstance(nav_raw, dict)
    hit = parse_search_payload(search_raw, "720001")
    assert hit is not None and hit.code == "720001" and hit.unit_nav == 14.081

    symbol = make_fund_symbol("720001", "财通价值动量混合A", "混合型-灵活")
    series = parse_nav_rows(
        nav_raw["Datas"], symbol=symbol, period=KlinePeriod.D1_YEAR, start=date(2026, 8, 26), end=date(2026, 9, 1)
    )
    assert not is_market_error(series) and is_otc_fund_series(series) and len(series.bars) == 5
    assert len(kline_to_cn_df(series)) == 5

    q = quote_from_nav_rows(symbol, hit, nav_raw["Datas"])
    assert q.price == 14.081 and q.change_pct == -3.44


def test_ipo_calendars_parse_and_render() -> None:
    """IPO 阶段判断、东财/纳斯达克/AAStocks 解析、渲染数据/HTML 与播报文本。"""
    assert (
        IpoEvent(market=IpoMarket.CN, code="1", name="n", apply_date=date(2026, 9, 28)).stage_on(date(2026, 9, 21))
        == IpoStage.APPLY
    )
    assert (
        IpoEvent(market=IpoMarket.HK, code="2", name="n", listing_date=date(2026, 9, 21)).stage_on(date(2026, 9, 21))
        == IpoStage.LISTED
    )

    cn_pending = parse_ipo_apply_payload(_load("ipo_apply_cn.json"))
    cn_listed = parse_ipo_apply_payload(_load("ipo_apply_cn_listed.json"))
    hk_clist = parse_ipo_clist_payload(_load("ipo_clist_hk.json"), IpoMarket.HK)
    us_clist = parse_ipo_clist_payload(_load("ipo_clist_us.json"), IpoMarket.US)
    nasdaq = parse_nasdaq_calendar(_load("ipo_nasdaq_202609.json"))
    assert isinstance(cn_pending, list) and {e.code: e for e in cn_pending}["920157"].board == "北交所"
    assert isinstance(cn_listed, list) and {e.code: e for e in cn_listed}["601091"].raise_yi == pytest.approx(13.652911)
    assert isinstance(hk_clist, list) and "83599" not in {e.code for e in hk_clist}
    assert (
        isinstance(us_clist, list) and "XIIIW" not in {e.code for e in us_clist} and "EMI" in {e.code for e in us_clist}
    )
    assert isinstance(nasdaq, list) and {e.code: e for e in nasdaq}["HYACU"].currency == "USD"

    assert (
        len(
            dedupe_ipo_events(
                [
                    IpoEvent(market=IpoMarket.US, code="BMB", name="Bamboo", issue_price_text="18.00-20.00"),
                    IpoEvent(market=IpoMarket.US, code="bmb", name="Bamboo", issue_price=19.0),
                ]
            )
        )
        == 1
    )
    assert parse_ipo_market_filter("a股 港股") == [IpoMarket.CN, IpoMarket.HK]
    assert months_for_window(date(2026, 12, 30)) == ["2026-12", "2027-01"]

    main_ex = parse_mainpage((FIX / "aastocks_mainpage.html").read_text(encoding="utf-8"))
    up_ex = parse_upcoming((FIX / "aastocks_upcoming.html").read_text(encoding="utf-8"))
    assert main_ex["09607"].name == "彤程新材料" and "09607" in up_ex
    assert len(hk_ipo_events_from_extras(main_ex)) > 0

    events = [
        IpoEvent(
            market=IpoMarket.CN,
            code="301569",
            name="联亚药业",
            apply_date=date(2026, 9, 22),
            listing_date=date(2026, 10, 10),
            board="创业板",
        ),
        IpoEvent(
            market=IpoMarket.CN,
            code="601091",
            name="沈鼓集团",
            apply_date=date(2026, 9, 8),
            listing_date=date(2026, 9, 20),
            first_day_change=373.8,
        ),
        IpoEvent(
            market=IpoMarket.HK,
            code="06727",
            name="星环科技",
            listing_date=date(2026, 9, 21),
            first_day_change=-9.18,
            oversubscription=72.9,
            issue_price=49.0,
            currency="HKD",
        ),
    ]
    data = build_ipo_calendar_render_data(events, anchor=date(2026, 9, 21))
    assert data.total == 3 and "沈鼓集团(601091)" in ipo_calendar_text(data)
    html = build_ipo_calendar_html(data)
    assert "星环科技" in html and "超购72.9倍" in html
