"""行业云图、持仓分析、选股技术分析、宏观事件、快讯分发与通用排行核心测试。"""

from __future__ import annotations

import re
import asyncio
from typing import Literal
from pathlib import Path
from datetime import date, timedelta
from unittest.mock import patch

import pandas as pd
import pytest

from SayuStock.utils import market_ranking as mr, sector_resolve as sector_resolve_mod
from SayuStock.stock_news import _DIGEST_BATCH, _send_digest, _digest_payload, _throttled_send
from SayuStock.utils.news import (
    NewsFeed,
    NewsItem,
    id_newer,
    should_rebase,
    split_watermark,
)
from SayuStock.stock_macro import (
    repo as macro_repo,
    prompts as macro_prompts,
    knowledge as macro_kb,
)
from SayuStock.stock_analysis import screener, technical
from SayuStock.stock_cloudmap import data as cloudmap_data
from SayuStock.utils.constant import chinese_stocks
from SayuStock.utils.news.errors import NewsError, is_news_error, network_error
from SayuStock.utils.render_data import CloudmapRenderData, build_cloudmap_render_data
from SayuStock.utils.market.enums import BoardKind
from SayuStock.utils.market.models import (
    RANKING_CAVEAT,
    RankRow,
    BoardRow,
    BoardMembers,
    RankSnapshot,
    BoardSnapshot,
)
from SayuStock.utils.news.fallback import FallbackNews, resolve_order
from SayuStock.utils.update_stocks import merge_industry_levels
from SayuStock.utils.sector_resolve import (
    CONCEPT_MEMBER_CACHE_MINUTES,
    INDUSTRY_MEMBER_CACHE_MINUTES,
    DYNAMIC_CONCEPT_MEMBER_CACHE_MINUTES,
    match_sector_menu,
    normalize_sector_query,
    filter_snapshot_by_codes,
    local_industry_member_codes,
)
from SayuStock.stock_holdings_analysis import parse as ha_parse, quota as ha_quota, service as ha_service
from SayuStock.utils.database.macro_models import (
    MACRO_STATUS_OPEN,
    MACRO_STATUS_SETTLED,
    SayuMacroEvent,
)


def test_industry_cloudmap_sector_resolution_without_bk_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    """行业云图使用本地申万三级/板块菜单过滤热图成分，禁止每次请求拉全量 BK 行情。"""
    assert INDUSTRY_MEMBER_CACHE_MINUTES >= 30 * 24 * 60
    assert normalize_sector_query("水泥板块") == "水泥"
    menu = {"建筑材料": "BK1208", "水泥": "BK0424", "半导体": "BK1036"}
    assert match_sector_menu("水泥", menu) == ("水泥", "BK0424")
    assert match_sector_menu("不存在", menu) is None

    codes = local_industry_member_codes("水泥")
    assert codes is not None and "600585" in codes

    # 历史事故：l1 被 f100 细分名污染出伪小簇时，并集查询仍须返回完整 l2 成分
    semi = local_industry_member_codes("半导体")
    assert semi is not None and len(semi) >= 180
    assert {"688256", "603061", "688981", "002371"}.issubset(semi)
    med = local_industry_member_codes("医疗器械")
    assert med is not None and len(med) >= 130 and "688712" in med
    monkeypatch.setitem(
        chinese_stocks,
        "999999",
        {"name": "污染测试股", "industry_l1": "半导体", "industry_l2": "消费电子", "industry_l3": "消费电子"},
    )
    polluted = local_industry_member_codes("半导体")
    assert polluted is not None and {"688256", "688981"}.issubset(polluted)

    def _row(code: str, name: str, industry: str) -> BoardRow:
        return BoardRow(code, name, 20.0, 1.5, 1e8, 2e11, industry, None, None)

    hotmap = BoardSnapshot(
        BoardKind.HOTMAP,
        "大盘云图",
        (_row("600585", "海螺水泥", "建筑材料"), _row("600519", "贵州茅台", "食品饮料")),
        provider="eastmoney",
    )
    filtered = filter_snapshot_by_codes(hotmap, ["600585"], title="水泥", kind=BoardKind.INDUSTRY)
    assert isinstance(filtered, BoardSnapshot) and [r.code for r in filtered.rows] == ["600585"]
    assert filtered.kind == BoardKind.INDUSTRY and filtered.provider == "eastmoney"
    cloud = build_cloudmap_render_data(
        BoardSnapshot(BoardKind.INDUSTRY, "水泥", filtered.rows), "行业云图", "水泥", layer=1
    )
    assert isinstance(cloud, CloudmapRenderData) and [leaf.name for leaf in cloud.leaves] == ["海螺水泥"]

    class _MenuPort:
        def __init__(self) -> None:
            self.board_calls = 0
            self.hotmap_calls = 0

        async def sector_menu(self, kind: Literal["industry", "concept"]) -> dict[str, str]:
            _ = kind
            return dict(menu)

        async def board(self, *_args: object, **_kwargs: object) -> BoardSnapshot:
            self.board_calls += 1
            return hotmap

        async def hotmap(self) -> BoardSnapshot:
            self.hotmap_calls += 1
            return hotmap

        async def batch_quotes(self, symbols: object) -> object:
            from SayuStock.utils.market.errors import unsupported

            _ = symbols
            return unsupported("test stub", provider="test")

    fake = _MenuPort()
    monkeypatch.setattr(sector_resolve_mod, "get_market", lambda: fake)
    monkeypatch.setattr(cloudmap_data, "get_market", lambda: fake)
    result = asyncio.run(cloudmap_data.CLOUDMAP_DATA_SERVICE.fetch("行业云图", "水泥", None, None))
    assert isinstance(result.raw_data, BoardSnapshot)
    assert [r.name for r in result.raw_data.rows] == ["海螺水泥"]
    assert result.raw_data.kind == BoardKind.INDUSTRY and result.raw_data.provider == "eastmoney"
    assert fake.board_calls == 0 and fake.hotmap_calls == 1


