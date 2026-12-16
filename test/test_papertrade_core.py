"""模拟盘撮合、行情风控闸、交易日历、账户权限隔离与群播报核心测试。"""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from SayuStock.utils.market import provider_registry as pr
from SayuStock.stock_papertrade import (
    db as pt_db,
    matcher,
    broadcast as bc,
    account_scope as scope,
    quote_service as qs,
    trade_executor,
    trading_calendar as tc,
)
from SayuStock.utils.database.papertrade_models import SayuPaperAccount, SayuPaperBroadcastTarget


def test_matcher_lot_fee_orders_and_position_math() -> None:
    """整手规整、双边手续费（5元保底）、名缺占位拒单与均价/已实现盈亏会计恒等式。"""
    assert matcher.round_lot(299) == 200 and matcher.round_lot(99) == 0
    assert matcher.calc_fee("buy", 10_000) == (5.0, 0.0, 5.0)
    assert matcher.calc_fee("sell", 100_000) == (25.0, 50.0, 75.0)

    buy_ok = matcher.match_order(
        "buy", "600519", 100, 1500.0, cash_available=200_000.0, position_qty=0, name="贵州茅台"
    )
    assert buy_ok.ok is True and buy_ok.actual_qty == 100 and buy_ok.fee_total > 0

    buy_trunc = matcher.match_order(
        "buy", "600519", 500, 100.0, cash_available=25_000.0, position_qty=0, name="贵州茅台"
    )
    assert buy_trunc.ok is True and buy_trunc.actual_qty == 200 and buy_trunc.requested_qty == 500

    buy_poor = matcher.match_order(
        "buy", "600519", 100, 1500.0, cash_available=5_000.0, position_qty=0, name="贵州茅台"
    )
    assert buy_poor.ok is False and buy_poor.actual_qty == 0

    sell_ok = matcher.match_order("sell", "600519", 100, 1600.0, cash_available=0.0, position_qty=300, name="贵州茅台")
    assert sell_ok.ok is True and sell_ok.stamp_tax > 0

    # 主板代码缺失证券名或回填代码占位均必须拒单；*ST 受 ±5% 限制而真实证券放行
    no_name = matcher.match_order(
        "buy", "609999", 100, 106.0, cash_available=1e6, position_qty=0, last_close=100.0, name="609999"
    )
    assert no_name.ok is False and "未取得证券名称" in no_name.reason
    st_hit = matcher.match_order(
        "buy", "600001", 100, 10.48, cash_available=1e6, position_qty=0, last_close=10.0, name="*ST华铁"
    )
    assert st_hit.ok is False

    assert matcher.cash_delta_for_fill("buy", 10_000.0, 5.0) == -10_005.0
    assert matcher.cash_delta_for_fill("sell", 10_000.0, 10.0) == 9_990.0
    assert matcher.calc_realized_pnl(10.0, 100, 12.0, 10.0) == pytest.approx(190.0)
    assert matcher.apply_fill_qty_cost(100, 10.0, "buy", 100, 12.0, 10.0) == (200, pytest.approx(11.05))
    assert matcher.apply_fill_qty_cost(200, 11.0, "sell", 200, 15.0, 10.0) == (0, 0.0)


