"""utils/render_text.py 核心单测 —— AI 文字输出（领域模型入参）。"""

from __future__ import annotations

import re
from datetime import datetime
from dataclasses import replace, dataclass

import pytest
from kline_fixtures import make_klines

from SayuStock.utils import indicators as ind, render_text as rt
from SayuStock.utils.market.enums import BoardKind, AssetClass, KlinePeriod
from SayuStock.utils.market.models import (
    Bar,
    Quote,
    BoardRow,
    SymbolRef,
    KlineSeries,
    BoardSnapshot,
    IntradayPoint,
    IntradaySeries,
)
from SayuStock.utils.trade_kline_svg import TradePoint, place_marks, holding_spans, build_trade_kline_svg
from SayuStock.utils.papertrade_periods import holding_periods
from SayuStock.utils.market.convert.dataframe import kline_to_df

CHARTED_LABELS = (
    "MA5",
    "MA10",
    "MA20",
    "MA60",
    "BBI",
    "BOLL(20,2)",
    "BOLL(60,3)",
    "KDJ(9,3,3)",
    "RSI6",
    "RSI12",
    "RSI24",
    "MACD(12,26,9)",
    "DIF",
    "DEA",
    "BAR",
    "CMF(20)",
    "换手率",
    "量比",
    "乖离率",
    "ATR%",
    "CCI(14)",
    "支撑",
    "压力",
    "区间最大涨幅",
    "区间最大回撤",
)


def _kline_series(name: str = "测试股份", n: int = 160, seed: int = 3) -> KlineSeries:
    bars: list[Bar] = []
    for line in make_klines(n, seed):
        parts = line.split(",")
        if len(parts) < 11:
            continue
        ts_s = parts[0]
        try:
            ts = datetime.strptime(ts_s[:10], "%Y-%m-%d")
            if len(ts_s) > 10:
                ts = datetime.strptime(ts_s[:16], "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        bars.append(
            Bar(
                ts=ts,
                open=float(parts[1]),
                close=float(parts[2]),
                high=float(parts[3]),
                low=float(parts[4]),
                volume=float(parts[5]),
                amount=float(parts[6]),
                amplitude=float(parts[7]),
                change_pct=float(parts[8]),
                change_amount=float(parts[9]),
                turnover_rate=float(parts[10]),
            )
        )
    return KlineSeries(
        symbol=SymbolRef("600000", name, AssetClass.EQUITY, "SSE", "1.600000"),
        period=KlinePeriod.D1,
        bars=tuple(bars),
        adjusted=True,
    )


@pytest.fixture
def series() -> KlineSeries:
    return _kline_series()


def _grab(text: str, pattern: str) -> float:
    m = re.search(pattern, text)
    assert m, f"文字里找不到 {pattern}"
    return float(m.group(1))


def test_kline_text_contains_every_charted_indicator(series: KlineSeries) -> None:
    text = rt.kline_text(series, "single-stock-kline-101")
    for label in CHARTED_LABELS:
        assert label in text, f"缺少指标标签 {label}"


def test_kline_text_bars_table_and_period_names(series: KlineSeries) -> None:
    text = rt.kline_text(series, "single-stock-kline-101")
    assert "最近 10 根" in text
    assert len(text.split("最近 10 根:")[1].strip().splitlines()) == 11
    assert "日K" in text
    assert "周K" in rt.kline_text(series, "single-stock-kline-102")
    assert "60分钟" in rt.kline_text(series, "single-stock-kline-60")


def test_kline_text_numbers_match_indicators(series: KlineSeries) -> None:
    from_text = rt.kline_text(series, "single-stock-kline-101")
    expected = ind.compute_indicators(kline_to_df(series))
    assert _grab(from_text, r"MA20 ([\d.]+)") == pytest.approx(expected["ma20"], abs=0.005)
    assert _grab(from_text, r"BBI: ([\d.]+)") == pytest.approx(expected["bbi"], abs=0.005)
    assert _grab(from_text, r"K ([\-\d.]+)  D") == pytest.approx(expected["kdj_k"], abs=0.005)
    assert _grab(from_text, r"RSI6 ([\d.]+)") == pytest.approx(expected["rsi6"], abs=0.005)
    assert _grab(from_text, r"BAR ([\-\d.]+)") == pytest.approx(expected["macd_bar"], abs=0.005)