def test_concept_cloudmap_hotmap_cache_and_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """概念云图走 board_members 缓存 ∩ hotmap，零并发 board()；空交集或失败回退 board()。"""
    import os
    import time

    from SayuStock.utils.market.enums import AssetClass
    from SayuStock.utils.market.errors import MarketError, network_error
    from SayuStock.utils.market.models import Quote, SymbolRef
    from SayuStock.utils.market.display import source_footer

    assert CONCEPT_MEMBER_CACHE_MINUTES == 24 * 60 and DYNAMIC_CONCEPT_MEMBER_CACHE_MINUTES == 60
    monkeypatch.setattr(sector_resolve_mod, "_member_mem", {})
    monkeypatch.setattr(
        sector_resolve_mod,
        "get_file",
        lambda market, suffix, sector=None, sp=None: tmp_path / f"{market}_{sector}_{sp}_data.{suffix}",
    )

    def _row(code: str, name: str, industry: str) -> BoardRow:
        return BoardRow(code, name, 20.0, 2.5, 1e8, 2e11, industry, None, None)

    hotmap = BoardSnapshot(
        BoardKind.HOTMAP,
        "大盘云图",
        (
            _row("300750", "宁德时代", "电力设备"),
            _row("600519", "贵州茅台", "食品饮料"),
            _row("600171", "上海贝岭", "电子"),
        ),
        provider="eastmoney",
    )
    b_share_snap = BoardSnapshot(
        BoardKind.CONCEPT,
        "BK0636",
        (_row("900902", "市北B股", "房地产"),),
        provider="eastmoney",
    )
    concept_menu = {"人工智能": "BK0800", "昨日涨停": "BK0815", "B股": "BK0636", "缺口概念": "BK9998"}
    member_map: dict[str, BoardMembers | MarketError] = {
        # 002063 模拟随机加密行缺口；688688 模拟未上市零成交占位行（应被跳过）
        "BK0800": BoardMembers(
            "BK0800", ("300750", "600171", "002063", "688688"), is_dynamic=False, provider="eastmoney"
        ),
        "BK0815": BoardMembers("BK0815", ("600171",), is_dynamic=True, provider="eastmoney"),
        "BK0636": BoardMembers("BK0636", ("900902",), is_dynamic=False, provider="eastmoney"),
        "BK9998": network_error("datacenter down", provider="eastmoney"),
    }

    class _ConceptPort:
        def __init__(self) -> None:
            self.member_calls: list[str] = []
            self.board_calls: list[str] = []
            self.batch_calls: list[list[str]] = []
            self.hotmap_calls = 0

        async def sector_menu(self, kind: Literal["industry", "concept"]) -> dict[str, str]:
            _ = kind
            return dict(concept_menu)

        async def board_members(self, board_code: str) -> BoardMembers | MarketError:
            self.member_calls.append(board_code)
            return member_map[board_code]

        async def board(self, code: str, *_args: object, **_kwargs: object) -> BoardSnapshot:
            self.board_calls.append(code)
            return b_share_snap

        async def hotmap(self) -> BoardSnapshot:
            self.hotmap_calls += 1
            return hotmap

        async def batch_quotes(self, symbols: list[str]) -> dict[str, Quote]:
            self.batch_calls.append(list(symbols))
            out: dict[str, Quote] = {}
            if "sz002063" in symbols:
                out["sz002063"] = Quote(
                    symbol=SymbolRef("002063", "远光软件", AssetClass.EQUITY, "SZ", "0.002063"),
                    price=6.5,
                    open=None,
                    high=None,
                    low=None,
                    prev_close=None,
                    change_pct=3.2,
                    change_amount=None,
                    volume=None,
                    amount=5e7,
                    turnover_rate=None,
                    pe=None,
                    pb=None,
                    market_cap=1.2e10,
                    float_market_cap=None,
                    industry=None,
                    limit_up=None,
                    limit_down=None,
                    as_of=None,
                    provider="tencent",
                )
            if "sh688688" in symbols:
                out["sh688688"] = Quote(
                    symbol=SymbolRef("688688", "蚂蚁集团", AssetClass.EQUITY, "SH", "1.688688"),
                    price=68.8,
                    open=0.0,
                    high=None,
                    low=None,
                    prev_close=68.8,
                    change_pct=0.0,
                    change_amount=0.0,
                    volume=0.0,
                    amount=0.0,
                    turnover_rate=None,
                    pe=None,
                    pb=None,
                    market_cap=1.6e12,
                    float_market_cap=None,
                    industry=None,
                    limit_up=None,
                    limit_down=None,
                    as_of=None,
                    provider="tencent",
                )
            return out

    fake = _ConceptPort()
    monkeypatch.setattr(sector_resolve_mod, "get_market", lambda: fake)
    monkeypatch.setattr(cloudmap_data, "get_market", lambda: fake)

    # 1. 常规概念：首次拉 board_members + hotmap + 补齐缺口，零 board() 调用；二次命中缓存
    res1 = asyncio.run(cloudmap_data.CLOUDMAP_DATA_SERVICE.fetch("概念云图", "人工智能", None, None))
    assert isinstance(res1.raw_data, BoardSnapshot)
    assert [r.code for r in res1.raw_data.rows] == ["300750", "600171", "002063"]
    assert res1.raw_data.kind == BoardKind.CONCEPT and res1.raw_data.provider == "eastmoney,tencent"
    assert source_footer(res1.raw_data.provider) == "数据来源：东方财富、腾讯财经 | SayuStock"
    assert fake.member_calls == ["BK0800"] and fake.board_calls == [] and fake.hotmap_calls == 1
    assert fake.batch_calls == [["sz002063", "sh688688"]]

    res2 = asyncio.run(cloudmap_data.CLOUDMAP_DATA_SERVICE.fetch("概念云图", "人工智能", None, None))
    assert isinstance(res2.raw_data, BoardSnapshot) and fake.member_calls == ["BK0800"] and fake.board_calls == []

    # 2. 动态概念 60 分钟过期，静态概念 90 分钟后仍命中磁盘缓存；无缺口时不调 batch_quotes
    batch_before = len(fake.batch_calls)
    res_dyn = asyncio.run(cloudmap_data.CLOUDMAP_DATA_SERVICE.fetch("概念云图", "昨日涨停", None, None))
    assert isinstance(res_dyn.raw_data, BoardSnapshot) and [r.code for r in res_dyn.raw_data.rows] == ["600171"]
    assert res_dyn.raw_data.provider == "eastmoney" and len(fake.batch_calls) == batch_before
    sector_resolve_mod._member_mem.clear()
    aged = time.time() - 90 * 60
    for code in ("BK0800", "BK0815"):
        p = tmp_path / f"concept-members_{code}_None_data.json"
        os.utime(p, (aged, aged))
    asyncio.run(cloudmap_data.CLOUDMAP_DATA_SERVICE.fetch("概念云图", "人工智能", None, None))
    asyncio.run(cloudmap_data.CLOUDMAP_DATA_SERVICE.fetch("概念云图", "昨日涨停", None, None))
    assert fake.member_calls == ["BK0800", "BK0815", "BK0815"]

    # 3. B 股（热图交集为空）与 board_members 失败均自动回退 board()
    res_b = asyncio.run(cloudmap_data.CLOUDMAP_DATA_SERVICE.fetch("概念云图", "B股", None, None))
    assert isinstance(res_b.raw_data, BoardSnapshot) and [r.code for r in res_b.raw_data.rows] == ["900902"]
    assert res_b.raw_data.title == "B股" and fake.board_calls == ["BK0636"]

    res_fb = asyncio.run(cloudmap_data.CLOUDMAP_DATA_SERVICE.fetch("概念云图", "缺口概念", None, None))
    assert isinstance(res_fb.raw_data, BoardSnapshot) and fake.board_calls == ["BK0636", "BK9998"]

    # 4. 本地缺表的行业同样走 board_members（零 board()）且缓存于 industry-members
    concept_menu["未收录细分"] = "BK0800"
    res_ind = asyncio.run(cloudmap_data.CLOUDMAP_DATA_SERVICE.fetch("行业云图", "未收录细分", None, None))
    assert isinstance(res_ind.raw_data, BoardSnapshot) and res_ind.raw_data.kind == BoardKind.INDUSTRY
    assert (tmp_path / "industry-members_BK0800_None_data.json").exists()
    assert fake.board_calls == ["BK0636", "BK9998"]