def test_quote_resilience_and_record_trade_risk_gate() -> None:
    """失败缓存短 TTL 自动重试恢复；行情不可达时 record_trade 必须拒单且绝不写库。"""
    assert 0 < qs.QUOTE_FAIL_TTL < qs.QUOTE_CACHE_TTL and qs.QUOTE_FAIL_TTL <= 30.0
    assert qs.QUOTE_TIMEOUT_S >= pr.MIN_SOURCE_SLICE_S > 3.98

    now = 1_000_000.0
    bad = qs.QuoteCacheEntry(secid="0.000333", price=None, fetched_at=now)
    assert bad.is_fresh(now + 1.0) is True and bad.is_fresh(now + qs.QUOTE_FAIL_TTL + 0.1) is False

    svc = qs.QuoteService()
    calls: list[str] = []

    async def _flaky_fetch(secid: str) -> tuple[float | None, float | None, float | None, str | None]:
        calls.append(secid)
        if len(calls) == 1:
            return (None, None, None, None)
        return (80.1, 79.0, 1.4, "美的集团")

    async def _run_svc() -> None:
        with patch.object(svc, "_fetch_one", _flaky_fetch):
            assert await svc.get_quote("0.000333") is None
            assert await svc.get_quote("0.000333") is None and len(calls) == 1
            entry = svc._cache.get("0.000333")
            assert entry is not None
            entry.fetched_at -= qs.QUOTE_FAIL_TTL + 1.0
            assert await svc.get_quote("0.000333") == 80.1 and len(calls) == 2

    asyncio.run(_run_svc())

    def _run_record(
        *, quote: float | None, price: float = 80.1
    ) -> tuple[trade_executor.RecordResult, list[dict[str, object]]]:
        written: list[dict[str, object]] = []

        async def _fake_quote(_secid: str) -> float | None:
            return quote

        async def _locked_zero(*_args: object, **_kwargs: object) -> int:
            return 0

        async def _append(*_args: object, **kwargs: object) -> tuple[object, int]:
            written.append(kwargs)
            return type("_T", (), {"id": 1, "realized_pnl": 0.0})(), 500

        ex = trade_executor.PaperTradeExecutor()
        with (
            patch.object(trade_executor.quote_service, "get_quote", AsyncMock(side_effect=_fake_quote)),
            patch.object(pt_db.PaperTradeRepo, "locked_qty_today", _locked_zero),
            patch.object(pt_db.PaperTradeRepo, "append_with_cash_update", _append),
        ):
            res = asyncio.run(
                ex.record_trade(
                    account_id=1,
                    stock_code="000333",
                    stock_name="美的集团",
                    secid="0.000333",
                    side="buy",
                    price=price,
                    qty=500,
                    amount=price * 500,
                    fee=5.0,
                    reason="test",
                )
            )
        return res, written

    r_none, w_none = _run_record(quote=None)
    assert r_none.ok is False and w_none == [] and "行情不可达" in r_none.message
    r_stale, w_stale = _run_record(quote=80.1, price=200.0)
    assert r_stale.ok is False and w_stale == []
    r_ok, w_ok = _run_record(quote=80.1, price=80.15)
    assert r_ok.ok is True and len(w_ok) == 1


def test_trading_calendar_sessions_holidays_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """工作日/周末/法定假期、盘中/午休/收盘时段判断及坏缓存容错。"""
    monkeypatch.setattr(tc, "load_calendar_cache", lambda: None)
    assert tc.is_a_share_trading_day(datetime(2026, 8, 24, 10, 0)) is True
    assert tc.is_a_share_trading_day(datetime(2026, 8, 22, 10, 0)) is False
    assert tc.is_a_share_trading_day(datetime(2026, 10, 1, 10, 0)) is False

    assert tc.is_trading_time(datetime(2026, 8, 24, 10, 0)) is True
    assert tc.is_trading_time(datetime(2026, 8, 24, 12, 0)) is False
    assert tc.is_trading_time(datetime(2026, 8, 24, 13, 30)) is True
    assert tc.is_trading_time(datetime(2026, 8, 24, 15, 5)) is False
    assert tc.should_run_papertrade(datetime(2026, 8, 24, 10, 0)) is True
    assert tc.should_run_papertrade(datetime(2026, 10, 1, 10, 0)) is False
    nxt = tc.next_decision_time(datetime(2026, 8, 24, 12, 0))
    assert (nxt.hour, nxt.minute) == (13, 0)
    assert tc._coerce_cache("bad-json") is None


