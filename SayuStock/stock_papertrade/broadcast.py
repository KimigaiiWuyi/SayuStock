"""模拟盘播报：把一个账户的成交/通知扇出到它订阅的所有群。

**为什么不能直接复用触发上下文的 Event**（老实现的做法）：多盘之后，成交是
Kanban cron 里发生的，此时根本没有"触发上下文"——心跳树的 Event 是初始化那一刻
的那个群。而一个盘可能要同时推 3 个群，Event 只有一个 group_id。

所以播报目标必须是**数据**（``SayuPaperBroadcastTarget`` 表），每个目标独立
造一个 Event 去投递。造 Event 时四个字段少一个都会投错：

- ``ws_bot_id`` → ``Event.WS_BOT_ID`` 用来在 ``gss.active_bot`` 里挑连接。
- ``bot_self_id`` → 进 ``Event.session_id``，缺了会同步进错误的 AI 会话历史。
- ``bot_id`` → 平台族（onebot/discord/...），用于能力分支与历史匹配。
- ``real_bot_id`` → 完整平台 ID（onebot:red/...），下发时适配器按它路由。

四者都在建目标那一刻从真实 Event 上抄下来存库，见 ``PaperBroadcastRepo.add``。
"""

from __future__ import annotations

from typing import List, Literal, Optional

from gsuid_core.bot import Bot, _Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event

from . import db
from ..utils.database.papertrade_models import (
    SayuPaperAccount,
    SayuPaperBroadcastTarget,
    platform_family,
)

ProactiveSource = Literal["heartbeat", "scheduled_task", "kanban", "tool"]

# 群聊冒泡只带一行原因；超长截断，避免模型把整段 reasoning 灌进群。
REASON_MAX_CHARS: int = 120

__all__ = [
    "REASON_MAX_CHARS",
    "event_for_target",
    "broadcast_text",
    "broadcast_fill",
    "format_fill_line",
]


def _one_line_reason(reason: str) -> str:
    text = " ".join(reason.split())
    if not text:
        return ""
    if len(text) <= REASON_MAX_CHARS:
        return text
    return f"{text[: REASON_MAX_CHARS - 1]}…"


def event_for_target(target: SayuPaperBroadcastTarget) -> Event:
    """按播报目标造一个可投递的 ``Event``。

    ``user_id`` 用 ``created_by``（加这个群的人）而不是空串：``emit_proactive_message``
    会把主动消息同步进 ``user_id`` 的 AI 会话历史，空串会让所有盘的播报堆进同一条
    "空用户"会话里。``real_bot_id`` 必须保留完整平台 ID（如 ``onebot:red``）。
    """
    raw_bot = (target.bot_id or "").strip()
    raw_real = (target.real_bot_id or "").strip()
    real_bot_id = raw_real or raw_bot or "Bot"
    bot_id = platform_family(raw_bot or real_bot_id)
    return Event(
        bot_id=bot_id,
        bot_self_id=target.bot_self_id or "",
        user_type="group",
        group_id=target.group_id or None,
        user_id=target.created_by or "",
        user_pm=0,
        WS_BOT_ID=target.ws_bot_id or None,
        real_bot_id=real_bot_id,
    )


async def _targets(account_id: int) -> List[SayuPaperBroadcastTarget]:
    try:
        return await db.PaperBroadcastRepo.list_by_account(account_id, enabled_only=True)
    except Exception as e:
        logger.warning(f"[SayuStock][PaperTrade] 读播报目标失败 account_id={account_id}: {e}")
        return []


_KNOWN_PLATFORM_FAMILIES: frozenset[str] = frozenset(
    {
        "onebot",
        "onebot_v12",
        "discord",
        "telegram",
        "kook",
        "feishu",
        "qq_official",
        "qqgroup",
        "qq_group",
        "ntchat",
        "chronocat",
        "villa",
        "dodo",
        "wx",
    }
)


def _match_platform_session_ws(event: Event, bots: dict[str, _Bot]) -> str:
    """在活跃连接里按目标群与平台家族反查最近会话的 WS_BOT_ID。"""
    from gsuid_core.message_history import get_history_manager

    raw_target = event.group_id if event.user_type != "direct" else event.user_id
    target_id = str(raw_target or "").strip()
    if not target_id:
        return ""
    hm = get_history_manager()
    family = platform_family(event.bot_id)
    known_family = family if family and family != "Bot" else ""
    want_self = (event.bot_self_id or "").strip()
    if want_self == "0":
        want_self = ""

    infos = hm.get_all_sessions_info()
    matched: list[tuple[int, float, str]] = []
    for key in hm.list_sessions():
        if hm.get_history_count(key) <= 0:
            continue
        ws_cand = (key.WS_BOT_ID or "").strip()
        if not ws_cand or ws_cand not in bots:
            continue
        if event.user_type == "direct":
            if key.user_type != "direct" or str(key.user_id or "") != target_id:
                continue
        elif key.user_type == "direct" or str(key.group_id or "") != target_id:
            continue
        if known_family and platform_family(key.bot_id) != known_family:
            continue
        key_self = (key.bot_self_id or "").strip()
        if want_self and key_self != want_self:
            continue
        info = infos[key.session_id] if key.session_id in infos else {}
        raw_access = info["last_access"] if "last_access" in info else 0.0
        last_access = float(raw_access) if isinstance(raw_access, (int, float)) else 0.0
        self_hit = 1 if (want_self and key_self == want_self) else 0
        matched.append((self_hit, last_access, ws_cand))

    if not matched:
        return ""
    if not known_family and len({ws for _, _, ws in matched}) > 1:
        return ""
    matched.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return matched[0][2]