def test_update_stocks_merge_backfills_l1_without_f100_pollution() -> None:
    """l1_map 漏抓的股票按 l2 多数票回补一级行业，f100 细分名不能越级进 industry_l1。"""
    merged = merge_industry_levels(
        base_mapping={"688981": "中芯国际", "688256": "寒武纪", "688000": "同业新股", "688001": "未知细类"},
        f100_map={"688981": "半导体", "688256": "半导体", "688000": "半导体", "688001": "冷门细分"},
        l1_map={"688981": "电子"},
        l2_map={"688981": "半导体", "688256": "半导体"},
        l3_map={"688981": "集成电路制造", "688256": "数字芯片设计"},
    )
    assert merged["688256"]["industry_l1"] == "电子"
    assert merged["688000"]["industry_l1"] == "电子"
    assert merged["688001"]["industry_l1"] == "未知"


def test_holdings_analysis_symbols_and_daily_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    """持仓分析手动输入优先于自选并截断上限，自然日与白名单限额隔离。"""
    assert ha_parse.split_manual_symbols("600519, 300750\n000001") == ["600519", "300750", "000001"]
    capped, hit_cap = ha_parse.cap_symbols([str(i) for i in range(25)], limit=10)
    assert hit_cap and len(capped) == 10

    res = ha_parse.build_symbol_list(manual_text="600519 000001", watchlist=["300750"])
    assert res is not None and res.symbols == ["600519", "000001"] and res.source == "manual"
    assert ha_parse.build_symbol_list(manual_text="", watchlist=[]) is None

    day1 = date(2026, 9, 1)
    day2 = day1 + timedelta(days=1)
    ha_quota.clear_quota_for_test("u_q", "b_q", day1)
    ha_quota.clear_quota_for_test("u_q", "b_q", day2)
    try:
        assert ha_quota.try_claim_quota("u_q", "b_q", day1) is True
        assert ha_quota.try_claim_quota("u_q", "b_q", day1) is False
        assert ha_quota.try_claim_quota("u_q", "b_q", day2) is True
        ha_quota.release_quota("u_q", "b_q", day2)
        assert ha_quota.is_quota_available("u_q", "b_q", day2) is True
    finally:
        ha_quota.clear_quota_for_test("u_q", "b_q", day1)
        ha_quota.clear_quota_for_test("u_q", "b_q", day2)

    assert len(ha_service.extract_res_handles("结果 res_abcdef12 已出")) == 1
    assert "NO_BROADCAST" not in ha_service.normalize_analysis_markdown("分析完成\n<<NO_BROADCAST>>")