def test_account_scope_read_write_and_grant_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """账户名校验、读路径歧义保护、写路径仅认 root_task_id 或 scoped grant。"""
    assert scope.normalize_account_name("  默认模拟盘　") == "默认模拟盘"
    assert scope.validate_account_name("稳健盘A") == ""
    assert scope.validate_account_name("123456") != ""
    assert scope.split_name_and_period("默认盘 30天") == ("默认盘", "30天")

    a1 = SayuPaperAccount(id=1, name=scope.DEFAULT_ACCOUNT_NAME, cash=1e6, enabled=1, kanban_period_root_id="tree-1")
    a2 = SayuPaperAccount(id=2, name="积极盘", cash=1e6, enabled=1, kanban_period_root_id="tree-2")
    accounts = [a1, a2]

    async def _by_id(aid: int) -> SayuPaperAccount | None:
        return next((a for a in accounts if a.id == aid), None)

    async def _by_name(nm: str) -> SayuPaperAccount | None:
        return next((a for a in accounts if a.name == nm), None)

    async def _search(kw: str) -> list[SayuPaperAccount]:
        return [a for a in accounts if kw in a.name]

    async def _by_root(rid: str) -> SayuPaperAccount | None:
        return next((a for a in accounts if a.kanban_period_root_id == rid), None)

    async def _list_all() -> list[SayuPaperAccount]:
        return list(accounts)

    monkeypatch.setattr(pt_db.PaperAccountRepo, "get_by_id", _by_id)
    monkeypatch.setattr(pt_db.PaperAccountRepo, "get_by_name", _by_name)
    monkeypatch.setattr(pt_db.PaperAccountRepo, "search", _search)
    monkeypatch.setattr(pt_db.PaperAccountRepo, "get_by_kanban_root", _by_root)
    monkeypatch.setattr(pt_db.PaperAccountRepo, "list_all", _list_all)

    async def _run() -> None:
        assert await scope.resolve_account(name="盘") is None
        assert await scope.resolve_account(name="积极") == a2
        assert await scope.resolve_account(name="") == a1
        assert await scope.resolve_account_for_read(name="", root_task_id="tree-2") == a2

        # 写路径无 tree 与无 grant 一律拒绝；不采信错盘名猜盘
        acc_ok, note_ok = await scope.resolve_account_for_write("tree-2", account_name="默认模拟盘")
        assert acc_ok == a2 and "积极盘" in note_ok
        acc_no, err_no = await scope.resolve_account_for_write("adhoc-task", account_name="积极盘")
        assert acc_no is None and err_no != ""

        with scope.grant_write(2):
            acc_g, _ = await scope.resolve_account_for_write("adhoc-task")
            assert acc_g == a2
        assert scope.granted_account_id() == 0

    asyncio.run(_run())