def test_kline_text_macd_bar_domestic_and_color(series: KlineSeries) -> None:
    text = rt.kline_text(series, "single-stock-kline-101")
    dif = _grab(text, r"DIF ([\-\d.]+)")
    dea = _grab(text, r"DEA ([\-\d.]+)")
    bar = _grab(text, r"BAR ([\-\d.]+)")
    assert bar == pytest.approx((dif - dea) * 2, abs=0.02)
    assert "红柱" in text or "绿柱" in text


def test_compare_text_swing_drawdown_and_normalization() -> None:
    text = rt.compare_text([_kline_series("甲", seed=1), _kline_series("乙", seed=2)])
    assert "甲" in text and "乙" in text and "归一化" in text
    assert "区间最大涨幅" in text and "区间最大回撤" in text
    assert "最高点" in text and "最低点" in text and "末点累计" in text
    for seed in range(6):
        m = re.search(r"区间最大回撤 (-[\d.]+)%", rt.compare_text([_kline_series("X", seed=seed)]))
        assert m and float(m.group(1)) > -100.0


def _cloud(n: int) -> BoardSnapshot:
    rows = tuple(BoardRow(f"{i:06d}", f"股{i}", 10.0, float(10 - i), 1e8, 1e10, "板块", None, None) for i in range(n))
    return BoardSnapshot(kind=BoardKind.HOTMAP, title="大盘云图", rows=rows)


def test_cloudmap_text_small_large_and_stats() -> None:
    small = rt.cloudmap_text(_cloud(5), "大盘云图", top_n=10)
    assert "领跌" not in small and "全部" in small
    assert all(small.count(f"股{i}(") == 1 for i in range(5))

    large = rt.cloudmap_text(_cloud(40), "大盘云图", top_n=10)
    assert "领涨 Top10" in large and "领跌 Top10" in large
    assert "上涨" in large and "下跌" in large and "平均涨跌幅" in large


def test_empty_and_short_series_text() -> None:
    empty = KlineSeries(SymbolRef("X", "X", AssetClass.EQUITY, "EM", "X"), KlinePeriod.D1, (), True)
    assert rt.kline_text(empty, "single-stock-kline-101") == ""
    assert rt.compare_text([empty]) == ""
    assert rt.cloudmap_text(BoardSnapshot(BoardKind.HOTMAP, "大盘云图", ()), "大盘云图") == ""
    short = rt.kline_text(_kline_series("X", n=3), "single-stock-kline-101")
    assert "N/A" in short and "MA60 N/A" in short


def test_single_stock_text_one_day() -> None:
    symbol = SymbolRef("600000", "某股", AssetClass.EQUITY, "SSE", "1.600000")
    quote = Quote(
        symbol,
        12.3,
        12.0,
        12.5,
        11.9,
        12.0,
        1.5,
        0.3,
        1e6,
        1e8,
        2.0,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        datetime(2026, 7, 23, 15, 0),
    )
    series = IntradaySeries(
        symbol,
        (IntradayPoint(datetime(2026, 7, 23, 9, 30), 12.3, 12.0, 12.5, 11.9, 100, 1230, 12.12),),
        quote,
    )
    text = rt.single_stock_text(series)
    assert "某股" in text and "12.3" in text and "分时行情" in text
    assert "分时均价(黄线): 12.12 (+1.00%)" in text

    idx_sym = SymbolRef("000001", "上证指数", AssetClass.INDEX, "SSE", "1.000001", "指数")
    idx_q = Quote(
        idx_sym,
        3616.95,
        3622.11,
        3630.0,
        3615.0,
        3627.0,
        -0.28,
        -10.05,
        2.5e8,
        4.07e11,
        0.5,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        datetime(2026, 12, 17, 11, 30),
    )
    idx_series = IntradaySeries(
        idx_sym,
        (IntradayPoint(datetime(2026, 12, 17, 11, 30), 3616.95, 3622.11, 3630.0, 3615.0, 1e6, 1e9, 3650.0),),
        idx_q,
    )
    idx_text = rt.single_stock_text(idx_series)
    assert "黄线(领先指标): 3650.00" in idx_text and "黄白差:" in idx_text

    hs300_sym = SymbolRef("000300", "沪深300", AssetClass.INDEX, "SSE", "1.000300", "指数")
    hs300_series = IntradaySeries(
        hs300_sym,
        (IntradayPoint(datetime(2026, 12, 17, 11, 30), 3999.43, 4004.0, 4010.0, 3995.0, 1e6, 1e9, 4008.23),),
        None,
    )
    hs300_text = rt.single_stock_text(hs300_series)
    assert "黄线(领先指标): 4008.23" in hs300_text and "黄白差:" in hs300_text

    spx_sym = SymbolRef("SPX", "标普500", AssetClass.INDEX, "EM", "100.SPX", "指数")
    spx_series = IntradaySeries(
        spx_sym,
        (IntradayPoint(datetime(2026, 12, 17, 11, 30), 6000.0, 5990.0, 6010.0, 5980.0, 1e6, 1e9, 5995.0),),
        None,
    )
    spx_text = rt.single_stock_text(spx_series)
    assert "分时均价(黄线): 5995.00" in spx_text and "领先指标" not in spx_text

    us_sym = SymbolRef("NVDA", "英伟达", AssetClass.EQUITY, "US", "105.NVDA", "美股")
    us_q = Quote(
        us_sym,
        138.81,
        140.05,
        141.18,
        136.51,
        150.57,
        -7.81,
        -11.76,
        3.4e8,
        4.8e10,
        1.43,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        provider="eastmoney",
        ext_session="夜盘",
        ext_price=136.8,
        ext_change_pct=-1.45,
        ext_change_amount=-2.01,
    )
    us_series = IntradaySeries(
        us_sym,
        (IntradayPoint(datetime(2026, 12, 5, 5, 0), 138.81, 140.05, 141.18, 136.51, 100, 13881, 138.81),),
        us_q,
    )
    us_txt = rt.single_stock_text(us_series)
    assert "夜盘: 136.8 (-1.45%, -2.01)" in us_txt
    multi_us = rt.single_stock_text([series, us_series], is_multi=True)
    assert "夜盘: 136.8 (-1.45%, -2.01)" in multi_us

    zero_ext = replace(us_q, ext_change_pct=-0.001, ext_change_amount=-0.0001)
    zero_txt = rt.single_stock_text(IntradaySeries(us_sym, us_series.points, zero_ext))
    assert "夜盘: 136.8 (0.00%, 0)" in zero_txt and "+0" not in zero_txt and "-0)" not in zero_txt