def test_stock_analysis_period_technical_and_screener() -> None:
    """技术分析周期识别不吞首字，合成 K 线评分及选股查询解析与过滤。"""
    assert technical.parse_period_and_query("日k 茅台") == ("101", "茅台")
    assert technical.parse_period_and_query("周k 600519") == ("102", "600519")
    assert technical.parse_period_and_query("日经225") == ("101", "日经225")
    assert technical.parse_period_and_query("周大福") == ("101", "周大福")

    klines: list[str] = []
    price = 100.0
    for i in range(80):
        day = (i % 28) + 1
        c = price * (1.01 if i % 3 else 0.995)
        klines.append(
            f"2024-01-{day:02d},{price:.2f},{c:.2f},"
            f"{max(price, c) * 1.01:.2f},{min(price, c) * 0.99:.2f},1000,1e7,1,0.5,0.5,1.0"
        )
        price = c
    rep = technical.build_technical_report(name="测试", code="000001", period_code="101", klines=klines)
    assert not isinstance(rep, str) and 0 <= rep.score <= 100 and rep.trend in ("偏多", "偏空", "震荡")

    leftover, ind, con, filters = screener.parse_screener_query("行业 半导体 概念 人工智能 PE<30 涨跌幅>2 市值50-200")
    assert ind == "半导体" and con == "人工智能" and leftover == ""
    df = pd.DataFrame(
        [
            {"code": "1", "name": "A", "pe": 20, "pct": 3, "mv_yi": 100, "turnover": 1, "vol_ratio": 1},
            {"code": "2", "name": "B", "pe": 40, "pct": 5, "mv_yi": 100, "turnover": 1, "vol_ratio": 1},
            {"code": "3", "name": "C", "pe": 15, "pct": 1, "mv_yi": 100, "turnover": 1, "vol_ratio": 1},
        ]
    )
    assert list(screener.apply_filters(df, filters)["code"]) == ["1"]
    assert not any(f[0] == "pct" for f in screener.parse_screener_query("跌幅>2")[3])


def test_macro_events_normalization_knowledge_and_sqlite_roundtrip(tmp_path: Path) -> None:
    """宏观事件规范化、到期/高危判断、知识库分片及临时 SQLite 增改闭环。"""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    import gsuid_core.utils.database.base_models as base_models

    assert macro_repo.normalize_slug("US-China Tariff 2026!") == "us_china_tariff_2026"
    assert macro_repo.normalize_category("贸易") == "trade"
    assert macro_repo.normalize_direction("利空") == "risk_off"
    assert macro_repo.normalize_status("已结束") == MACRO_STATUS_SETTLED
    assert macro_repo.normalize_severity(99) == 5 and macro_repo.normalize_severity("bad") == 3
    assert macro_prompts.normalize_macro_regime("防守") == "防御"

    sections = macro_kb.split_markdown_sections("## 一\n正文A\n## 二\n正文B", doc_slug="d", fallback_title="t")
    assert len(sections) == 2

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/macro.db")
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _run() -> None:
        macro_table = SayuMacroEvent.metadata.tables["sayumacroevent"]
        async with engine.begin() as conn:
            await conn.run_sync(SayuMacroEvent.metadata.create_all, tables=[macro_table])
        original = base_models.async_maker
        base_models.async_maker = maker
        try:
            first = macro_repo.MacroEventInput.from_raw(
                slug="tariff_2026",
                title="关税事件",
                category="trade",
                severity=4,
                direction="risk_off",
                summary="初始",
                result="加征",
            )
            row = await macro_repo.MacroEventRepo.upsert(first, touch_checked=False)
            assert row.id is not None and macro_repo.is_severe_risk_off(row)
            assert [e.slug for e in await macro_repo.MacroEventRepo.list_open_severe()] == ["tariff_2026"]

            downgrade = macro_repo.MacroEventInput.from_raw(
                slug="tariff_2026", title="关税事件", severity=2, direction="mixed"
            )
            row2 = await macro_repo.MacroEventRepo.upsert(downgrade, touch_checked=True)
            assert row2.id == row.id and row2.summary == "初始"
            assert await macro_repo.MacroEventRepo.list_open_severe() == []

            settled = macro_repo.MacroEventInput.from_raw(slug="tariff_2026", title="关税事件", status="settled")
            row3 = await macro_repo.MacroEventRepo.upsert(settled, touch_checked=True)
            assert row3.status == MACRO_STATUS_SETTLED and macro_repo.is_due_for_check(row3) is False
            assert await macro_repo.MacroEventRepo.list_by_status(MACRO_STATUS_OPEN) == []
            assert await macro_repo.MacroEventRepo.delete_by_slug("tariff_2026") is True
        finally:
            base_models.async_maker = original
            await engine.dispose()

    asyncio.run(_run())