def test_papertrade_watchlist_routes_stock_and_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """盘名/股票统一解析：精确盘名与整串股票代码压过包含匹配，带股票走买卖点图。"""
    from types import SimpleNamespace

    from SayuStock.stock_papertrade import commands as pt_commands
    from SayuStock.utils.market.enums import AssetClass
    from SayuStock.utils.market.models import SymbolRef

    a1 = SayuPaperAccount(id=1, name=scope.DEFAULT_ACCOUNT_NAME, cash=1e6, enabled=1)
    a2 = SayuPaperAccount(id=2, name="放量盘", cash=1e6, enabled=1)
    a3 = SayuPaperAccount(id=3, name="长江电力波段", cash=1e6, enabled=1)
    accounts = [a1, a2, a3]

    async def _resolve(*, name: str = "", fallback_default: bool = True, **_kw: object) -> SayuPaperAccount | None:
        if not name:
            return a1 if fallback_default else None
        exact = next((a for a in accounts if a.name == name), None)
        if exact is not None:
            return exact
        matches = [a for a in accounts if name in a.name]
        return matches[0] if len(matches) == 1 else None

    calls: list[tuple[str, int, str | None]] = []

    async def _holdings(account_id: int) -> bytes:
        calls.append(("holdings", account_id, None))
        return b"holdings"

    async def _marks(account_id: int, *, stock_code: str | None = None) -> bytes:
        calls.append(("marks", account_id, stock_code))
        return b"marks"

    class _Market:
        async def resolve(self, text: str) -> SymbolRef | None:
            if text != "长江电力":
                return None
            return SymbolRef("600900", "长江电力", AssetClass.EQUITY, "SSE", "1.600900")

    sent: list[object] = []

    class _Bot:
        async def send(self, payload: object) -> list[str] | None:
            sent.append(payload)
            return None

    async def _no_rows(account_id: int, *, limit: int = 20) -> list[object]:
        return []

    monkeypatch.setattr(pt_commands._scope, "resolve_account", _resolve)
    monkeypatch.setattr(pt_commands, "build_holdings_snapshot_image", _holdings)
    monkeypatch.setattr(pt_commands, "draw_papertrade_trades", _marks)
    monkeypatch.setattr(pt_commands, "get_market", lambda: _Market())
    monkeypatch.setattr(pt_commands._db.PaperTradeRepo, "list_by_account", _no_rows)

    async def _run() -> None:
        for text in (
            "",
            "放量盘",
            "放量",
            "电力波段",
            "长江电力",
            "放量盘 长江电力",
            "不存在的票",
            "放量盘 不存在的票",
        ):
            await pt_commands.send_holdings(_Bot(), SimpleNamespace(text=text))
        await pt_commands.send_trade_marks(_Bot(), SimpleNamespace(text=""))
        for text in ("", "放量盘", "放量盘 长江电力"):
            await pt_commands.send_records(_Bot(), SimpleNamespace(text=text))

    asyncio.run(_run())
    assert calls == [
        ("holdings", 1, None),
        ("holdings", 2, None),
        ("holdings", 2, None),
        ("holdings", 3, None),
        ("marks", 1, "600900"),
        ("marks", 2, "600900"),
        ("marks", 1, None),
        ("marks", 2, "600900"),
    ]
    assert sent[:6] == [b"holdings", b"holdings", b"holdings", b"holdings", b"marks", b"marks"]
    assert isinstance(sent[6], str) and "不存在名为「不存在的票」的模拟盘" in sent[6]
    assert isinstance(sent[7], str) and "没有找到股票" in sent[7]
    assert sent[8] == b"marks"
    assert isinstance(sent[9], str) and "模拟盘记录 <盘名> [股票]" in sent[9]
    assert isinstance(sent[10], str) and "暂无交易记录" in sent[10]
    assert sent[11] == b"marks"


