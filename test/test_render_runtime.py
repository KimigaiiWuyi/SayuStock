"""Core HTML 渲染委托、缓存单写者保护、实图画廊与失败警告页面核心测试。"""

from __future__ import annotations

import os
import sys
import struct
import asyncio
import importlib
from io import BytesIO
from math import cos, sin
from types import ModuleType, SimpleNamespace
from base64 import b64decode
from pathlib import Path
from datetime import date, datetime, timedelta
from dataclasses import replace

import pytest
from PIL import Image, ImageDraw

from SayuStock import render
from gsuid_core.utils import html_render as core_render
from SayuStock.render import RenderError, render_html
from SayuStock.stock_ai import draw_ai_map as dm
from SayuStock.utils.stock import render_cache
from SayuStock.render.kline import prepare_kline
from SayuStock.render.compare import prepare_compare
from SayuStock.render.treemap import treemap_html, render_treemap, prepare_treemap
from SayuStock.stock_cloudmap import render as cloudmap
from SayuStock.utils.warn_box import Failure
from SayuStock.render.intraday import prepare_multi_intraday, prepare_single_intraday
from SayuStock.utils.sparkline import build_sparkline_svg
from SayuStock.render.extras_ui import Metric
from SayuStock.render.templates import _ENV
from SayuStock.render.valuation import prepare_valuation
from SayuStock.utils.time_range import get_trading_datetimes_bjt
from SayuStock.render.chart_page import ChartPage, page_html, render_chart
from SayuStock.utils.market.enums import BoardKind, ValueKind, AssetClass, KlinePeriod
from SayuStock.utils.market.errors import MarketError, not_found
from SayuStock.utils.market.models import (
    BREADTH_BANDS,
    RANKING_CAVEAT,
    Bar,
    Quote,
    RankRow,
    BoardRow,
    SymbolRef,
    KlineSeries,
    RankSnapshot,
    BoardSnapshot,
    IntradayPoint,
    IntradaySeries,
    breadth_up_down,
)
from SayuStock.utils.my_stock_html import WATCH_INDEXES, watchlist_width, build_my_stock_html
from SayuStock.stock_info.draw_info import _flow_image_uri
from SayuStock.stock_stockinfo.data import CloudMapDataResult
from SayuStock.utils.market.display import DisplayItem
from SayuStock.utils.trade_kline_svg import TradePoint, build_trade_kline_svg
from SayuStock.utils.all_weather_html import CSS_WIDTH as WEATHER_WIDTH, _session_tracks, build_all_weather_html
from SayuStock.utils.market_rank_html import rank_page_width, build_market_rank_html
from SayuStock.stock_ai.forecast_chart import draw_forecast_chart
from SayuStock.utils.fund_holdings_html import PAGE_W as FUND_WIDTH, FundHoldingRow, build_fund_holdings_html
from SayuStock.utils.paper_holdings_html import (
    PAPER_HOLDINGS_WIDTH,
    HoldingBarRow,
    build_paper_holdings_html,
)
from SayuStock.utils.market_overview_html import CSS_WIDTH as OVERVIEW_WIDTH, build_market_overview_html
from SayuStock.utils.papertrade_trades_html import (
    PAGE_W as TRADES_WIDTH,
    CHART_H as TRADES_CHART_H,
    CHART_W as TRADES_CHART_W,
    TradeRow,
    PeriodRow,
    build_papertrade_trades_html,
)
from SayuStock.utils.market.adapters.eastmoney.parse_value import parse_value_series_payload


def _quote(code: str, name: str, price: float, change: float, move: float | None, market: str = "沪A") -> Quote:
    return Quote(
        symbol=SymbolRef(code, name, AssetClass.EQUITY, "SSE", f"1.{code}", market),
        price=price,
        open=price,
        high=price,
        low=price,
        prev_close=1650.0 if price > 50 else 25.0,
        change_pct=change,
        change_amount=move,
        volume=10_000.0,
        amount=3.2e8,
        turnover_rate=1.23,
        pe=None,
        pb=None,
        market_cap=None,
        float_market_cap=None,
        industry=None,
        limit_up=None,
        limit_down=None,
        as_of=datetime(2026, 8, 24, 10, 42),
        provider="tencent",
    )


def _intraday_series(code: str, name: str, ndays: int, amplitude: float, *, phase: float = 0.0) -> IntradaySeries:
    symbol = SymbolRef(code, name, AssetClass.EQUITY, "SSE", f"1.{code}")
    first = datetime(2026, 8, 24, 12)
    points: list[IntradayPoint] = []
    dates = [first + timedelta(days=i) for i in range(5)][-ndays:]
    for day_index, stamp in enumerate(dates):
        times = get_trading_datetimes_bjt(symbol.provider_symbol, now_bjt=stamp)
        count = 164 if day_index == len(dates) - 1 else len(times)
        for i, now in enumerate(times[:count]):
            if 72 <= i <= 77:
                continue
            price = 25.0 + amplitude * (i / 90 + day_index * 0.7 + sin(i / 28 + phase) + 0.19 * sin(i / 3.2) - 1)
            amount = 3.0e6 + 4.0e6 * (1 + cos(i / 14)) * (1 + 0.12 * sin(i * 1.7))
            points.append(IntradayPoint(now, price, price, price, price, amount / price, amount, price - 0.2))
    before_last = [p.price for p in points if p.ts.date() < points[-1].ts.date()]
    prev_close = before_last[-1] if before_last else 25.0
    q = Quote(
        symbol=symbol,
        price=points[-1].price,
        open=prev_close,
        high=points[-1].price,
        low=points[-1].price,
        prev_close=prev_close,
        change_pct=(points[-1].price / prev_close - 1) * 100,
        change_amount=None,
        volume=1.0,
        amount=sum(p.amount for p in points if p.ts.date() == points[-1].ts.date()),
        turnover_rate=2.28,
        pe=None,
        pb=None,
        market_cap=None,
        float_market_cap=None,
        industry=None,
        limit_up=None,
        limit_down=None,
        as_of=None,
        provider="eastmoney",
    )
    return IntradaySeries(symbol, tuple(points), q, ndays=ndays, ref_close=25.0, provider="eastmoney")


def _kline_series(name: str, *, n: int = 120, seed: int = 1) -> KlineSeries:
    sym = SymbolRef(f"60{seed:04d}", name, AssetClass.EQUITY, "SSE", f"1.60{seed:04d}")
    start = datetime(2025, 9, 1)
    bars = tuple(
        Bar(
            ts=start + timedelta(days=i),
            open=20.0 + i * 0.1 + seed,
            high=21.0 + i * 0.1 + seed,
            low=19.0 + i * 0.1 + seed,
            close=20.5 + i * 0.1 + seed + sin(i / 4 + seed),
            volume=1e6,
            amount=2e7,
            amplitude=2.0,
            change_pct=0.5,
            change_amount=0.1,
            turnover_rate=1.0,
        )
        for i in range(n)
    )
    return KlineSeries(symbol=sym, period=KlinePeriod.D1, bars=bars, adjusted=True, provider="eastmoney")


def _board(kind: BoardKind = BoardKind.HOTMAP) -> BoardSnapshot:
    industries = ("半导体", "软件服务", "电池", "汽车零部件", "证券", "食品饮料", "医药生物", "电力", "有色金属")
    rows = [
        BoardRow(
            f"{600000 + i * 10 + j}",
            f"{ind_name}{j}",
            20.0,
            9.8 * sin(i + j * 2.2),
            1e8,
            2e11 / (1 + i * 0.23) / (1 + j * 0.57),
            ind_name,
            None,
            None,
        )
        for i, ind_name in enumerate(industries)
        for j in range(8)
    ]
    return BoardSnapshot(kind, "离线样例", tuple(rows), "eastmoney")


def _fixture_png() -> bytes:
    image = BytesIO()
    Image.new("RGB", (12, 8), "#0b0e13").save(image, format="PNG")
    return image.getvalue()


def _forecast_sample(*, tokenizer: str = "", model: str = "", device: str = "") -> ChartPage:
    start = datetime(2025, 9, 1)
    times = [start + timedelta(days=i) for i in range(151)]
    hist_y = [42.0 + i * 0.08 + sin(i / 12) * 2 for i in range(121)]
    backtest_mean = [hist_y[i] + 0.6 * sin(i / 4) for i in range(93, 121)]
    future_mean = [hist_y[-1] + i * 0.12 + 0.3 * sin(i / 5) for i in range(30)]
    chart = draw_forecast_chart(
        title="远山科技（含回测与预测）",
        tokenizer=tokenizer,
        model=model,
        device=device,
        source="数据来源：东方财富",
        period="周期 1D",
        hist_t=times[:121],
        hist_y=hist_y,
        backtest_t=times[93:121],
        backtest_mean=backtest_mean,
        backtest_min=[v - 0.35 - 0.02 * i for i, v in enumerate(backtest_mean)],
        backtest_max=[v + 0.35 + 0.02 * i for i, v in enumerate(backtest_mean)],
        future_t=times[121:],
        future_mean=future_mean,
        future_min=[v - 0.4 - 0.10 * i for i, v in enumerate(future_mean)],
        future_max=[v + 0.4 + 0.10 * i for i, v in enumerate(future_mean)],
        last_close=hist_y[-1],
        backtest_start=times[93],
        future_start=times[120],
    )
    assert not isinstance(chart, str), chart
    return chart