def test_news_port_fallback_and_digest_watermark_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """快讯多源顺延与水位线对齐；汇总发送失败 (-1) 不记已发送也不推进水位线。"""
    assert split_watermark("eastmoney:123") == ("eastmoney", "123")
    assert should_rebase("999999", "eastmoney") is True
    assert id_newer("10", "2") is True
    assert resolve_order(("a", "b", "c"), ["c"]) == ("c", "a", "b")

    class _Scripted:
        def __init__(self, name: str, result: NewsFeed | NewsError) -> None:
            self.name = name
            self._result = result
            self.calls = 0

        async def fetch(self, *, limit: int, cover_ms: int) -> NewsFeed | NewsError:
            _ = limit, cover_ms
            self.calls += 1
            return self._result

    bad = _Scripted("eastmoney", network_error("down", provider="eastmoney"))
    good = _Scripted(
        "wallstreetcn", NewsFeed("wallstreetcn", (NewsItem("wallstreetcn", "1", "正文", 1_700_000_000_000, True),))
    )
    port = FallbackNews((bad, good), order=("eastmoney", "wallstreetcn"))
    res = asyncio.run(port.latest())
    assert isinstance(res, NewsFeed) and res.source == "wallstreetcn"
    err = asyncio.run(FallbackNews((bad,), order=("eastmoney",)).latest())
    assert is_news_error(err) and err.provider == "eastmoney"

    class _FakeSubscribe:
        def __init__(self, send_result: int | None = None) -> None:
            self.group_id = "10001"
            self.bot_id = "bot"
            self.extra_message = "eastmoney:0"
            self.send_result = send_result
            self.sent: list[object] = []

        async def send(self, reply: object = None) -> int | None:
            self.sent.append(reply)
            return self.send_result

    sent_ids: list[str] = []
    watermarks: list[str] = []

    async def _no_sleep(_d: float) -> None:
        return None

    async def _record_wm(_sub: object, val: str) -> None:
        watermarks.append(val)

    monkeypatch.setattr("SayuStock.stock_news.asyncio.sleep", _no_sleep)
    monkeypatch.setattr("SayuStock.stock_news.random.random", lambda: 0.0)
    monkeypatch.setattr("SayuStock.stock_news._mark_sent", lambda _g, nid: sent_ids.append(nid))
    monkeypatch.setattr("SayuStock.stock_news._update_watermark", _record_wm)

    assert asyncio.run(_throttled_send(_FakeSubscribe(-1), "hi")) is False
    items = [NewsItem("eastmoney", str(i), f"新闻{i}", 1_700_000_000_000 + i * 60_000, True) for i in range(1, 4)]
    asyncio.run(_send_digest(_FakeSubscribe(-1), items, "小时汇总"))
    assert sent_ids == [] and watermarks == []

    sub_ok = _FakeSubscribe(None)
    asyncio.run(_send_digest(sub_ok, items, "小时汇总"))
    assert sent_ids == ["eastmoney:1", "eastmoney:2", "eastmoney:3"] and watermarks == ["eastmoney:3"]
    assert isinstance(_digest_payload(["a", "b"]), str | list)
    assert _DIGEST_BATCH > 0