def _match_active_platform_ws(event: Event, bots: dict[str, _Bot]) -> str:
    """历史未命中时，仅在活跃连接中存在唯一同平台标识时才路由。"""
    real_id = (event.real_bot_id or "").strip()
    family = platform_family(event.bot_id)
    known_family = family if family and family != "Bot" else ""
    if real_id and real_id != "Bot":
        exact = [wid for wid, b in bots.items() if b.bot_id == real_id]
        if len(exact) == 1:
            return exact[0]
    if known_family:
        by_family = [wid for wid, b in bots.items() if platform_family(b.bot_id) == known_family]
        if len(by_family) == 1:
            return by_family[0]
    return ""


def _bind_live_ws(event: Event) -> _Bot | None:
    """给 Event 补上当前能用的 WS 连接。

    多连接部署只在历史会话能明确匹配目标群与同平台，或在线连接名唯一匹配同平台时换线；
    唯一在线连接允许兜底（显式异平台连接除外），否则拒绝猜测，避免消息塞进错误适配器。
    """
    from gsuid_core.gss import gss

    bots = gss.active_bot
    if not bots:
        return None
    wanted = (event.WS_BOT_ID or "").strip()
    if wanted and wanted in bots:
        return bots[wanted]

    ws_id = _match_platform_session_ws(event, bots) or _match_active_platform_ws(event, bots)
    if not ws_id:
        if len(bots) != 1:
            logger.warning(
                f"[SayuStock][PaperTrade] 播报路由无法匹配目标群 group={event.group_id} "
                f"bot_id={event.bot_id!r} self={event.bot_self_id!r}，多连接下拒绝猜测；请重发「模拟盘推送添加」"
            )
            return None
        sole_id = next(iter(bots))
        sole_family = platform_family(bots[sole_id].bot_id)
        want_family = platform_family(event.bot_id)
        if (
            want_family
            and want_family != "Bot"
            and sole_family in _KNOWN_PLATFORM_FAMILIES
            and sole_family != want_family
        ):
            logger.warning(
                f"[SayuStock][PaperTrade] 唯一在线连接 {sole_id} 属于其他平台（目标 {want_family}），"
                f"拒绝跨平台投递 group={event.group_id}"
            )
            return None
        ws_id = sole_id

    if ws_id != wanted:
        logger.warning(
            f"[SayuStock][PaperTrade] 播报 Event 无有效 ws_bot_id（存的是 {wanted!r}），"
            f"使用连接 {ws_id}；请在目标群重发「模拟盘推送添加」锁死路由"
        )
    event.WS_BOT_ID = ws_id
    return bots[ws_id]


def _resolve_event_identity(event: Event) -> None:
    """在构造 Bot 前先补齐缺失的 bot_self_id / bot_id，避免 Bot 冻结空身份。"""
    from gsuid_core.message_history import get_history_manager
    from gsuid_core.ai_core.proactive.emitter import resolve_event_session_identity

    prev_bot_id = event.bot_id
    resolve_event_session_identity(event)
    if not event.bot_id or event.bot_id == "Bot" or (event.WS_BOT_ID and event.bot_id == event.WS_BOT_ID):
        res_bid, res_self = get_history_manager().resolve_session_identity(
            ws_bot_id=event.WS_BOT_ID,
            bot_id="",
            target_type=event.user_type,
            target_id=event.group_id if event.user_type != "direct" else event.user_id,
        )
        if res_bid and res_bid != "Bot":
            event.bot_id = res_bid
        if (not event.bot_self_id or event.bot_self_id == "0") and res_self:
            event.bot_self_id = res_self
    if (
        not event.real_bot_id
        or event.real_bot_id == "Bot"
        or (event.bot_id != prev_bot_id and event.real_bot_id == prev_bot_id)
    ):
        event.real_bot_id = event.bot_id


async def _call_emitter(
    *,
    event: Event,
    message: str,
    source: ProactiveSource,
    trigger_reason: str,
    suppress_when_heartbeat_recent: bool,
    bot: Bot,
) -> bool:
    from gsuid_core.ai_core.proactive.emitter import emit_proactive_message

    return bool(
        await emit_proactive_message(
            event=event,
            message=message,
            source=source,
            trigger_reason=trigger_reason,
            suppress_when_heartbeat_recent=suppress_when_heartbeat_recent,
            bot=bot,
        )
    )