def test_trade_kline_svg_places_fills_on_daily_bars(series: KlineSeries) -> None:
    """买卖点贴 bar 沿：同日同向合并、四态行为、窗口外成交只不画但照算持仓、持仓区间取闭区间。"""
    bars = series.bars[-30:]
    first = bars[4].ts.date().isoformat()
    last = bars[18].ts.date().isoformat()
    trades = [
        TradePoint(first, "09:30", "buy", 12.0, 1000),
        TradePoint(first, "10:05", "buy", 11.9, 500),
        TradePoint(last, "14:02", "sell", 13.5, 2000),
        TradePoint("1990-01-01", "09:30", "buy", 1.0, 500),
    ]
    marks = place_marks(bars, trades)
    assert [(mark.index, mark.side, mark.action, mark.count, mark.qty) for mark in marks] == [
        (4, "buy", "买入", 2, 1500),
        (18, "sell", "清仓", 1, 2000),
    ]
    assert marks[0].price == pytest.approx((12.0 * 1000 + 11.9 * 500) / 1500, abs=1e-6)
    assert marks[0].at.endswith("09:30") and marks[1].at.endswith("14:02")
    assert holding_spans(bars, trades) == [(0, 18)]

    svg = build_trade_kline_svg(bars, trades, width=1034.0, height=560.0)
    assert svg.startswith("<svg") and svg.endswith("</svg>")
    assert "买入 " in svg and "清仓 " in svg and "建仓 " not in svg and "卖出 " not in svg
    assert "11.97 × 1,500股 · 2笔" in svg and "13.50 × 2,000股" in svg
    assert "1990" not in svg and bars[-1].ts.strftime("%m-%d") in svg
    assert svg.count('rx="4"') == 2 and svg.count('stroke-dasharray="3 3"') == 2

    # 买框在三角之下、卖框在三角之上：引线起点是锚点（三角底边），终点贴框
    pairs = re.findall(
        r'<line x1="([\d.]+)" y1="([\d.]+)"[^>]*stroke-dasharray="3 3"[^>]*/>'
        r'<rect x="[\d.]+" y="([\d.]+)"[^>]*height="([\d.]+)"',
        svg,
    )
    assert len(pairs) == 2
    buy_anchor_y, buy_box_y = float(pairs[0][1]), float(pairs[0][2])
    sell_anchor_y, sell_box_y, sell_box_h = float(pairs[1][1]), float(pairs[1][2]), float(pairs[1][3])
    assert buy_box_y >= buy_anchor_y - 1.0
    assert sell_box_y + sell_box_h <= sell_anchor_y + 1.0

    assert build_trade_kline_svg((), trades) == ""
    assert build_trade_kline_svg(bars, trades, width=40.0) == ""