def test_market_ranking_aliases_and_port_facade(monkeypatch: pytest.MonkeyPatch) -> None:
    """通用排行别名规范化、质量池宽度上限及经 MarketDataPort 返回口径。"""
    from SayuStock.stock_info import draw_market_rank as dmr
    from SayuStock.utils.market import Quote, RankBy, SymbolRef, IntradayPoint, IntradaySeries
    from SayuStock.utils.market.enums import AssetClass
    from SayuStock.utils.market.errors import MarketError, network_error
    from SayuStock.stock_papertrade.candidate_pool import QUALITY_RANK_LIMIT

    assert mr.normalize_rank_by("资金流入") == "main_inflow"
    assert mr.normalize_rank_by("净资产收益率") == "roe"
    assert mr.normalize_rank_by("unknown_xyz") is None
    assert 1 <= QUALITY_RANK_LIMIT <= 100
    assert mr.RANK_SPECS["main_outflow"].default_high_first is False

    assert dmr.parse_rank_command("成交排行", "") == (RankBy.AMOUNT, dmr.DEFAULT_RANK_LIMIT, None)
    assert dmr.DEFAULT_RANK_LIMIT == 20 and dmr.DEFAULT_BOARD_RANK_LIMIT == 10
    assert dmr.parse_rank_command("成交量排行榜", "") == (RankBy.VOLUME, dmr.DEFAULT_RANK_LIMIT, None)
    assert dmr.parse_rank_command("成交额排行", "前15") == (RankBy.AMOUNT, 15, None)
    assert dmr.parse_rank_command("成交排行", "成交量 10") == (RankBy.VOLUME, 10, None)
    assert dmr.parse_rank_command("成交排行", "量25") == (RankBy.VOLUME, dmr.MAX_RANK_LIMIT, None)
    assert dmr.parse_rank_command("成交排行", "100") == (RankBy.AMOUNT, dmr.MAX_RANK_LIMIT, None)
    assert dmr.parse_rank_command("板块成交排行", "") == (RankBy.AMOUNT, dmr.DEFAULT_BOARD_RANK_LIMIT, "行业板块")
    assert dmr.parse_rank_command("板块成交量排行", "概念 15") == (RankBy.VOLUME, 15, "概念板块")
    assert dmr.parse_rank_command("成交排行", "行业") == (RankBy.AMOUNT, dmr.DEFAULT_BOARD_RANK_LIMIT, "行业板块")
    assert dmr.parse_rank_command("板块成交排行", "半导体") == (RankBy.AMOUNT, dmr.DEFAULT_RANK_LIMIT, "半导体")
    assert dmr.parse_rank_command("成交额排行", "创业板 12") == (RankBy.AMOUNT, 12, "创业板")
    assert dmr.parse_rank_command("成交额排行", "北交所") == (RankBy.AMOUNT, dmr.DEFAULT_RANK_LIMIT, "北证A")
    assert dmr.parse_rank_command("成交排行", "半导体板块 成交量 10") == (RankBy.VOLUME, 10, "半导体")
    assert isinstance(dmr.parse_rank_command("成交排行", "0"), str)
    assert isinstance(dmr.parse_rank_command("成交排行", "半导体 人工智能"), str)

    bad = asyncio.run(mr.fetch_market_ranking("unknown_xyz", n=5))
    assert bad["ok"] is False and bad["items"] == []

    snap = RankSnapshot(
        rank_by="amount",
        rank_by_label="成交额",
        unit_hint="元",
        high_first=True,
        caveat=RANKING_CAVEAT,
        rows=(
            RankRow(1, "600519", "贵州茅台", 1600.0, 1.2, 1.5e10, "成交额", 0.5, 1.5e10, 93_750.0, "白酒"),
            RankRow(2, "300750", "宁德时代", 240.0, -0.8, 1.2e10, "成交额", 1.1, 1.2e10, 500_000.0, "电池"),
        ),
        provider="eastmoney",
        scope="沪深A",
    )
    sina_vol_snap = RankSnapshot(
        rank_by="volume",
        rank_by_label="成交量",
        unit_hint="股",
        high_first=True,
        caveat=RANKING_CAVEAT,
        rows=(RankRow(1, "601288", "农业银行", 5.2, 0.39, 3.2e8, "成交量", 0.45, 1.66e9, 3.2e8, None),),
        provider="sina",
        scope="沪深A",
    )
    board_snap = RankSnapshot(
        rank_by="amount",
        rank_by_label="成交额",
        unit_hint="元",
        high_first=True,
        caveat=RANKING_CAVEAT,
        rows=(
            RankRow(
                1,
                "BK1036",
                "半导体",
                1480.2,
                4.15,
                1.18e11,
                "成交额",
                3.42,
                1.18e11,
                6.5e6,
                None,
                secid="90.BK1036",
                lead_name="寒武纪-U",
                lead_change_pct=9.81,
            ),
            RankRow(
                2,
                "new_jsj",
                "软件开发",
                1220.0,
                1.25,
                8.2e10,
                "成交额",
                None,
                8.2e10,
                4.2e6,
                None,
                lead_name="科大讯飞",
                lead_change_pct=5.2,
            ),
        ),
        provider="eastmoney",
        scope="行业板块",
    )
    hk_vol_snap = RankSnapshot(
        rank_by="volume",
        rank_by_label="成交量",
        unit_hint="股",
        high_first=True,
        caveat=RANKING_CAVEAT,
        rows=(
            RankRow(1, "00700", "腾讯控股", 420.0, 1.5, 2.5e7, "成交量", 0.28, 1.05e10, 2.5e7, None, secid="116.00700"),
        ),
        provider="eastmoney",
        scope="港股",
    )

    from datetime import datetime as _dt

    def _ok_series(code: str, name: str) -> IntradaySeries:
        sym = SymbolRef(code, name, AssetClass.EQUITY, "SSE", f"1.{code}")
        pts = (
            IntradayPoint(_dt(2026, 8, 24, 9, 30), 1590.0, 1590.0, 1595.0, 1585.0, 100.0, 1e6, 1590.0),
            IntradayPoint(_dt(2026, 8, 24, 9, 31), 1600.0, 1590.0, 1602.0, 1588.0, 120.0, 1.2e6, 1595.0),
        )
        q = Quote(
            sym,
            1600.0,
            1590.0,
            1602.0,
            1585.0,
            1581.0,
            1.2,
            19.0,
            93_750.0,
            1.5e10,
            0.5,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            _dt(2026, 8, 24, 9, 31),
            provider="tencent",
        )
        return IntradaySeries(sym, pts, q, ndays=1, ref_close=1581.0, provider="tencent")

    class _FakeMarket:
        def __init__(
            self,
            result: RankSnapshot | MarketError,
            bottom_result: RankSnapshot | MarketError | None = None,
        ) -> None:
            self._result = result
            self._bottom = bottom_result if bottom_result is not None else result
            self.seen_boards: list[str | None] = []
            self.seen_high_first: list[bool | None] = []
            self.seen_intraday: list[str] = []

        async def rank_list(
            self,
            _rb: object,
            *,
            limit: int = 20,
            high_first: bool | None = None,
            board: str | None = None,
        ) -> RankSnapshot | MarketError:
            _ = limit
            self.seen_boards.append(board)
            self.seen_high_first.append(high_first)
            if high_first is False:
                return self._bottom
            return self._result

        async def intraday(self, query: str, *, ndays: int = 1) -> IntradaySeries | MarketError:
            _ = ndays
            self.seen_intraday.append(query)
            if query == "300750":
                return network_error("分时超时", provider="eastmoney")
            return _ok_series(query, "贵州茅台")

        async def quotes(self, queries: list[str]) -> list[MarketError]:
            return [network_error("skip", provider="eastmoney") for _ in queries]

    with patch.object(mr, "get_market", return_value=_FakeMarket(snap)):
        out = asyncio.run(mr.fetch_market_ranking("成交额", n=5))
    assert out["ok"] is True and out["items"][0]["code"] == "600519"

    with patch.object(mr, "get_market", return_value=_FakeMarket(board_snap)):
        out_board = asyncio.run(mr.fetch_market_ranking("成交额", n=5, board="行业板块"))
    assert out_board["ok"] is True and out_board["board"] == "行业板块"
    assert out_board["items"][0]["lead_name"] == "寒武纪-U"

    ai_texts: list[str] = []
    rendered_html: list[str] = []

    async def _fake_render(html: str, *, width: int, label: str = "") -> bytes:
        _ = width, label
        rendered_html.append(html)
        return b"\x89PNG\r\n\x1a\n"

    monkeypatch.setattr(dmr, "ai_return", ai_texts.append)
    monkeypatch.setattr(dmr, "render_html", _fake_render)
    single_market = _FakeMarket(snap)
    with patch.object(dmr, "get_market", return_value=single_market):
        with patch("SayuStock.utils.index_quotes.get_market", return_value=single_market):
            res = asyncio.run(dmr.draw_market_rank(RankBy.AMOUNT))
    assert isinstance(res, bytes)
    assert single_market.seen_high_first == [True]
    assert ai_texts and "沪深A股成交额榜" in ai_texts[-1] and "宁德时代(300750)" in ai_texts[-1]
    assert "TOP 2" in ai_texts[-1] and "后排明细:" not in ai_texts[-1]
    assert "⚠ 1 项数据获取异常" in ai_texts[-1]
    assert 'data-columns="1"' in rendered_html[-1]
    assert "q-rank top" in rendered_html[-1] and "成交额 150.0亿" in rendered_html[-1]
    assert "成交额后排" not in rendered_html[-1] and "数据来源：东方财富、腾讯财经" in rendered_html[-1]

    with patch.object(dmr, "get_market", return_value=_FakeMarket(sina_vol_snap)):
        with patch("SayuStock.utils.index_quotes.get_market", return_value=_FakeMarket(sina_vol_snap)):
            res_vol = asyncio.run(dmr.draw_market_rank(RankBy.VOLUME, limit=5))
    assert isinstance(res_vol, bytes)
    assert "320.0万手" in ai_texts[-1] and "成交量 320.0万手" in rendered_html[-1]
    assert "数据来源：新浪财经" in rendered_html[-1]

    board_bottom_snap = RankSnapshot(
        rank_by="amount",
        rank_by_label="成交额",
        unit_hint="元",
        high_first=False,
        caveat=RANKING_CAVEAT,
        rows=(
            RankRow(
                1,
                "BK1510",
                "熟食",
                510.0,
                -0.25,
                1.8e7,
                "成交额",
                0.35,
                1.8e7,
                1.4e4,
                None,
                secid="90.BK1510",
                lead_name="紫燕食品",
                lead_change_pct=0.26,
            ),
        ),
        provider="eastmoney",
        scope="行业板块",
    )
    board_market = _FakeMarket(board_snap, board_bottom_snap)
    with patch.object(dmr, "get_market", return_value=board_market):
        with patch("SayuStock.utils.index_quotes.get_market", return_value=board_market):
            res_board = asyncio.run(dmr.draw_market_rank(RankBy.AMOUNT, limit=10, board="行业板块"))
    assert isinstance(res_board, bytes)
    assert board_market.seen_high_first == [True, False]
    assert board_market.seen_boards == ["行业板块", "行业板块"]
    assert board_market.seen_intraday == ["90.BK1036", "90.BK1510"]
    assert 'data-columns="2"' in rendered_html[-1] and "行业板块成交额榜" in rendered_html[-1]
    assert "板块成交额前排" in rendered_html[-1] and "板块成交额后排" in rendered_html[-1]
    assert ">末1<" in rendered_html[-1] and "领涨 寒武纪-U +9.81%" in rendered_html[-1]
    assert "new_jsj" not in rendered_html[-1] and "后排明细:" in ai_texts[-1]
    assert "末1 熟食(BK1510)" in ai_texts[-1] and "领涨:寒武纪-U +9.81%" in ai_texts[-1]

    board_err_market = _FakeMarket(board_snap, network_error("后排超时", provider="eastmoney"))
    with patch.object(dmr, "get_market", return_value=board_err_market):
        with patch("SayuStock.utils.index_quotes.get_market", return_value=board_err_market):
            res_board_err = asyncio.run(dmr.draw_market_rank(RankBy.AMOUNT, board="概念板块"))
    assert isinstance(res_board_err, bytes) and "后排榜单" in ai_texts[-1]

    hk_market = _FakeMarket(hk_vol_snap)
    with patch.object(dmr, "get_market", return_value=hk_market):
        with patch("SayuStock.utils.index_quotes.get_market", return_value=hk_market):
            res_hk = asyncio.run(dmr.draw_market_rank(RankBy.VOLUME, limit=5, board="港股"))
    assert isinstance(res_hk, bytes) and "成交量 2500.0万股" in rendered_html[-1]
    assert hk_market.seen_high_first == [True] and hk_market.seen_intraday == ["116.00700"]

    err_market = _FakeMarket(network_error("行情源不可用", provider="eastmoney"))
    with patch.object(dmr, "get_market", return_value=err_market):
        err_res = asyncio.run(dmr.draw_market_rank(RankBy.AMOUNT, limit=10))
    assert isinstance(err_res, str) and "东方财富数据源网络异常" in err_res and "获取排行数据失败" in ai_texts[-1]