async def _emit(
    *,
    event: Event,
    message: str,
    source: ProactiveSource,
    trigger_reason: str,
    suppress_when_heartbeat_recent: bool,
) -> bool:
    raw = _bind_live_ws(event)
    if raw is None:
        logger.warning(
            f"[SayuStock][PaperTrade] 无在线 Bot，跳过播报 group={event.group_id} ws_bot_id={event.WS_BOT_ID!r}"
        )
        return False
    _resolve_event_identity(event)
    bot = Bot(raw, event)
    from gsuid_core.ai_core.inbox.turn import detached_turn_scope

    with detached_turn_scope():
        return await _call_emitter(
            event=event,
            message=message,
            source=source,
            trigger_reason=trigger_reason,
            suppress_when_heartbeat_recent=suppress_when_heartbeat_recent,
            bot=bot,
        )


async def broadcast_text(
    account_id: int,
    message: str,
    *,
    trigger_reason: str,
    source: ProactiveSource = "tool",
    suppress_when_heartbeat_recent: bool = False,
) -> int:
    """把一段文本推给账户订阅的所有群，返回成功条数。

    **绝不抛异常**：播报失败不能连累已经落库的成交。单个群失败（bot 掉线 / 被踢）
    记 warning 并继续推下一个群 —— 一个群挂掉不该让其它群收不到。
    """
    if account_id <= 0 or not message:
        return 0
    targets = await _targets(account_id)
    if not targets:
        logger.warning(f"[SayuStock][PaperTrade] 账户 {account_id} 无启用中的播报目标，跳过播报")
        return 0

    ok: int = 0
    for t in targets:
        try:
            sent = await _emit(
                event=event_for_target(t),
                message=message,
                source=source,
                trigger_reason=trigger_reason,
                suppress_when_heartbeat_recent=suppress_when_heartbeat_recent,
            )
            if sent:
                ok += 1
            else:
                logger.warning(
                    f"[SayuStock][PaperTrade] 播报到群 {t.group_id} 未发出 "
                    f"(ws_bot_id={t.ws_bot_id!r} bot_self_id={t.bot_self_id!r})"
                )
        except Exception as e:
            logger.warning(f"[SayuStock][PaperTrade] 播报到群 {t.group_id} 失败（已跳过）: {e}")
    if ok == 0:
        logger.warning(f"[SayuStock][PaperTrade] 账户 {account_id} 成交播报 0/{len(targets)} 成功：{message[:80]}")
    return ok


def format_fill_line(
    *,
    account_name: str,
    side: str,
    stock_code: str,
    stock_name: str,
    qty: int,
    price: float,
    realized_pnl: float,
    show_account: bool = True,
    reason: str = "",
) -> str:
    """成交冒泡文案。

    多盘之后**必须带盘名前缀**：同一个群可能同时订阅 2 个盘的播报，不带前缀
    用户看到两条"🟢 买入 XX"根本分不清是哪个策略下的手。
    有 ``reason`` 时另起一行「原因：…」，空串则只推成交行。
    """
    name: str = stock_name or stock_code
    prefix: str = f"[{account_name}] " if show_account and account_name else ""
    if side == "sell":
        sign: str = "+" if realized_pnl >= 0 else "-"
        head = f"{prefix}🔴 卖出 {name}({stock_code}) {qty} 股 @¥{price:.2f}（{sign}¥{abs(realized_pnl):,.0f}）"
    else:
        head = f"{prefix}🟢 买入 {name}({stock_code}) {qty} 股 @¥{price:.2f}"
    note = _one_line_reason(reason)
    if not note:
        return head
    return f"{head}\n原因：{note}"


async def broadcast_fill(
    account: Optional[SayuPaperAccount],
    *,
    side: str,
    stock_code: str,
    stock_name: str,
    qty: int,
    price: float,
    realized_pnl: float,
    reason: str = "",
) -> int:
    """成交后的确定性播报（buy/sell 都推：成交行 + 可选原因行）。

    这是**系统级播报**，不依赖决策代理的最终输出（代理最终永远只出
    ``<<NO_BROADCAST>>``）。每次 ``papertrade_trade_insert`` 成功即调一次。
    """
    if account is None or account.id is None:
        return 0
    line = format_fill_line(
        account_name=account.name,
        side=side,
        stock_code=stock_code,
        stock_name=stock_name,
        qty=qty,
        price=price,
        realized_pnl=realized_pnl,
        reason=reason,
    )
    return await broadcast_text(
        account.id,
        line,
        trigger_reason=f"papertrade_fill:{account.name}:{stock_code}:{side}",
        source="tool",
        suppress_when_heartbeat_recent=False,  # 成交播报是关键信息，不被心跳抑制
    )