def test_trade_kline_svg_marks_add_and_reduce() -> None:
    """加仓/减仓与建仓/清仓分开：持仓中途的买叫买入、卖叫卖出。"""
    bars = [
        Bar(
            ts=datetime(2026, 9, 1 + i),
            open=10.0,
            high=10.8,
            low=9.8,
            close=10.4,
            volume=1e5,
            amount=None,
            amplitude=None,
            change_pct=None,
            change_amount=None,
            turnover_rate=None,
        )
        for i in range(10)
    ]
    trades = [
        TradePoint(bars[1].ts.date().isoformat(), "09:30", "buy", 10.0, 1000),
        TradePoint(bars[3].ts.date().isoformat(), "10:10", "buy", 10.2, 500),
        TradePoint(bars[5].ts.date().isoformat(), "13:30", "sell", 10.6, 300),
        TradePoint(bars[7].ts.date().isoformat(), "14:50", "sell", 10.9, 1200),
    ]
    assert [(mark.action, mark.side, mark.index) for mark in place_marks(bars, trades)] == [
        ("建仓", "buy", 1),
        ("买入", "buy", 3),
        ("卖出", "sell", 5),
        ("清仓", "sell", 7),
    ]


def test_single_stock_text_five_day() -> None:
    symbol = SymbolRef("000001", "上证指数", AssetClass.INDEX, "SSE", "1.000001")
    quote = Quote(
        symbol,
        3979.65,
        3979.0,
        4000.0,
        3960.0,
        3986.3,
        -0.17,
        None,
        1.0,
        1.0,
        1.0,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        datetime(2026, 9, 1, 15, 0),
    )
    points = (
        IntradayPoint(datetime(2026, 8, 26, 15, 0), 3881.74, 3881.74, 3881.74, 3881.74, 1, 1, 3881.74),
        IntradayPoint(datetime(2026, 9, 1, 15, 0), 3979.65, 3979.65, 3979.65, 3979.65, 1, 1, 3979.65),
    )
    text = rt.single_stock_text(IntradaySeries(symbol, points, quote, ndays=5), ndays=5)
    assert "5日分时" in text and "分日收盘" in text and "08-26" in text and "09-01" in text
    assert "五日累计" in text and "今日涨跌幅" in text and "开盘价" not in text

    ext_q = Quote(
        symbol,
        3979.65,
        3979.0,
        4000.0,
        3960.0,
        3986.3,
        -0.17,
        None,
        1.0,
        1.0,
        1.0,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        datetime(2026, 9, 1, 15, 0),
        ext_session="盘后",
        ext_price=3985.5,
        ext_change_pct=0.15,
        ext_change_amount=5.85,
    )
    ext_five = rt.single_stock_text(IntradaySeries(symbol, points, ext_q, ndays=5), ndays=5)
    assert "盘后: 3985.5 (+0.15%, +5.85)" in ext_five

    # 美股跨午夜五日分时按会话锚定日聚合，不因 00:00 拆出多余自然日
    us_sym = SymbolRef("NVDA", "英伟达", AssetClass.EQUITY, "US", "105.NVDA", "美股")
    us_pts = (
        IntradayPoint(datetime(2026, 12, 3, 22, 30), 145.0, 145.0, 146.0, 144.0, 1, 1, 145.0),
        IntradayPoint(datetime(2026, 12, 4, 5, 0), 150.0, 145.0, 150.0, 144.0, 1, 1, 147.0),
        IntradayPoint(datetime(2026, 12, 4, 22, 30), 140.0, 140.0, 141.0, 139.0, 1, 1, 140.0),
        IntradayPoint(datetime(2026, 12, 5, 5, 0), 138.0, 140.0, 141.0, 137.0, 1, 1, 139.0),
    )
    us_five = rt.single_stock_text(IntradaySeries(us_sym, us_pts, None, ndays=5, ref_close=140.0), ndays=5)
    assert "12-03 150.0(+7.14%)" in us_five and "12-04 138.0(-8.00%)" in us_five and "12-05" not in us_five