def test_agent_nodes_routing_domain_prefixes(monkeypatch: pytest.MonkeyPatch) -> None:
    """能力代理 when_to_use / match_keywords 须带领域前缀，避免与框架内部节点抢路由。"""
    from SayuStock.stock_agent import register_stock_agent, register_papertrade_agents
    from SayuStock.stock_macro.agent import register_macro_event_agent
    from gsuid_core.ai_core.agent_node import registry as node_reg
    from gsuid_core.ai_core.capability_agents.profiles import register_builtin_profiles

    monkeypatch.setattr(node_reg, "_NODES", {})
    monkeypatch.setattr(node_reg, "_SHADOWED_NODES", {})

    register_builtin_profiles()
    builtin_ids = set(node_reg._NODES)
    register_stock_agent()
    register_papertrade_agents()
    register_macro_event_agent()

    plugin_nodes = [n for nid, n in node_reg._NODES.items() if nid not in builtin_ids]
    assert len(plugin_nodes) >= 10

    forbidden_keywords = {
        "年报",
        "月报",
        "季报",
        "周报",
        "日报",
        "复盘",
        "决策",
        "决策日志",
        "深度报告",
        "研究报告",
        "一页纸报告",
        "研报",
        "写研报",
        "自选分析",
        "自选评级",
        "技术面",
        "估值",
        "宏观环境",
        "刷新自选池",
        "写净值快照",
        "看盘",
    }
    forbidden_when_tokens = {
        "年报",
        "月报",
        "季报",
        "周报",
        "日报",
        "复盘",
        "复盘生成",
        "决策",
        "技术",
        "新闻",
        "情绪",
        "纯记账",
    }
    seen_kw: dict[str, str] = {}
    for node in plugin_nodes:
        for kw in node.match_keywords:
            low = kw.strip().lower()
            assert low not in forbidden_keywords, f"{node.node_id} 含无域泛词: {kw}"
            assert low not in seen_kw, f"重复 match_keyword {kw}: {seen_kw[low]} vs {node.node_id}"
            seen_kw[low] = node.node_id
        tokens = [t.strip() for t in re.split(r"[\s/、，,；;：:（）()+-]+", node.when_to_use) if t.strip()]
        bad_tokens = [t for t in tokens if t in forbidden_when_tokens]
        assert not bad_tokens, f"{node.node_id} when_to_use 含裸泛词: {bad_tokens}"

    plugin_node_ids = {n.node_id for n in plugin_nodes}
    for generic_query in (
        "帮我生成群聊月报",
        "给我做一份个人年报总结",
        "帮我复盘一下今天群聊内容",
        "帮我做个方案决策",
        "写一份游戏行业深度报告",
        "常驻周年自选分析",
        "看看项目决策日志",
    ):
        assert node_reg.match_off_roster_capability_nodes(generic_query) == [], generic_query
        assert node_reg.match_capability_node(generic_query) not in plugin_node_ids, generic_query

    for domain_query, expected_node in (
        ("生成本月模拟盘月报", "papertrade_reporter_agent"),
        ("看看今年模拟盘年报", "papertrade_reporter_agent"),
        ("出一份持仓月报", "papertrade_reporter_agent"),
        ("写一份茅台个股财报年报", "stock_report_agent"),
        ("写一份半导体股票研报", "stock_report_agent"),
        ("做一次今日大盘复盘", "stock_agent"),
        ("帮我做自选股分析", "holdings_analysis_agent"),
        ("查看模拟盘决策日志", "papertrade_summary_agent"),
        ("执行模拟盘决策", "papertrade_decision_agent"),
        ("模拟盘底部放量策略", "papertrade_decision_volume"),
        ("执行宏观事件刷新", "macro_event_agent"),
    ):
        assert node_reg.match_capability_node(domain_query) == expected_node, domain_query