def _save_evidence(subdir: str | None, name: str, payload: str | bytes, *, min_w: int = 1200, min_h: int = 500) -> None:
    assert isinstance(payload, bytes), payload
    assert payload.startswith(b"\x89PNG\r\n\x1a\n")
    width, height = struct.unpack(">II", payload[16:24])
    assert width >= min_w and height >= min_h
    if "SAYUSTOCK_RENDER_EVIDENCE_DIR" in os.environ:
        base = Path(os.environ["SAYUSTOCK_RENDER_EVIDENCE_DIR"])
        target = base / subdir if subdir else base
        target.mkdir(parents=True, exist_ok=True)
        (target / f"{name}.png").write_bytes(payload)


def test_templates_and_render_html_delegation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Jinja 自动转义/缺参校验，以及 render_html 参数委托与错误/取消透传。"""
    from jinja2 import UndefinedError

    tpl = _ENV.from_string("<p>{{ title }}</p>")
    assert tpl.render(title="<script>x</script>") == "<p>&lt;script&gt;x&lt;/script&gt;</p>"
    with pytest.raises(UndefinedError):
        tpl.render()

    async def _run() -> None:
        async def core_ok(
            html: str,
            *,
            max_width: float,
            dpi: float,
            root_max_width: float,
            allow_refit: bool,
            default_font_size: float,
            image_format: str,
            jpeg_quality: int,
            lang: str,
        ) -> bytes:
            assert html == "<div>早柚</div>"
            assert (max_width, dpi, root_max_width) == (478.5, 144, 319)
            assert allow_refit and default_font_size == 0
            assert (image_format, jpeg_quality, lang) == ("jpeg", 82, "zh-CN")
            return b"core-rendered-bytes"

        monkeypatch.setattr(core_render, "render_html_to_bytes", core_ok)
        assert await render.render_html("<div>早柚</div>", width=319, image_format="jpeg", jpeg_quality=82) == (
            b"core-rendered-bytes"
        )

        failure = RuntimeError("Core renderer unavailable")

        async def core_fail(_html: str, **_opts: object) -> bytes:
            raise failure

        monkeypatch.setattr(core_render, "render_html_to_bytes", core_fail)
        with pytest.raises(RenderError, match="自选生成失败：Core renderer unavailable") as caught:
            await render.render_html("<div>test</div>", width=320, label="自选")
        assert caught.value.__cause__ is failure

        entered = asyncio.Event()
        exited = asyncio.Event()

        async def core_hang(_html: str, **_opts: object) -> bytes:
            entered.set()
            try:
                await asyncio.Future[None]()
            finally:
                exited.set()
            return b""

        monkeypatch.setattr(core_render, "render_html_to_bytes", core_hang)
        task = asyncio.create_task(render.render_html("<div>test</div>", width=320))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert exited.is_set()

    asyncio.run(_run())


@pytest.mark.usefixtures("require_render_runtime")
def test_core_shared_renderer_and_png_jpeg_cjk_svg(monkeypatch: pytest.MonkeyPatch) -> None:
    """复用 Core 共享渲染器实例，真实输出 PNG/JPEG 且 CJK 与 SVG 着色正确。"""

    async def _run() -> None:
        html = """<!doctype html><html><head><style>
        html,body{margin:0}.card{display:flex;flex-direction:column;width:320px;background:#10151d;
        color:#e6edf3;font-family:MiSans;font-size:24px;padding:20px;box-sizing:border-box}
        </style></head><body><div class="card">
        <div>早柚股票 +0.002</div><svg width="280" height="60"><path d="M0,50 L100,30 L280,10"
        fill="none" stroke="#f6465d" stroke-width="3"/></svg></div></body></html>"""
        for image_format, pil_fmt in (("png", "PNG"), ("jpeg", "JPEG")):
            payload = await render.render_html(html, width=320, image_format=image_format, jpeg_quality=88)
            with Image.open(BytesIO(payload)) as image:
                assert image.format == pil_fmt and image.width == 480 and image.height >= 150
                rgb = image.convert("RGB")
            px = rgb.getpixel((5, 5))
            assert isinstance(px, tuple) and all(c < 40 for c in px)
            if image_format == "png":
                colors = rgb.getcolors(rgb.width * rgb.height)
                assert colors is not None and any(color == (246, 70, 93) for _, color in colors)

        seen: list[object] = []

        def fake_pic(_html: str, *, renderer: object, **_opts: object) -> bytes:
            seen.append(renderer)
            return b"shared"

        monkeypatch.setattr(core_render, "html_to_pic", fake_pic)
        await core_render.render_html_to_bytes("<p>Core</p>", max_width=320)
        await render.render_html("<p>A</p>", width=320)
        await render.render_html("<p>B</p>", width=320)
        assert seen[0] is not None and seen[0] is seen[1] is seen[2]

    asyncio.run(_run())


def test_render_cache_single_writer_and_cloudmap_ai_delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """缓存单写者互斥、残片恢复、旧版隔离以及云图冷热缓存先发 ai_return。"""
    monkeypatch.setattr(render_cache, "DATA_PATH", tmp_path)

    async def _run() -> None:
        path = render_cache.get_render_file("例股", "png", "compare-stock", "20260101-", namespace="takumi-stock-v1")
        legacy = tmp_path / "例股_compare-stock_20260101-_data.png"
        legacy.write_bytes(b"old backend")
        path.write_bytes(b"truncated")
        count = 0

        async def fail() -> str:
            return "绘图失败"

        assert await render_cache.cached_render(path, 3, fail) == "绘图失败"
        assert path.read_bytes() == b"truncated"

        async def draw() -> bytes:
            nonlocal count
            count += 1
            await asyncio.sleep(0)
            return _fixture_png()

        assert await asyncio.gather(*(render_cache.cached_render(path, 3, draw) for _ in range(3))) == [path] * 3
        assert count == 1 and path.read_bytes() == _fixture_png() and legacy.read_bytes() == b"old backend"

        board = _board()
        captured: list[str] = []
        renders: list[int] = []

        async def fetch(*_args: object) -> CloudMapDataResult:
            return CloudMapDataResult(board, [], None, None)

        async def fake_treemap(*_args: object, **_kwargs: object) -> bytes:
            renders.append(1)
            return _fixture_png()

        monkeypatch.setattr(cloudmap.CLOUDMAP_DATA_SERVICE, "fetch", fetch)
        monkeypatch.setattr(cloudmap, "render_treemap", fake_treemap)
        monkeypatch.setattr(cloudmap, "ai_return", captured.append)
        for _ in range(2):
            res = await cloudmap.render_image("大盘云图")
            assert isinstance(res, str) and res.startswith("base64://")
            assert b64decode(res.removeprefix("base64://")) == _fixture_png()
        assert renders == [1] and len(captured) == 2 and captured[0] == captured[1]

    asyncio.run(_run())


@pytest.mark.usefixtures("require_render_runtime")
def test_chart_and_card_gallery_render_with_evidence() -> None:
    """分时/五日/K线/对比/云图/估值/Kronos/四类卡片 HTML 与真实 PNG 出图并写证据目录。"""

    async def _run() -> None:
        single = _intraday_series("600101", "远山科技", 5, 0.62)
        multi = _intraday_series("600102", "星海微电子", 5, -0.55, phase=1.3)
        us_sym = SymbolRef("NVDA", "英伟达", AssetClass.EQUITY, "US", "105.NVDA", "美股")
        us_times = get_trading_datetimes_bjt("105.NVDA", now_bjt=datetime(2026, 12, 4, 23, 0))
        us_pts = tuple(
            IntradayPoint(
                t,
                140.0 + sin(i / 25) * 2.2 - i * 0.003,
                140.0,
                142.0,
                136.5,
                2e5,
                2.8e7,
                139.2,
            )
            for i, t in enumerate(us_times)
        )
        us_quote = Quote(
            symbol=us_sym,
            price=138.81,
            open=140.05,
            high=141.18,
            low=136.51,
            prev_close=150.57,
            change_pct=-7.81,
            change_amount=-11.76,
            volume=3.45e8,
            amount=4.8e10,
            turnover_rate=1.43,
            pe=None,
            pb=None,
            market_cap=None,
            float_market_cap=None,
            industry=None,
            limit_up=None,
            limit_down=None,
            as_of=None,
            provider="eastmoney",
            ext_session="夜盘",
            ext_price=136.80,
            ext_change_pct=-1.45,
            ext_change_amount=-2.01,
        )
        us_single = IntradaySeries(us_sym, us_pts, us_quote, ndays=1, provider="eastmoney")
        us_five_pts: list[IntradayPoint] = []
        for day_offset in range(5):
            day_times = get_trading_datetimes_bjt(
                "105.NVDA", now_bjt=datetime(2026, 11, 30, 23, 0) + timedelta(days=day_offset)
            )
            for i, t in enumerate(day_times):
                px = 148.0 - day_offset * 2.0 + sin(i / 25 + day_offset) * 1.8
                us_five_pts.append(IntradayPoint(t, px, px, px + 0.5, px - 0.5, 2e5, 2.8e7, px))
        us_five = IntradaySeries(
            us_sym,
            tuple(us_five_pts),
            replace(us_quote, ext_session="盘前", ext_price=140.455, ext_change_pct=1.18, ext_change_amount=1.645),
            ndays=5,
            ref_close=150.57,
            provider="eastmoney",
        )
        compared = prepare_compare(
            [
                replace(_kline_series("沪深300ETF", n=134, seed=4), provider="eastmoney"),
                replace(_kline_series("BTC-USDT", n=134, seed=11), provider="okx"),
            ]
        )
        idx_sym = SymbolRef("000001", "上证指数", AssetClass.INDEX, "SSE", "1.000001", "指数")
        idx_times = get_trading_datetimes_bjt("1.000001", now_bjt=datetime(2026, 12, 17, 11, 30))
        idx_pts = tuple(
            IntradayPoint(
                t,
                3627.0 + sin(i / 22) * 14.0 - i * 0.09,
                3627.0,
                3642.0,
                3612.0,
                1.2e6,
                2.0e9,
                3627.0 + sin(i / 18 + 0.5) * 18.0 + i * 0.16,
            )
            for i, t in enumerate(idx_times[:121])
        )
        idx_q = Quote(
            symbol=idx_sym,
            price=idx_pts[-1].price,
            open=3627.0,
            high=3642.0,
            low=3612.0,
            prev_close=3627.0,
            change_pct=(idx_pts[-1].price / 3627.0 - 1) * 100,
            change_amount=idx_pts[-1].price - 3627.0,
            volume=2.5e8,
            amount=4.07e11,
            turnover_rate=0.65,
            pe=None,
            pb=None,
            market_cap=None,
            float_market_cap=None,
            industry=None,
            limit_up=None,
            limit_down=None,
            as_of=None,
            provider="eastmoney",
        )
        idx_single = IntradaySeries(idx_sym, idx_pts, idx_q, ndays=1, provider="eastmoney")
        charts = {
            "01-intraday": prepare_single_intraday(replace(single, points=single.points[-158:], ndays=1)),
            "01b-us-intraday-ext": prepare_single_intraday(us_single),
            "01c-index-yellow-white": prepare_single_intraday(idx_single),
            "02-intraday-five-day": prepare_single_intraday(single),
            "02b-us-five-day-ext": prepare_single_intraday(us_five),
            "04-multi-five-day": prepare_multi_intraday([single, multi]),
            "05-kline": prepare_kline(_kline_series("星海微电子", n=134)),
            "06-compare": compared,
        }
        for name, page in charts.items():
            assert not isinstance(page, str), page
            html_chart = page_html(page)
            assert "数据来源" in html_chart
            if name == "01b-us-intraday-ext":
                assert "夜盘" in html_chart and "136.80" in html_chart and "-1.45%" in html_chart
            if name == "01c-index-yellow-white":
                assert "黄白线走势" in html_chart and "白线(加权)" in html_chart
                assert "黄线(领先)" in html_chart and "黄白差" in html_chart
            if name == "02b-us-five-day-ext":
                assert "盘前" in html_chart and "140.455" in html_chart and "+1.18%" in html_chart
            payload = await render_chart(page)
            _save_evidence("charts", name, payload)
            if name == "05-kline":
                assert isinstance(payload, bytes)
                _, img_h = struct.unpack(">II", payload[16:24])
                assert page.panels[0].height > sum(p.height for p in page.panels[1:])
                assert page.panels[0].height * 1.5 / img_h >= 0.5

        snap = _board(BoardKind.INDUSTRY)
        dense_snap = BoardSnapshot(
            BoardKind.INDUSTRY,
            "半导体",
            tuple(
                BoardRow(
                    f"688{i:03d}",
                    f"测试芯片{i}",
                    20.0,
                    (i % 19) - 9.0,
                    1e8,
                    2e11 / (1 + i * 0.25),
                    "半导体",
                    None,
                    None,
                )
                for i in range(150)
            ),
            "eastmoney",
        )
        dense_page = prepare_treemap(dense_snap, "行业云图", "半导体", 1, width=2500)
        assert not isinstance(dense_page, str)
        assert sum(tile.show_text for tile in dense_page.tiles) >= 140
        html_dense = treemap_html(dense_page)
        assert "font-weight: 550" in html_dense and "font-weight: 380" in html_dense
        _save_evidence(
            "charts",
            "08-industry-cloudmap",
            await render_treemap(replace(snap, rows=snap.rows[:8]), "行业云图", "半导体", 1, width=1300, scale=1.25),
        )

        event = {
            "ex_date": "2026-01-05",
            "report_date": "2025-06-30",
            "bonus_per_share": 0.32,
            "contribution_pct": 1.26,
        }
        val = parse_value_series_payload(
            {
                "code": "600101",
                "name": "远山科技",
                "rows": [
                    {"date": "2026-01-05", "value": 2.8, "events": [event]},
                    {"date": "2026-01-07", "value": None},
                    {"date": "2026-01-08", "value": 2.6},
                ],
            },
            kind=ValueKind.DY,
        )
        assert not isinstance(val, MarketError)
        val_page = prepare_valuation([val], ValueKind.DY, "股息率", failures=["测试缺源股"])
        assert not isinstance(val_page, str) and "每股 0.32元 · 贡献 +1.26%" in page_html(val_page)
        _save_evidence("valuation", "dy", await render_chart(val_page))

        kronos_page = _forecast_sample(
            tokenizer="NeoQuasar/Kronos-Tokenizer-base", model="NeoQuasar/Kronos-mini", device="cpu"
        )
        assert "回测开始" in page_html(kronos_page) and "预测开始" in page_html(kronos_page)
        _save_evidence("valuation", "kronos", await render_chart(kronos_page), min_h=500)

        q1 = _quote("588170", "科创半导体ETF华夏", 0.652, 0.31, 0.002)
        generic_spark = build_sparkline_svg([100 + sin(i / 3) + i * 0.04 for i in range(45)], 100.0, up=True)
        idx_quotes = [_quote(code, name, 3930.0, 0.5, None, "指数") for name, code in WATCH_INDEXES]
        watch_html = build_my_stock_html(
            quotes=[
                (q1, "588170"),
                (replace(q1, change_amount=None, prev_close=0.654), "512880"),
                (us_quote, "105.NVDA"),
            ],
            index_quotes=idx_quotes,
            saved_count=4,
            sparklines={"588170": generic_spark, "105.NVDA": generic_spark},
            failures=[Failure("000858", "东方财富网络异常")],
        )
        assert ">+0.002<" in watch_html and ">-0.002<" in watch_html
        assert "q-ext-badge" in watch_html and "夜盘 136.80 -1.45%" in watch_html
        assert watchlist_width(18) < watchlist_width(26)
        fund_html = build_fund_holdings_html(
            fund_name="沪深优选成长混合",
            fund_code="012345",
            index_items=[DisplayItem(n, 3930.0, 0.5) for n, _ in WATCH_INDEXES],
            rows=[
                FundHoldingRow("588170", "科创半导体ETF华夏", "9.82", 0.652, 0.31, provider="tencent"),
                FundHoldingRow("000858", "五粮液", "6.20", failed=True, reason="东方财富网络异常"),
            ],
            meta="持仓 2 只",
            average=0.31,
            report_period="报告期 2026-09-30",
            sparklines={"588170": generic_spark},
        )
        flow_img = Image.new("RGB", (500, 274), "white")
        ImageDraw.Draw(flow_img).line((16, 120, 488, 90), fill=(37, 155, 179), width=2)
        diff_bar = dict(zip(BREADTH_BANDS, (42, 170, 230, 610, 923, 704, 95, 645, 280, 175, 100, 45, 11), strict=True))
        up, down = breadth_up_down(diff_bar)
        idx_items = [DisplayItem(n, 3930.0, 0.5) for n, _ in WATCH_INDEXES]
        rise = [DisplayItem("半导体", 0.0, 3.2, lead_name="样例", lead_change_pct=8.5)] * 5
        fall = [DisplayItem("煤炭", 0.0, -2.1, fall_name="样例", fall_change_pct=-5.0)] * 5
        overview_html = build_market_overview_html(
            data_zs_items=idx_items,
            sparks={item.name: generic_spark for item in idx_items},
            diff_bar=diff_bar,
            up_value=up,
            down_value=down,
            breadth_available=True,
            em_flow_uri=_flow_image_uri(flow_img),
            now=datetime(2026, 8, 24, 10, 42),
            trade_date=None,
            turnover="1.42万亿",
            turnover_delta="放量 840亿",
            turnover_tone="up",
            data_hy_fall=fall,
            data_hy_rise=rise,
            data_gn_fall=fall,
            data_gn_rise=rise,
            source_line="数据来源：东方财富 | SayuStock",
            title_num="5",
        )
        weather_html = build_all_weather_html(
            [
                ("国际市场", [*idx_items, DisplayItem("纳斯达克", 24186.78, -2.37, code="100.NDX")]),
                ("加密货币", [DisplayItem("BTC", 85013.0, 1.87)]),
            ],
            now=datetime(2026, 12, 7, 15, 40),
            sparklines={"上证指数": generic_spark, "纳斯达克": generic_spark, "BTC": generic_spark},
        )
        assert "tbar-ext" in weather_html and 'class="track ext"' in weather_html
        winter_tail_tracks = _session_tracks(datetime(2026, 12, 8, 8, 30))
        us_track = next(track for track in winter_tail_tracks if track.name == "美股")
        assert us_track.ext_active is True
        assert any(
            bar.left == pytest.approx(0.0) and bar.width == pytest.approx(100.0 / 24.0) for bar in us_track.ext_bars
        )
        paper_index = [
            DisplayItem("上证指数", 3930.12, -0.30, provider="tencent"),
            DisplayItem("深证成指", 11291.05, 0.41, provider="tencent"),
            DisplayItem("中证A500", 4857.27, 0.00, provider="tencent"),
            DisplayItem("中证2000", 2846.32, 0.35, provider="tencent"),
        ]
        paper_rows = [
            HoldingBarRow(
                "600001",
                "示例科技",
                2000,
                82.25,
                84.36,
                1.25,
                4220.0,
                12.5653,
                168720.0,
                "tencent",
                spark_provider="eastmoney",
            ),
            HoldingBarRow(
                "000002",
                "示例电气",
                1800,
                61.83,
                58.04,
                None,
                -6822.0,
                -6.129,
                104472.0,
                quote_error="东方财富网络异常",
                price_basis="上次报价",
            ),
            HoldingBarRow(
                "512880",
                "示例证券ETF",
                85000,
                0.987,
                0.987,
                None,
                0.0,
                0.0,
                83895.0,
                quote_error="数据源未返回今日涨跌幅",
                price_basis="成本估值",
            ),
        ]
        paper_failures = [
            Failure("示例电气(000002)", "东方财富网络异常"),
            Failure("示例证券ETF(512880)", "数据源未返回今日涨跌幅"),
        ]
        paper_html = build_paper_holdings_html(
            account_name="示例多因子盘",
            strategy_id="multi_factor",
            enabled=True,
            cash=638_100.0,
            initial_cash=1_000_000.0,
            holdings=paper_rows,
            index_items=paper_index,
            sparklines={"600001": generic_spark},
            failures=paper_failures,
            warn_title="2/3 只持仓今日行情获取失败",
        )
        paper_empty_html = build_paper_holdings_html(
            account_name="示例空仓盘",
            strategy_id="trend",
            enabled=False,
            cash=1_000_000.0,
            initial_cash=1_000_000.0,
            holdings=[],
            index_items=paper_index,
        )
        assert 'class="mood"' in paper_html and 'class="mood"' in paper_empty_html
        rank_rows_15 = tuple(
            RankRow(
                rank=i + 1,
                code=f"600{100 + i:03d}",
                name=(
                    "东方财富",
                    "中际旭创",
                    "宁德时代",
                    "贵州茅台",
                    "中芯国际",
                    "工业富联",
                    "寒武纪-U",
                    "新易盛",
                    "中信证券",
                    "比亚迪",
                    "立讯精密",
                    "海光信息",
                    "紫金矿业",
                    "招商银行",
                    "中国平安",
                )[i],
                price=24.5 + i * 11.3,
                change_pct=(
                    4.82,
                    7.35,
                    -1.64,
                    0.85,
                    3.12,
                    -2.45,
                    9.81,
                    5.10,
                    -0.35,
                    1.42,
                    0.0,
                    -3.28,
                    2.15,
                    0.64,
                    -1.05,
                )[i],
                metric=(18.6 - i * 0.9) * 1e9,
                metric_label="成交额",
                turnover_pct=1.8 + i * 0.45,
                amount=(18.6 - i * 0.9) * 1e9,
                volume=(320.0 - i * 15.0) * 1e4,
                sector=(
                    "证券",
                    "通信设备",
                    "电池",
                    "白酒",
                    "半导体",
                    "消费电子",
                    "半导体",
                    "通信设备",
                    "证券",
                    "汽车整车",
                    "消费电子",
                    "半导体",
                    "贵金属",
                    "银行",
                    "保险",
                )[i],
            )
            for i in range(15)
        )
        rank_amount_snap = RankSnapshot(
            rank_by="amount",
            rank_by_label="成交额",
            unit_hint="元",
            high_first=True,
            caveat=RANKING_CAVEAT,
            rows=rank_rows_15[:10],
            provider="eastmoney",
            scope="沪深A",
        )
        rank_amount_bottom_rows = tuple(
            RankRow(
                rank=i + 1,
                code=f"00{3100 + i:04d}",
                name=f"地量个股{i + 1}",
                price=6.4 + i * 0.7,
                change_pct=((i % 5) - 2) * 0.95,
                metric=(1.8 + i * 0.35) * 1e6,
                metric_label="成交额",
                turnover_pct=0.18 + i * 0.04,
                amount=(1.8 + i * 0.35) * 1e6,
                volume=(2800.0 + i * 420.0),
                sector="纺织服饰",
            )
            for i in range(10)
        )
        rank_amount_bottom_snap = RankSnapshot(
            rank_by="amount",
            rank_by_label="成交额",
            unit_hint="元",
            high_first=False,
            caveat=RANKING_CAVEAT,
            rows=rank_amount_bottom_rows,
            provider="eastmoney",
            scope="沪深A",
        )
        rank_amount_html = build_market_rank_html(
            snapshot=rank_amount_snap,
            bottom_snapshot=rank_amount_bottom_snap,
            index_items=idx_items,
            sparklines={r.code: generic_spark for r in (*rank_rows_15[:10], *rank_amount_bottom_rows)},
            sources=("eastmoney",),
        )
        rank_rows_20 = tuple(
            RankRow(
                rank=i + 1,
                code=f"00{2000 + i:04d}",
                name=f"放量示例{i + 1}",
                price=8.5 + i * 0.9,
                change_pct=((i % 7) - 3) * 1.35,
                metric=(6.5 - i * 0.22) * 1e8,
                metric_label="成交量",
                turnover_pct=4.2 + i * 0.3,
                amount=(5.8 - i * 0.2) * 1e9,
                volume=(6.5 - i * 0.22) * 1e8,
                sector=None,
            )
            for i in range(10)
        )
        rank_vol_bottom = tuple(
            RankRow(
                rank=i + 1,
                code=f"00{4000 + i:04d}",
                name=f"缩量示例{i + 1}",
                price=12.0 + i * 0.6,
                change_pct=((i % 5) - 2) * 0.8,
                metric=(1.2 + i * 0.15) * 1e5,
                metric_label="成交量",
                turnover_pct=0.15 + i * 0.03,
                amount=(1.5 + i * 0.2) * 1e6,
                volume=(1.2 + i * 0.15) * 1e5,
                sector=None,
            )
            for i in range(10)
        )
        rank_volume_snap = RankSnapshot(
            rank_by="volume",
            rank_by_label="成交量",
            unit_hint="股",
            high_first=True,
            caveat=RANKING_CAVEAT,
            rows=rank_rows_20,
            provider="sina",
            scope="沪深A",
        )
        rank_volume_bottom_snap = RankSnapshot(
            rank_by="volume",
            rank_by_label="成交量",
            unit_hint="股",
            high_first=False,
            caveat=RANKING_CAVEAT,
            rows=rank_vol_bottom,
            provider="sina",
            scope="沪深A",
        )
        rank_volume_html = build_market_rank_html(
            snapshot=rank_volume_snap,
            bottom_snapshot=rank_volume_bottom_snap,
            index_items=idx_items,
            sparklines={r.code: generic_spark for r in (*rank_rows_20, *rank_vol_bottom[:-1])},
            sources=("sina",),
            failures=[Failure("缩量示例10(004009)", "分时接口超时")],
        )
        rank_board_rows = tuple(
            RankRow(
                rank=i + 1,
                code=f"BK10{20 + i:02d}",
                name=("半导体", "软件开发", "证券", "通信设备", "电池", "汽车整车", "消费电子", "光伏设备")[i],
                price=1200.0 + i * 85.5,
                change_pct=(4.15, 2.86, -0.72, 5.42, -1.35, 1.18, 0.45, -2.10)[i],
                metric=(118.0 - i * 11.5) * 1e9,
                metric_label="成交额",
                turnover_pct=3.8 - i * 0.25,
                amount=(118.0 - i * 11.5) * 1e9,
                volume=(680.0 - i * 55.0) * 1e4,
                sector=None,
                secid=f"90.BK10{20 + i:02d}",
                lead_name=(
                    "寒武纪-U",
                    "科大讯飞",
                    "东方财富",
                    "中际旭创",
                    "宁德时代",
                    "比亚迪",
                    "立讯精密",
                    "隆基绿能",
                )[i],
                lead_change_pct=(9.81, 6.45, 2.30, 10.02, 3.12, 4.05, 2.88, 1.75)[i],
            )
            for i in range(8)
        )
        rank_board_bottom = tuple(
            RankRow(
                rank=i + 1,
                code=f"BK15{10 + i:02d}",
                name=("燃料电池", "长材", "熟食", "食用菌", "印刷", "印染", "公交", "信托")[i],
                price=510.0 + i * 120.0,
                change_pct=(-1.15, -0.57, -0.25, 0.03, 0.08, 0.61, 0.15, -0.99)[i],
                metric=(18.9 + i * 14.2) * 1e6,
                metric_label="成交额",
                turnover_pct=0.35 + i * 0.11,
                amount=(18.9 + i * 14.2) * 1e6,
                volume=(1.45 + i * 1.1) * 1e4,
                sector=None,
                secid=f"90.BK15{10 + i:02d}",
                lead_name=(
                    "亿华通-U",
                    "三钢闽光",
                    "紫燕食品",
                    "华绿生物",
                    "东港股份",
                    "富春染织",
                    "江西长运",
                    "陕国投A",
                )[i],
                lead_change_pct=(1.16, 0.40, 0.26, 0.54, 1.09, 3.29, 0.87, -0.74)[i],
            )
            for i in range(8)
        )
        rank_board_html = build_market_rank_html(
            snapshot=RankSnapshot(
                rank_by="amount",
                rank_by_label="成交额",
                unit_hint="元",
                high_first=True,
                caveat=RANKING_CAVEAT,
                rows=rank_board_rows,
                provider="eastmoney",
                scope="行业板块",
            ),
            bottom_snapshot=RankSnapshot(
                rank_by="amount",
                rank_by_label="成交额",
                unit_hint="元",
                high_first=False,
                caveat=RANKING_CAVEAT,
                rows=rank_board_bottom,
                provider="eastmoney",
                scope="行业板块",
            ),
            index_items=idx_items,
            sparklines={r.code: generic_spark for r in (*rank_board_rows, *rank_board_bottom)},
            sources=("eastmoney",),
        )
        assert 'data-columns="2"' in rank_amount_html and "沪深A股成交额榜" in rank_amount_html
        assert "成交额前排" in rank_amount_html and "成交额后排" in rank_amount_html and ">末1<" in rank_amount_html
        assert 'data-columns="2"' in rank_volume_html and "沪深A股成交量榜" in rank_volume_html
        assert "成交量 650.0万手" in rank_volume_html and "数据来源：新浪财经" in rank_volume_html
        assert "行业板块成交额榜" in rank_board_html and "板块成交额前排" in rank_board_html
        assert "板块成交额后排" in rank_board_html and "领涨 寒武纪-U +9.81%" in rank_board_html
        for subdir, label, width, html in (
            (None, "watchlist-3", watchlist_width(3), watch_html),
            (None, "fund", FUND_WIDTH, fund_html),
            (None, "rank-amount", rank_page_width(10), rank_amount_html),
            (None, "rank-board-industry", rank_page_width(8), rank_board_html),
            (None, "rank-volume-2col", rank_page_width(10), rank_volume_html),
            (None, "overview", OVERVIEW_WIDTH, overview_html),
            (None, "all-weather", WEATHER_WIDTH, weather_html),
            ("extras", "paper-holdings", PAPER_HOLDINGS_WIDTH, paper_html),
            ("extras", "paper-holdings-empty", PAPER_HOLDINGS_WIDTH, paper_empty_html),
        ):
            png = await render_html(html, width=width, label=label)
            _save_evidence(subdir, label, png, min_w=round(width * 1.5), min_h=300)

    asyncio.run(_run())


def test_etf_basket_comparison_render_and_stale_quote(require_render_runtime: None) -> None:
    """ETF 图同屏比较个股与行业；缺当日报价时整只篮子不估价。"""
    from SayuStock.stock_info.etf_compare import (
        UNKNOWN_INDUSTRY,
        FundValue,
        TargetStock,
        BasketResult,
        value_basket,
        comparison_stocks,
    )
    from SayuStock.stock_info.draw_etf_compare import WIDTH, _industry_pies, build_comparison_html
    from SayuStock.utils.market.adapters.etf_basket import CreationBasket, parse_creation_basket

    quote = _quote("600519", "贵州茅台", 100, 0, None)
    stamp = datetime(2026, 8, 24, 10, 42)
    xml = """<ETF>
      <FundInstrumentID>515170</FundInstrumentID><TradingDay>20260824</TradingDay><RecordNumber>2</RecordNumber>
      <Item><InstrumentID>600519</InstrumentID><InstrumentName>贵州茅台</InstrumentName>
      <Quantity>200</Quantity><UnderlyingSecurityID>101</UnderlyingSecurityID></Item>
      <Item><InstrumentID>600887</InstrumentID><InstrumentName>伊利股份</InstrumentName>
      <Quantity>0</Quantity><UnderlyingSecurityID>101</UnderlyingSecurityID></Item>
    </ETF>""".encode()
    basket = parse_creation_basket(xml, "515170", stamp.date())
    assert isinstance(basket, CreationBasket)
    assert len(basket.stocks) == 1 and basket.zero_stocks == ("600887",)
    assert isinstance(parse_creation_basket(xml, "515170", stamp.date() - timedelta(days=1)), str)
    assert isinstance(
        parse_creation_basket(xml.replace(b"<RecordNumber>2", b"<RecordNumber>3"), "515170", stamp.date()), str
    )
    stale = replace(quote, as_of=stamp - timedelta(days=1))
    assert isinstance(value_basket(basket, "食品饮料ETF华夏", {"sh600519": stale}), str)
    fund = value_basket(basket, "食品饮料ETF华夏", {"sh600519": quote})
    assert isinstance(fund, FundValue)
    assert fund.weight("600519") == 100
    other = replace(fund, code="516900", name="食品饮料ETF华安")
    result = BasketResult((fund, other), (Failure("159843", "缺当日报价"),))
    html, text = build_comparison_html(result, "ETF 持仓对比", TargetStock("600519", "贵州茅台"))
    assert "重点股票权重" in html and "申万二级行业" in html and html.count('r="54"') == 2
    assert "ex-warn-panel" in html and "extra-foot" in html and "数据来源：沪深交易所" in html
    assert "本次未纳入的项目" in html and "159843" in text and "100.00%" in text
    assert "篮子现金和零股数项不计入" in text and "1 只计价股票参与估算" in text
    assert html.count('class="ring-count">1') == 2
    png = asyncio.run(render_html(html, width=WIDTH, label="ETF 持仓对比"))
    _save_evidence("extras", "etf-compare", png, min_w=round(WIDTH * 1.5), min_h=300)
    industries = {f"行业{i}": 18.0 for i in range(5)}
    industries.update({"小权重行业": 6.0, UNKNOWN_INDUSTRY: 4.0})
    comparison = replace(result, funds=(fund, replace(other, industries=industries)))
    html, text = build_comparison_html(comparison, "ETF 申赎篮子对比", TargetStock("600887", "伊利股份"))
    assert "其余二级行业" in html and UNKNOWN_INDUSTRY in html and f"{UNKNOWN_INDUSTRY} 4.00%" in text
    assert "伊利股份：515170 零股数" in text
    common = replace(fund, industries={"行业0": 100.0})
    left, right = _industry_pies((common, comparison.funds[1]))
    assert left[0].label == right[0].label == "行业0" and left[0].color == right[0].color
    assert [part.label for part in right[-2:]] == ["其余二级行业", UNKNOWN_INDUSTRY]
    concentrated = replace(fund, stocks={f"60051{i}": ("高权重", 100 / 9) for i in range(9)})
    diversified = replace(other, stocks={"600887": ("伊利股份", 0.8)})
    assert "600887" in [stock.code for stock in comparison_stocks((concentrated, diversified), None)[:6]]


def test_etf_pcf_cache_shares_downloads_and_refreshes(monkeypatch: pytest.MonkeyPatch) -> None:
    from collections import OrderedDict

    from SayuStock.utils.market.adapters import etf_basket
    from SayuStock.utils.market.adapters.etf_basket import BasketStock, CreationBasket, fetch_creation_basket

    day = date(2026, 11, 17)
    now = 100.0
    calls: list[date] = []
    started, release = asyncio.Event(), asyncio.Event()

    async def download(code: str, trade_day: date) -> CreationBasket | str:
        calls.append(trade_day)
        started.set()
        await release.wait()
        if len(calls) == 3:
            return "申赎清单接口暂时不可用"
        return CreationBasket(code, trade_day, (BasketStock("sh600519", "贵州茅台", 100),), ())

    monkeypatch.setattr(etf_basket, "_PCF_CACHE", OrderedDict())
    monkeypatch.setattr(etf_basket, "monotonic", lambda: now)
    monkeypatch.setattr(etf_basket, "_download_creation_basket", download)

    async def run() -> None:
        nonlocal now
        first = asyncio.create_task(fetch_creation_basket("515170", day))
        await started.wait()
        second = asyncio.create_task(fetch_creation_basket("515170", day))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        result = await second
        assert isinstance(result, CreationBasket)
        assert await fetch_creation_basket("515170", day) is result
        assert calls == [day]

        tomorrow = day + timedelta(days=1)
        result = await fetch_creation_basket("515170", tomorrow)
        assert isinstance(result, CreationBasket) and result.day == tomorrow
        now += etf_basket._PCF_CACHE_TTL_SECONDS + 1
        assert isinstance(await fetch_creation_basket("515170", day), str)
        assert isinstance(await fetch_creation_basket("515170", day), CreationBasket)
        assert calls == [day, tomorrow, day, day]

    asyncio.run(run())


def test_etf_quotes_share_in_flight_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from SayuStock.utils.market.adapters import etf_basket
    from SayuStock.utils.market.adapters.etf_basket import fetch_batch_quotes

    calls: list[tuple[str, ...]] = []
    started, release = asyncio.Event(), asyncio.Event()

    async def download(symbols: tuple[str, ...]) -> dict[str, Quote]:
        calls.append(symbols)
        started.set()
        await release.wait()
        return {symbols[0]: _quote("600519", "贵州茅台", 100, 0, None)}

    monkeypatch.setattr(etf_basket, "_download_batch_quotes", download)

    async def run() -> None:
        keys = ("sh600519", "sz000001")
        first = asyncio.create_task(fetch_batch_quotes(keys))
        await started.wait()
        second = asyncio.create_task(fetch_batch_quotes(("sz000001", "sh600519", "sh600519")))
        await asyncio.sleep(0)
        release.set()
        left, right = await asyncio.gather(first, second)
        assert left == right and left is not right and calls == [keys]
        assert await fetch_batch_quotes(keys) == left and calls == [keys, keys]

    asyncio.run(run())


def test_etf_large_basket_values_all_stocks(monkeypatch: pytest.MonkeyPatch) -> None:
    from SayuStock.stock_info import etf_compare
    from SayuStock.utils.market import set_market
    from SayuStock.utils.market.errors import network_error
    from SayuStock.stock_info.etf_compare import TargetStock, SearchResult, load_baskets
    from SayuStock.utils.market.adapters.sina import provider as sina_provider
    from SayuStock.stock_info.draw_etf_compare import build_search_html
    from SayuStock.utils.market.adapters.tencent import provider as tencent_provider
    from SayuStock.utils.market.adapters.etf_basket import ListedFund, CreationBasket, parse_creation_basket

    day = date(2026, 11, 17)
    codes = [str(600000 + i) for i in range(406)]
    rows = "".join(
        f"<Item><InstrumentID>{code}</InstrumentID><Quantity>{1 if i < 100 else 2}</Quantity>"
        "<UnderlyingSecurityID>101</UnderlyingSecurityID></Item>"
        for i, code in enumerate(codes)
    )
    xml = (
        "<ETF><FundInstrumentID>562560</FundInstrumentID><TradingDay>20261117</TradingDay>"
        f"<RecordNumber>406</RecordNumber>{rows}</ETF>"
    ).encode()
    basket = parse_creation_basket(xml, "562560", day)
    assert isinstance(basket, CreationBasket) and len(basket.stocks) == 406

    batch_sizes: list[int] = []
    missing: set[str] = set()
    stale: set[str] = set()
    tencent_down = False

    async def fetch_quotes(symbols: list[str]) -> dict[str, str] | MarketError:
        if tencent_down:
            return network_error("腾讯超时", provider="tencent")
        batch_sizes.append(len(symbols))
        return {
            symbol: "~".join(
                [
                    "1",
                    symbol[2:],
                    symbol[2:],
                    "10",
                    *([""] * 26),
                    "20261116150000" if symbol in stale else "20261117150000",
                    *([""] * 7),
                ]
            )
            for symbol in symbols
            if symbol not in missing
        }

    async def fetch_sina_quotes(symbols: list[str]) -> dict[str, str]:
        return {
            symbol: ",".join(
                [
                    symbol[2:],
                    "10",
                    "10",
                    "10",
                    "10",
                    "10",
                    *([""] * 24),
                    "2026-11-17",
                    "15:00:00",
                    "",
                ]
            )
            for symbol in symbols
        }

    async def fetch_basket(code: str, trade_day: date) -> CreationBasket:
        assert code == basket.code and trade_day == day
        return basket

    async def fetch_index(_code: str) -> str:
        return ""

    set_market(None)
    monkeypatch.setattr(tencent_provider, "fetch_qt_lines", fetch_quotes)
    monkeypatch.setattr(sina_provider, "fetch_hq_lines", fetch_sina_quotes)
    monkeypatch.setattr(etf_compare, "fetch_creation_basket", fetch_basket)
    monkeypatch.setattr(etf_compare, "fetch_tracked_index", fetch_index)
    try:
        stock = TargetStock(codes[0], "目标股")
        preview = asyncio.run(load_baskets([basket.code], day=day, target=stock, preview=True))
        assert not batch_sizes and not preview.funds and not preview.failures
        assert [(item.code, item.stock_count) for item in preview.membership_only] == [(basket.code, 406)]
        candidates = (ListedFund(basket.code, "中证A500ETF"),)
        _, text = build_search_html(SearchResult(stock, date(2026, 9, 30), candidates, 1, 1, preview))
        assert "当日篮子包含目标股 · 仅核验成分" in text and "406 只成分股有正股数" in text

        result = asyncio.run(load_baskets([basket.code], day=day, target=stock))
        assert batch_sizes == [60] * 6 + [47]
        assert len(result.funds) == 1 and not result.membership_only and not result.failures
        value = result.funds[0]
        assert len(value.stocks) == 406 and value.providers == ("tencent",)
        assert value.weight(codes[0]) == pytest.approx(100 / 712)
        assert value.weight(codes[-1]) == pytest.approx(200 / 712)

        stale.add(basket.stocks[-1].symbol)
        suspended = asyncio.run(load_baskets([basket.code], day=day))
        assert len(suspended.funds) == 1 and suspended.funds[0].stale_stocks == (codes[-1],)
        stale.clear()

        tencent_down = True
        fallback = asyncio.run(load_baskets([basket.code], day=day))
        assert len(fallback.funds) == 1 and fallback.funds[0].providers == ("sina",)
        tencent_down = False

        missing.add(basket.stocks[-1].symbol)
        result = asyncio.run(load_baskets([basket.code], day=day))
        assert not result.funds and result.failures == (Failure(basket.code, f"{codes[-1]}缺当日报价"),)
    finally:
        set_market(None)


@pytest.mark.parametrize("retry_succeeds", [True, False])
def test_etf_search_retries_page_and_reports_completed_pages(
    monkeypatch: pytest.MonkeyPatch, retry_succeeds: bool
) -> None:
    from contextlib import asynccontextmanager
    from collections.abc import AsyncIterator

    from aiohttp import ClientTimeout

    from SayuStock.stock_info import etf_compare
    from SayuStock.utils.market.adapters import etf_basket
    from SayuStock.stock_info.etf_compare import TargetStock, BasketResult, SearchResult, search_listed_funds
    from SayuStock.stock_info.draw_etf_compare import build_search_html
    from SayuStock.utils.market.adapters.etf_basket import ListedFund

    day = date(2026, 11, 17)
    period = date(2026, 9, 30)
    stock = TargetStock("601138", "工业富联")
    first = tuple(ListedFund(f"51588{i}", f"通信ETF{i}") for i in range(10))
    industrial = ListedFund("159075", "工业互联网ETF")
    manufacturing = ListedFund("516800", "智能制造ETF")
    pages = {1: first, 2: (first[0], industrial), 3: (ListedFund("000001", "场外基金"),), 4: (manufacturing,)}
    requested: list[tuple[int, float | None]] = []
    sampled: list[list[str]] = []

    class Response:
        status = 200

        def __init__(self, page: int) -> None:
            self.page = page

        async def json(self, *, content_type: None) -> dict[str, object]:
            assert content_type is None
            return {
                "success": True,
                "pages": 12,
                "data": [
                    {"HOLDER_CODE": f.code, "HOLDER_NAME": f.name, "REPORT_DATE": period.isoformat()}
                    for f in pages[self.page]
                ],
            }

    class Session:
        @asynccontextmanager
        async def get(self, _url: str, *, params: dict[str, str], timeout: ClientTimeout) -> AsyncIterator[Response]:
            assert (params["SCode"], params["ReportDate"], params["pageSize"]) == (
                stock.code,
                period.isoformat(),
                "100",
            )
            page = int(params["pageNum"])
            requested.append((page, timeout.total))
            if page == 4 and (timeout.total == 4 or not retry_succeeds):
                raise TimeoutError
            yield Response(page)

    @asynccontextmanager
    async def client_session(**_kwargs: object) -> AsyncIterator[Session]:
        yield Session()

    async def load_baskets(codes: list[str], *, day: date, target: TargetStock, preview: bool) -> BasketResult:
        assert target == stock and day == date(2026, 11, 17) and preview
        sampled.append(codes)
        return BasketResult((), tuple(Failure(code, "缺当日报价") for code in codes))

    monkeypatch.setattr(etf_basket, "ClientSession", client_session)
    monkeypatch.setattr(etf_compare, "load_baskets", load_baskets)
    result = asyncio.run(search_listed_funds(stock, day))
    assert isinstance(result, SearchResult)
    expected = (*first, industrial, manufacturing) if retry_succeeds else (*first, industrial)
    assert result.candidates == expected
    assert sampled[0][:2] == [first[0].code, industrial.code] and len(sampled[0]) == 8
    assert requested[0] == (1, 4) and set(requested) == {(1, 4), (2, 4), (3, 4), (4, 4), (4, 2)}
    _, summary = build_search_html(result)
    assert "数据源共 12 页" in summary and "本轮无可估算权重" in summary
    if retry_succeeds:
        assert "4/4 页" in summary and "12 只 ETF 候选" in summary and manufacturing.code in sampled[0]
    else:
        assert "3/4 页" in summary and "11 只 ETF 候选" in summary
        assert "持仓披露第 4 页" in summary and "短重试一次后仍未取得数据" in summary


def test_watchlist_and_fund_partial_or_full_failure_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    """自选与基金持仓部分/全失败不得静默少画，必须出警告 HTML 与 AI 文字。"""
    ai_texts: list[str] = []
    htmls: list[str] = []

    class _FakeMarket:
        def __init__(self, ok: set[str]) -> None:
            self._ok = ok

        async def intraday(self, query: str, *, ndays: int = 1) -> IntradaySeries | MarketError:
            _ = ndays
            if query not in self._ok:
                return not_found("标的不存在", provider="eastmoney")
            q = _quote(query, f"名称{query}", 1680.0, 1.2, 20.0)
            return IntradaySeries(
                q.symbol,
                (IntradayPoint(datetime(2026, 10, 20, 9, 30), 1680.0, 1680.0, 1680.0, 1680.0, 1.0, 1.0, 1680.0),),
                q,
                provider="eastmoney",
            )

        async def quote(self, query: str) -> Quote | MarketError:
            if query not in self._ok:
                return not_found("标的不存在", provider="eastmoney")
            return _quote(query, f"名称{query}", 1680.0, 1.2, 20.0)

    async def fake_render(html: str, **_kwargs: object) -> bytes:
        htmls.append(html)
        return b"\x89PNG"

    df: ModuleType = importlib.import_module("SayuStock.stock_info.draw_fund_info")
    dmi: ModuleType = importlib.import_module("SayuStock.stock_info.draw_my_info")
    for mod in (df, dmi):
        monkeypatch.setattr(mod, "ai_return", ai_texts.append)
        monkeypatch.setattr(mod, "render_html", fake_render)

    async def _no_index(_names: list[str]) -> list[object]:
        return []

    async def _no_watch(_m: object) -> list[Quote | None]:
        return [None] * 4

    async def _fake_code(_c: str) -> tuple[str, str, str]:
        return ("1.000005", "易方达蓝筹精选", "基金")

    async def _fake_pos(_c: str) -> dict[str, object]:
        return {
            "Expansion": "2026-09-30",
            "Datas": [
                {"ShareCode": "600519", "ShareName": "贵州茅台", "ShareProportion": "8.50"},
                {"ShareCode": "300750", "ShareName": "宁德时代", "ShareProportion": "6.20"},
            ],
        }

    async def _fake_uids(_u: str, _b: str, game_name: str | None = None) -> list[str]:
        _ = game_name
        return ["1.600519", "0.300750"]

    monkeypatch.setattr(df, "quote_index_items", _no_index)
    monkeypatch.setattr(df, "get_code_id", _fake_code)
    monkeypatch.setattr(df, "get_fund_pos_list", _fake_pos)
    monkeypatch.setattr(df, "get_market", lambda: _FakeMarket({"600519"}))
    assert asyncio.run(df.draw_fund_info("000005")) == b"\x89PNG"
    assert "⚠ 东方财富未找到标的" in htmls[-1] and ai_texts and "宁德时代" in ai_texts[-1]

    monkeypatch.setattr(dmi, "_watch_index_quotes", _no_watch)
    monkeypatch.setattr(dmi.SsBind, "get_uid_list_by_game", staticmethod(_fake_uids))
    monkeypatch.setattr(dmi, "get_market", lambda: _FakeMarket(set()))
    ev = SimpleNamespace(at=None, user_id="u1", bot_id="b1")
    assert asyncio.run(dmi.draw_my_stock_img(ev)) == b"\x89PNG"
    assert 'class="column warn"' in htmls[-1] and "600519" in htmls[-1]


def test_kronos_lazy_torch_and_forecast_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Kronos torch 懒加载提示、模型/设备配置切换隔离缓存及冷热缓存保底 ai_return。"""
    monkeypatch.setitem(sys.modules, "torch", None)
    assert dm._resolve_kronos_device("cuda:0") == "cpu"
    frame = dm.fill_kline_by_kronos(_kline_series("预测测试", n=80))
    assert frame is not None
    res_no_torch = dm.gdf(frame, _kline_series("预测测试", n=80))
    assert isinstance(res_no_torch, str) and "torch" in res_no_torch

    series = _kline_series("预测缓存", n=80, seed=7)

    class _FakeMarket:
        async def kline(self, *_args: object) -> KlineSeries:
            return series

    class _FakeBot:
        async def send(self, *_args: object) -> None:
            pass

    async def _code_id(market: str) -> tuple[str, str, str]:
        return ("1.600000", market, "股票")

    draws: list[dm.KronosRunConfig] = []
    got: list[str] = []
    config = dm.KronosRunConfig("tokenizer/a", "model/a", "cpu")

    def fake_gdf(_df: object, _bars: object, conf: dm.KronosRunConfig) -> ChartPage:
        draws.append(conf)
        return _forecast_sample()

    async def fake_chart(_page: object) -> bytes:
        return _fixture_png()

    async def _run() -> None:
        nonlocal config
        monkeypatch.setattr(render_cache, "DATA_PATH", tmp_path)
        monkeypatch.setattr(dm, "get_market", _FakeMarket)
        monkeypatch.setattr(dm, "get_code_id", _code_id)
        monkeypatch.setattr(dm, "get_full_security_code", lambda code: code)
        monkeypatch.setattr(dm, "kronos_run_config", lambda: config)
        monkeypatch.setattr(dm, "gdf", fake_gdf)
        monkeypatch.setattr(dm, "render_chart", fake_chart)
        monkeypatch.setattr(dm, "ai_return", got.append)
        for _ in range(2):
            out = await dm.draw_ai_kline_with_forecast("预测缓存", _FakeBot())
            assert isinstance(out, str) and b64decode(out.removeprefix("base64://")) == _fixture_png()
        config = dm.KronosRunConfig("tokenizer/a", "model/b", "cuda:0")
        await dm.draw_ai_kline_with_forecast("预测缓存", _FakeBot())
        assert len(got) == 3 and got[0] == got[1] and len(draws) == 2 and len(list(tmp_path.glob("*.png"))) == 2

    asyncio.run(_run())


def test_papertrade_trade_marks_page_render(require_render_runtime: None) -> None:
    """单票日 K 买卖点页：真渲染出图，同日同向合并成一个标记，表与提示都在。"""
    series = _kline_series("示例股份", n=120)
    bars = series.bars
    day = [bar.ts.date().isoformat() for bar in bars]
    trades = [
        TradePoint(day[6], "10:31", "buy", 11.2, 1000),
        TradePoint(day[20], "14:02", "sell", 12.4, 1000),
        TradePoint(day[40], "09:41", "buy", 11.8, 800),
        TradePoint(day[40], "10:12", "buy", 11.6, 400),
    ]
    svg = build_trade_kline_svg(bars, trades, width=TRADES_CHART_W, height=TRADES_CHART_H)
    assert svg.count("建仓 ") == 2 and svg.count("清仓 ") == 1
    assert "11.73 × 1,200股 · 2笔" in svg
    assert svg.count('rx="4"') == 3 and svg.count('stroke-dasharray="3 3"') == 3
    html = build_papertrade_trades_html(
        eyebrow="模拟盘买卖点",
        title="示例盘 · 示例股份",
        subtitle=f"策略 multi_factor · 成交区间 08-01 → {bars[-1].ts.strftime('%m-%d')} · 日 K 120 根",
        badge="600001",
        badge_tone="info",
        metrics=(
            Metric("成交笔数", "4", note="买 3 · 卖 1"),
            Metric("已实现盈亏", "+1,200", "up"),
            Metric("卖出胜率", "100%", note="1/1"),
            Metric("当前持仓", "1,200 股", note="成本 11.60"),
            Metric("持仓收益率", "+10.34%", "up", note="2 段持仓，明细见下"),
        ),
        svg=svg,
        empty="",
        chart_caption="淡蓝底为持仓区间 · 细线为 MA5 / MA20 · K 线前复权，标注价格是真实成交价",
        trade_rows=[
            TradeRow("08-01 10:31", "买入", "up", "示例股份", "1,000", "11.20", "—", "flat"),
            TradeRow("08-20 14:02", "卖出", "down", "示例股份", "1,000", "12.40", "+1,200", "up"),
        ],
        trades_title="示例股份 全部成交",
        note="同盘其他有成交的票：示例电子(600002)。发「模拟盘买卖点 <代码>」切换。",
        failures=[Failure("示例股份(600001)", "东方财富网络异常")],
        warn_title="⚠ 示例股份(600001) 日 K 获取失败",
        footer="数据来源：东方财富 | SayuStock 模拟盘买卖点",
        period_rows=[
            PeriodRow(
                "08-01 → 08-20", "已清仓", "11.20 → 12.40", "+10.71%", "up", "11,205", "+1,200", "up", "+10.71%", "up"
            ),
            PeriodRow(
                "08-21 → 持仓中", "持仓中", "11.80 → 12.10", "+2.54%", "up", "14,160", "+360", "up", "+2.54%", "up"
            ),
        ],
    )
    assert "trade-chart-panel" in html and "paper-trade-col" in html and "ex-warn-panel" in html
    assert "trade-period" in html and "持仓中" in html
    assert "legend-dot band" in html and "trade-note" in html and "trade-caption" in html
    png = asyncio.run(render_html(html, width=TRADES_WIDTH, label="模拟盘买卖点"))
    _save_evidence("extras", "paper-trades", png, min_w=round(TRADES_WIDTH * 1.5), min_h=600)


def test_papertrade_summary_page_render(require_render_runtime: None) -> None:
    """模拟盘汇总页：真渲染出图，净值曲线 + 日收益热力图 + 月度盈亏 + 双列按票表齐全。"""
    from SayuStock.stock_papertrade import render as paper_render
    from SayuStock.utils.papertrade_summary_html import (
        PAGE_W as SUMMARY_WIDTH,
        MonthBar,
        DayReturn,
        SummaryRow,
        EquityPoint,
        build_equity_svg,
        build_monthly_bars_svg,
        build_daily_heatmap_svg,
        build_papertrade_summary_html,
    )

    assert (paper_render.SUMMARY_W, paper_render.PAGE_W) == (SUMMARY_WIDTH, TRADES_WIDTH)

    days = [date(2026, 7, 1) + timedelta(days=i) for i in range(90)]

    def wave(i: int) -> float:
        base = sin(i / 9) * 3 + i / 30
        return base - 4.5 + (i - 61) / 6 if i >= 40 else base

    equity_pct = [wave(i) for i in range(90)]
    equity = [EquityPoint(day.strftime("%m-%d"), pct) for day, pct in zip(days, equity_pct, strict=True)]
    bench = [EquityPoint(day.strftime("%m-%d"), sin(i / 12) * 2) for i, day in enumerate(days)]
    dd = (equity_pct.index(max(equity_pct[:45])), 55)
    equity_svg = build_equity_svg(equity, bench, dd=dd, dd_label="最大回撤 -7.20%", height=260.0)
    assert equity_svg.startswith("<svg") and "盘" not in equity_svg

    day_returns = [DayReturn(day, equity_pct[i] - equity_pct[i - 1] if i else None) for i, day in enumerate(days)]
    heatmap_svg = build_daily_heatmap_svg(day_returns, height=132.0)
    assert heatmap_svg.startswith("<svg") and heatmap_svg.count("<rect") > 55 and "月" in heatmap_svg

    monthly_svg = build_monthly_bars_svg(
        [
            MonthBar("26-07", 12500.0),
            MonthBar("26-08", -8300.0),
            MonthBar("26-09", 21000.0),
            MonthBar("26-10", -4200.0),
        ],
        height=140.0,
    )
    assert monthly_svg.startswith("<svg") and "2.1万" in monthly_svg

    html = build_papertrade_summary_html(
        eyebrow="模拟盘汇总",
        title="示例盘 · 战绩总览",
        subtitle="策略 multi_factor · 成交区间 2026-07-01 → 12-10 · 净值快照 90 天",
        badge="21 只票",
        badge_tone="info",
        metrics=(
            Metric("成交笔数", "89", note="买 35 · 卖 54 · 21 只票"),
            Metric("已实现盈亏", "+37,190", "up", note="手续费 1,377"),
            Metric("胜率", "62%", "up", note="按持仓区间 13/21 · 按卖出笔 30/54"),
            Metric("盈亏比", "1.85", "up", note="盈利段总额 ÷ 亏损段总额"),
            Metric("平均持有", "9 天", note="21 段已清仓 · 3 段持仓中"),
            Metric("累计收益率", "+4.23%", "up", note="最大回撤 -7.20%（09-02→10-21）"),
        ),
        equity_svg=equity_svg,
        equity_caption="盘净值与沪深 300 均按各自首日归一为 0% · 绿色竖带为净值最大回撤区间（峰值 09-02 → 谷值 10-21）",
        monthly_svg=monthly_svg,
        heatmap_svg=heatmap_svg,
        heatmap_stats=(
            Metric("上涨", "48 天", "up"),
            Metric("下跌", "41 天", "down"),
            Metric("日胜率", "54%", "up", note="48/89"),
            Metric("最好", "+2.31%", "up", note="09-30"),
            Metric("最差", "-2.08%", "down", note="08-12"),
        ),
        heatmap_caption="按相邻收盘净值快照计算日收益率，红涨绿跌、颜色越深幅度越大；每周一列，周一至周五逐行",
        stock_rows=[
            SummaryRow("示例股份", "600001", "3", "2胜1负", "86,400", "+12,300", "up", "+14.24%", "up"),
            SummaryRow("示例电子", "600002", "1", "0胜1负", "42,100", "-3,210", "down", "-7.62%", "down"),
            SummaryRow("示例能源", "600003", "1", "1胜0负", "31,200", "+2,860", "up", "+9.17%", "up"),
        ],
        stocks_title="按票汇总（按盈亏降序）",
        note="带 * 的盈亏缺最新现价，只统计已实现部分。",
        failures=[Failure("沪深300(1.000300)", "东方财富网络异常")],
        warn_title="⚠ 基准数据获取失败",
        footer="数据来源：东方财富 | SayuStock 模拟盘汇总",
    )
    assert "summary-chart-panel" in html and "summary-stock" in html and "净值曲线" in html
    assert "最大回撤" in html and "按票汇总" in html and "月度已实现盈亏" in html
    assert "每日收益热力图" in html and "summary-heat-stats" in html and "summary-stock-cols" in html
    assert html.count('class="ss-row"') == 3 and "盈亏 / 收益率 / 投入" in html and ">86,400<" in html
    png = asyncio.run(render_html(html, width=SUMMARY_WIDTH, label="模拟盘汇总"))
    _save_evidence("extras", "paper-summary", png, min_w=round(SUMMARY_WIDTH * 1.5), min_h=600)