def test_broadcast_event_routing_and_resilient_fanout(monkeypatch: pytest.MonkeyPatch) -> None:
    """播报 Event 保留群与平台路由字段、构造 Bot 前补齐身份、隔离前台轮次，单群失败不阻塞其他群。"""
    from gsuid_core.bot import Bot, _Bot
    from gsuid_core.gss import gss
    from gsuid_core.models import Event
    from gsuid_core.message_history import get_history_manager
    from gsuid_core.ai_core.inbox.turn import InboxTurn, bind_turn, reset_turn, current_turn

    target = SayuPaperBroadcastTarget(
        account_id=2,
        bot_id="onebot",
        real_bot_id="onebot:red",
        bot_self_id="bot1",
        ws_bot_id="ws_conn_1",
        group_id="8888",
        created_by="u1",
    )
    ev = bc.event_for_target(target)
    assert ev.group_id == "8888" and ev.user_id == "u1" and ev.user_type == "group"
    assert ev.bot_id == "onebot" and ev.WS_BOT_ID == "ws_conn_1" and ev.real_bot_id == "onebot:red"

    # _bind_live_ws 回退到在线连接时只改 WS_BOT_ID，不得把 real_bot_id 覆写成 ws_bot_id
    fallback_ev = bc.event_for_target(
        SayuPaperBroadcastTarget(
            account_id=2, bot_id="onebot", real_bot_id="onebot:red", bot_self_id="", ws_bot_id="", group_id="9999"
        )
    )
    fake_raw = _Bot("ws_live")
    monkeypatch.setattr(gss, "active_bot", {"ws_live": fake_raw})
    assert bc._bind_live_ws(fallback_ev) is fake_raw
    assert fallback_ev.WS_BOT_ID == "ws_live" and fallback_ev.real_bot_id == "onebot:red"

    # 历史单连接通用网关（Nonebot/AstrBot 等）无论 ws_bot_id 留空或轮换都保持兼容
    nonebot_raw = _Bot("Nonebot")
    monkeypatch.setattr(gss, "active_bot", {"Nonebot": nonebot_raw})
    legacy_single = bc.event_for_target(
        SayuPaperBroadcastTarget(
            account_id=2, bot_id="onebot", real_bot_id="", bot_self_id="", ws_bot_id="Nonebot_old", group_id="9999"
        )
    )
    assert bc._bind_live_ws(legacy_single) is nonebot_raw and legacy_single.WS_BOT_ID == "Nonebot"

    # 单连接若明确是其他已知平台（如仅 discord 在线）也不跨平台误投
    monkeypatch.setattr(gss, "active_bot", {"discord": _Bot("discord")})
    discord_target = SayuPaperBroadcastTarget(account_id=2, bot_id="onebot", group_id="9999")
    assert bc._bind_live_ws(bc.event_for_target(discord_target)) is None

    # 历史脏行若把 ws_bot_id 填进了 bot_id，_resolve_event_identity 同步修正 bot_id 与 real_bot_id
    hm = get_history_manager()
    dirty_seed = Event(
        bot_id="onebot",
        bot_self_id="ob_dirty_1",
        user_type="group",
        group_id="9995",
        user_id="u1",
        WS_BOT_ID="ws_live",
        real_bot_id="onebot",
    )
    hm.delete_session(dirty_seed)
    hm.add_message(dirty_seed, "user", "测试消息", user_name="测试用户A")
    monkeypatch.setattr(gss, "active_bot", {"ws_live": fake_raw})
    dirty_ev = bc.event_for_target(
        SayuPaperBroadcastTarget(
            account_id=2, bot_id="ws_live", real_bot_id="", bot_self_id="ob_dirty_1", ws_bot_id="", group_id="9995"
        )
    )
    assert bc._bind_live_ws(dirty_ev) is fake_raw
    bc._resolve_event_identity(dirty_ev)
    assert dirty_ev.bot_id == "onebot" and dirty_ev.real_bot_id == "onebot"
    hm.delete_session(dirty_seed)

    # 老库若 bot_id 误存了变体后缀，event_for_target 自动归一化家族并保留完整后缀
    legacy_variant_ev = bc.event_for_target(
        SayuPaperBroadcastTarget(account_id=2, bot_id="onebot:red", real_bot_id="", group_id="9999")
    )
    assert legacy_variant_ev.bot_id == "onebot" and legacy_variant_ev.real_bot_id == "onebot:red"

    ambiguous_ev = bc.event_for_target(
        SayuPaperBroadcastTarget(account_id=2, bot_id="onebot", bot_self_id="", ws_bot_id="", group_id="9998")
    )
    wrong_platform_ev = Event(
        bot_id="discord",
        bot_self_id="dc_1",
        user_type="group",
        group_id="9998",
        user_id="u1",
        WS_BOT_ID="ws_a",
        real_bot_id="discord",
    )
    hm.delete_session(wrong_platform_ev)
    hm.add_message(wrong_platform_ev, "user", "测试消息", user_name="测试用户A")
    monkeypatch.setattr(gss, "active_bot", {"ws_a": _Bot("ws_a"), "ws_b": _Bot("ws_b")})
    assert bc._bind_live_ws(ambiguous_ev) is None

    # 同群存在较新异平台会话时，仍能命中较早的同平台在线连接（不被异平台遮蔽）
    ob_9998 = Event(
        bot_id="onebot",
        bot_self_id="ob_1",
        user_type="group",
        group_id="9998",
        user_id="u1",
        WS_BOT_ID="ws_b",
        real_bot_id="onebot:red",
    )
    hm.delete_session(ob_9998)
    hm.add_message(ob_9998, "user", "测试消息", user_name="测试用户A")
    shadowed_ev = bc.event_for_target(
        SayuPaperBroadcastTarget(
            account_id=2, bot_id="onebot", real_bot_id="onebot:red", bot_self_id="", ws_bot_id="", group_id="9998"
        )
    )
    assert bc._bind_live_ws(shadowed_ev) is gss.active_bot["ws_b"]

    # 多连接无同群本平台历史时，若在线连接名唯一匹配平台仍可直达
    onebot_direct = _Bot("onebot")
    monkeypatch.setattr(gss, "active_bot", {"ws_a": _Bot("ws_a"), "onebot": onebot_direct})
    no_hist_ev = bc.event_for_target(
        SayuPaperBroadcastTarget(
            account_id=2, bot_id="onebot", real_bot_id="onebot:red", bot_self_id="", ws_bot_id="", group_id="9998"
        )
    )
    assert bc._bind_live_ws(no_hist_ev) is onebot_direct
    hm.delete_session(wrong_platform_ev)
    hm.delete_session(ob_9998)
    monkeypatch.setattr(gss, "active_bot", {"ws_live": fake_raw})

    acc = SayuPaperAccount(id=2, name="积极盘", cash=1e6)
    targets = [
        SayuPaperBroadcastTarget(
            account_id=2, bot_id="onebot", real_bot_id="onebot:red", group_id="bad_grp", created_by="u1"
        ),
        SayuPaperBroadcastTarget(
            account_id=2, bot_id="onebot", real_bot_id="onebot:red", group_id="good_grp", created_by="u1"
        ),
    ]
    delivered: list[str] = []
    seen_state: list[tuple[object, str, str]] = []

    async def _list_targets(_aid: int, *, enabled_only: bool = True) -> list[SayuPaperBroadcastTarget]:
        _ = enabled_only
        return targets

    async def _emit(
        *,
        event: Event,
        message: str,
        bot: Bot,
        **_kwargs: object,
    ) -> bool:
        gid = event.group_id or ""
        seen_state.append((current_turn(), bot.bot_self_id, event.real_bot_id))
        if gid == "bad_grp":
            raise RuntimeError("bot offline")
        delivered.append(f"{gid}:{message}")
        return True

    async def _get_acc(_aid: int) -> SayuPaperAccount:
        return acc

    seed_ev = Event(
        bot_id="onebot",
        bot_self_id="bot_resolved_1",
        user_type="group",
        group_id="good_grp",
        user_id="u1",
        WS_BOT_ID="ws_live",
        real_bot_id="onebot:red",
    )
    hm.delete_session(seed_ev)
    hm.add_message(seed_ev, "user", "测试消息", user_name="测试用户A")

    monkeypatch.setattr(pt_db.PaperBroadcastRepo, "list_by_account", _list_targets)
    monkeypatch.setattr(pt_db.PaperAccountRepo, "get_by_id", _get_acc)
    monkeypatch.setattr(bc, "_call_emitter", _emit)

    stale_turn = InboxTurn(session_id="group:9999", persona_name="测试人格", entries=(), from_seq=0, head_seq=1)
    tok = bind_turn(stale_turn)
    try:
        sent = asyncio.run(bc.broadcast_text(2, "买入测试", trigger_reason="test"))
    finally:
        reset_turn(tok)
        hm.delete_session(seed_ev)
    assert sent == 1 and delivered == ["good_grp:买入测试"]
    assert seen_state == [(None, "", "onebot:red"), (None, "bot_resolved_1", "onebot:red")]
    line = bc.format_fill_line(
        account_name="积极盘",
        side="sell",
        stock_code="600519",
        stock_name="贵州茅台",
        qty=100,
        price=1500.0,
        realized_pnl=1200.0,
        reason="止盈",
    )
    assert "[积极盘]" in line and "+¥1,200" in line and "止盈" in line