def test_stock_help_assets_and_schema() -> None:
    """帮助图浅/暗双主题静态资源、配置项、help.json 与缓存穿透契约校验。"""
    import json
    import importlib
    from pathlib import Path
    from unittest.mock import AsyncMock, patch

    from SayuStock.stock_config.config_default import CONFIG_DEFAULT

    help_mod = importlib.import_module("SayuStock.stock_help.get_help")

    assert CONFIG_DEFAULT["help_dark_mode"].data is False

    root = Path(__file__).resolve().parent.parent
    help_dir = root / "SayuStock" / "stock_help"
    assert (root / "ICON.png").is_file()

    help_data = json.loads((help_dir / "help.json").read_text(encoding="utf-8"))
    assert len(help_data) == help_mod.CAG_BG_COUNT

    for mode_key, spec in help_mod.THEME_SPECS.items():
        for name in ("banner_bg.jpg", "bg.jpg", "item.png", "footer.png", "plugin_icon.png"):
            assert (spec.texture_dir / name).is_file(), f"{mode_key}:{name}"
        for idx in range(len(help_data)):
            assert (spec.texture_dir / f"cag_bg_{idx}.png").is_file(), f"{mode_key}:cag_bg_{idx}.png"
        assert (spec.icon_dir / "通用.png").is_file(), f"{mode_key}:通用.png"
        for cag_name, cag in help_data.items():
            assert isinstance(cag["desc"], str) and cag["desc"], cag_name
            assert isinstance(cag["data"], list) and cag["data"], cag_name
            for item in cag["data"]:
                cmd_name = item["name"]
                assert isinstance(cmd_name, str) and cmd_name
                assert isinstance(item["eg"], str) and item["eg"]
                assert (spec.icon_dir / f"{cmd_name}.png").is_file(), f"{mode_key}: missing icon for {cmd_name}"

    # 运行期切换浅/暗色模式应自动穿透 help_cache，同模式二次调用走缓存
    help_mod._LAST_RENDERED_SIGNATURE.clear()
    fake_cache: dict[str, int] = {"SayuStock": 1}
    calls: list[dict[str, object]] = []

    async def _fake_get_new_help(**kwargs: object) -> bytes:
        calls.append(kwargs)
        fake_cache["SayuStock"] = 1
        return b"jpg"

    with (
        patch.object(help_mod, "help_cache", fake_cache),
        patch.object(help_mod, "get_new_help", AsyncMock(side_effect=_fake_get_new_help)),
    ):
        asyncio.run(help_mod.get_help(pm=6, dark_mode=False, plugin_prefix="a"))
        asyncio.run(help_mod.get_help(pm=6, dark_mode=False, plugin_prefix="a"))
        asyncio.run(help_mod.get_help(pm=6, dark_mode=True, plugin_prefix="a"))
        asyncio.run(help_mod.get_help(pm=6, dark_mode=True, plugin_prefix="a"))

    assert calls[0]["help_mode"] == "light" and calls[0]["enable_cache"] is False
    assert calls[1]["help_mode"] == "light" and calls[1]["enable_cache"] is True
    assert calls[2]["help_mode"] == "dark" and calls[2]["enable_cache"] is False
    assert calls[3]["help_mode"] == "dark" and calls[3]["enable_cache"] is True
    assert calls[2]["icon_path"] == help_mod.THEME_SPECS["dark"].icon_dir