def test_holding_periods_replay() -> None:
    """持仓区间回放：孤立卖出被忽略，清仓段收口，未平段用 mark 与持仓成本估浮盈。"""

    @dataclass(frozen=True, slots=True)
    class _Fill:
        side: str
        price: float
        qty: int
        amount: float
        fee: float
        realized_pnl: float
        executed_at: datetime
        stock_code: str = "000000"
        stock_name: str = "测试股份"

    def fill(side: str, price: float, qty: int, day: int, realized: float = 0.0, fee: float = 5.0) -> _Fill:
        return _Fill(side, price, qty, price * qty, fee, realized, datetime(2026, 1, day, 10, 0))

    fills = [
        fill("sell", 9.0, 100, 1, realized=50.0),
        fill("buy", 10.0, 100, 2),
        fill("buy", 11.0, 100, 3),
        fill("sell", 12.0, 100, 4, realized=190.0),
        fill("sell", 12.5, 100, 5, realized=140.0),
        fill("buy", 10.0, 200, 6),
    ]
    periods = holding_periods(fills, mark_price=11.0, open_avg_cost=10.005)
    assert len(periods) == 2
    first, second = periods
    assert first.closed_at == datetime(2026, 1, 5, 10, 0)
    assert first.exit_price == 12.5 and first.entry_price == 10.0
    assert first.buys == 2 and first.sells == 2
    assert first.cost == 10.0 * 100 + 5.0 + 11.0 * 100 + 5.0
    assert first.move_pct == pytest.approx(25.0)
    expected_ret = 330.0 / first.cost * 100.0
    assert first.return_pct == pytest.approx(expected_ret)
    assert first.pnl == pytest.approx(330.0)
    assert second.closed_at is None
    assert second.exit_price == 11.0
    assert second.pnl == pytest.approx((11.0 - 10.005) * 200)

    no_mark = holding_periods(fills, mark_price=None, open_avg_cost=10.005)
    assert len(no_mark) == 2
    assert no_mark[1].pnl is None and no_mark[1].move_pct is None and no_mark[1].return_pct is None


def test_summary_stats_pure() -> None:
    """汇总纯计算：分段统计 / 月度聚合 / 最大回撤 / 按票汇总。"""
    from SayuStock.utils.papertrade_periods import max_drawdown, segment_stats, stock_summaries, monthly_realized

    @dataclass(frozen=True, slots=True)
    class _Fill:
        side: str
        price: float
        qty: int
        amount: float
        fee: float
        realized_pnl: float
        executed_at: datetime
        stock_code: str
        stock_name: str

    def fill(
        side: str, price: float, qty: int, dt: datetime, realized: float = 0.0, code: str = "000001", fee: float = 5.0
    ) -> _Fill:
        return _Fill(side, price, qty, price * qty, fee, realized, dt, code, "测试甲" if code == "000001" else "测试乙")

    def jan(d: int) -> datetime:
        return datetime(2026, 1, d, 10, 0)

    def feb(d: int) -> datetime:
        return datetime(2026, 2, d, 10, 0)

    fills = [
        fill("buy", 10.0, 100, jan(2)),
        fill("sell", 12.0, 100, jan(10), realized=190.0),
        fill("buy", 10.0, 100, jan(20)),
        fill("sell", 9.0, 100, feb(5), realized=-105.0),
        fill("buy", 20.0, 100, feb(10), code="000002"),
    ]
    periods = stock_summaries(fills, marks={"000002": (22.0, 20.05)})
    assert len(periods) == 2
    alpha = periods[0]
    assert alpha.code == "000001" and len(alpha.segments) == 2 and alpha.closed_count == 2
    assert alpha.closed_wins == 1 and alpha.realized == pytest.approx(85.0) and not alpha.has_unpriced
    beta = periods[1]
    assert beta.open_qty == 100 and beta.pnl == pytest.approx((22.0 - 20.05) * 100)

    stats = segment_stats(tuple(s for item in periods for s in item.segments))
    assert stats.closed == 2 and stats.open_count == 1 and stats.wins == 1
    assert stats.win_rate_pct == pytest.approx(50.0)
    assert stats.profit_factor == pytest.approx(190.0 / 105.0)
    assert stats.avg_days == pytest.approx((8 + 16) / 2)

    monthly = monthly_realized(fills)
    assert monthly == [("2026-01", 190.0), ("2026-02", -105.0)]

    dd = max_drawdown([100.0, 110.0, 99.0, 105.0, 97.0])
    assert dd is not None and dd.peak_index == 1 and dd.trough_index == 4
    assert dd.depth_pct == pytest.approx((97.0 / 110.0 - 1) * 100)
    assert max_drawdown([100.0]) is None and max_drawdown([]) is None

    unpriced = stock_summaries(fills, marks={})
    assert unpriced[1].has_unpriced and unpriced[1].pnl == pytest.approx(0.0)
