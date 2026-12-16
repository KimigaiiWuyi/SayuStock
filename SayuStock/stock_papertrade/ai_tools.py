"""模拟盘 ai_tools 集合。

17 个 ai_tools，分三类（**没有重叠**，每个工具只做一件事）：
- 业务/账本（**7 个只读**，capability_domain="AI模拟盘"，category="common"）
  —— 主 persona + 能力代理都能用
  —— 含 ``papertrade_account_list``：多盘时先看有哪些盘，再拿盘名查明细
  —— 含 ``papertrade_holdings_image``：仿「我的自选」的持仓简图（含今日涨跌+持仓浮盈）
- 能力代理私有（**7 个写**，capability_domain="AI模拟盘"，category="default" + visible_when）
  —— 仅 papertrade_*_agent 可见；防止主 persona 误调写操作
  —— decision_insert / trade_insert / position_upsert / position_plan_update /
     candidate_refresh / match_order / snapshot_write
- 通用辅助（3 个，capability_domain="AI模拟盘"，category="common"）
  —— 财报 / 指标 / 交易日判断

**删除的工具**（已收敛到 trigger 或被废弃）：
- ~~papertrade_account_create~~ —— 与 trigger ``send_init_command`` 重叠；统一走 trigger
- ~~papertrade_account_update~~ —— 死代码（没有命令 / 流程使用）

**账户解析：读工具与写工具走的是两条不同的路，这不是冗余**（见 ``account_scope``）：

- **读工具**收 ``account_name``：传了按名字查；留空时若在心跳树 / grant 里则绑定
  该盘，否则默认盘。
- **写工具不收账户参数**，只认 ``root_task_id``（框架派发 Kanban 任务时注入，LLM
  伪造不了）。若写工具也按 LLM 传的盘名解析，它拼错一个字轻则整轮心跳被拒到空转，
  重则把 A 盘的成交静默写进 B 盘的账本。

**写工具的两道闸**：``visible_when`` 只是不把工具端到模型面前，真正鉴权的是工具体
内的 ``_deny_write`` —— 只有账户自己的 Kanban 心跳树、或 ``grant_write()`` 显式授权
的路径能写，用户指使一律拒。
"""

import json
import datetime as _dt
from typing import Any, Set, Dict, TypedDict

from pydantic_ai import RunContext

from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.planning.runtime import PlanRunContext, get_plan_context

from . import db, broadcast, strategies, account_scope
from .strategy import (
    MODE_RULES,
    MACRO_SEVERE_FLAG_KEY,
    MACRO_SEVERE_TITLES_KEY,
    normalize_stop_pct,
    parse_llm_json_object,
    normalize_plan_indicators,
)
from .indicators import compute_indicators
from ..utils.market import KlinePeriod, get_market, is_market_error
from .quote_service import quote_service
from .trading_calendar import (
    is_trading_time,
    trading_day_summary,
    is_a_share_trading_day,
)
from ..utils.eastmoney_finance import (
    get_cash_flow,
    get_balance_sheet,
    get_income_statement,
    get_financial_snapshot,
)
from ..utils.stock.request_utils import get_code_id
from ..utils.market.convert.dataframe import kline_to_df
from ..utils.database.papertrade_models import SayuPaperAccount, SayuPaperPosition

# ============================================================
# 语境工具池标签（context_tags）
#
# 2026-07-02 修复"@早柚问持仓却答空仓"的召回断链：主 persona 的工具是按用户
# 这句话**语义召回**装配的，"持仓 / 账户 / 收益"很容易被 send_my_stock（查
# 用户**个人自选股**的 trigger 命令）+ 通用 record_* 抢走名额，导致真正读
# SQLModel 三张表的 papertrade_account_query / papertrade_position_list
# **压根没进主 persona 的工具清单** → persona 只能瞎猜 record_list /
# artifact_get_recent（读错存储）→ 报"空仓"。
#
# 声明 context_tags 后，框架在**金融/股票语境的群**里会把这几个只读账本工具
# 直接**按群画像标签自动装配**（get_tools_by_context_tags），不再依赖单句
# 语义召回是否命中——问"你现在什么持仓"时它们已经在工具池里。
#
# 标签同时覆盖群画像常见的中英文写法（匹配大小写不敏感、按标签重叠数打分）。
# ============================================================
_PAPERTRADE_CTX_TAGS: list[str] = [
    "Stock",
    "Finance",
    "股票",
    "金融",
    "投资",
    "模拟盘",
    "持仓",
]


# ============================================================
# TypedDict：每个 ai_tool 的 JSON 输出契约，供下游 JSON 序列化
# ============================================================
class _AccountView(TypedDict):
    account_id: int
    account_name: str
    strategy_id: str
    origin_group_id: str
    scope_note: str
    cash: float
    initial_cash: float
    principal: float
    position_value: float
    total_equity: float
    total_unrealized_pnl: float
    total_unrealized_pnl_pct: float
    realized_pnl: float
    position_count: int
    quote_stale_count: int
    mode: str
    frequency_minutes: int
    enabled: int
    kanban_init_root_id: str | None
    kanban_period_root_id: str | None
    last_decided_at: str | None


class _PositionItem(TypedDict):
    stock_code: str
    stock_name: str
    secid: str
    qty: int
    avg_cost: float
    current_price: float
    market_value: float
    unrealized_pnl: float
    unrealized_pnl_pct: float
    quote_age_seconds: int | None
    quote_source: str  # "live" | "db" | "cost"
    opened_at: str | None
    plan_stop_price: float | None
    plan_stop_pct: float | None
    plan_take_price: float | None
    plan_thesis: str | None
    plan_updated_at: str | None
    plan_rev_count: int


class _TradeItem(TypedDict):
    id: int
    stock_code: str
    stock_name: str
    side: str
    price: float
    qty: int
    amount: float
    fee: float
    realized_pnl: float
    reason: str
    snapshot: str
    decision_id: int | None
    mode: str
    decided_at: str | None
    executed_at: str | None


class _WatchlistItem(TypedDict):
    stock_code: str
    stock_name: str
    user_id: str
    note: str
    created_at: str | None


class _MatchResultView(TypedDict):
    ok: bool
    side: str
    code: str
    requested_qty: int
    actual_qty: int
    price: float  # 实际成交价（= 撮合时刻实时行情价，不是调用方传的参考价）
    requested_price: float  # 调用方传入的参考价（0=未传）
    price_source: str  # "live"（实时行情） / "caller"（行情不可达时的降级，仅诊断）
    amount: float
    commission: float
    stamp_tax: float
    fee_total: float
    reason: str


class _TradingDayView(TypedDict):
    is_trading_day: bool
    is_trading_time: bool
    should_decide: bool
    desc: str


# ============================================================
# 上下文推断辅助
# ============================================================
# 写工具的 profile 白名单。**逐个枚举而非前缀匹配**：``startswith("papertrade_")``
# 意味着任何人新注册一个叫 papertrade_xxx 的画像就白拿下单权限。
_WRITE_AGENT_PROFILES_BASE: frozenset[str] = frozenset(
    {
        "papertrade_setup_agent",
        "papertrade_snapshot_agent",
        "papertrade_pool_refresh_agent",
        "papertrade_reporter_agent",
    }
)


def _write_agent_profiles() -> frozenset[str]:
    return _WRITE_AGENT_PROFILES_BASE | {s.agent_profile for s in strategies.list_strategies()}


async def _read_account(account_name: str = "") -> SayuPaperAccount | None:
    """读工具：显式盘名优先；空名绑定当前心跳树 / grant，再回落默认盘。"""
    return await account_scope.resolve_account_for_read(
        name=account_name,
        root_task_id=_root_task_id(),
    )


def _root_task_id() -> str:
    plan_ctx: PlanRunContext | None = get_plan_context()
    return plan_ctx.root_task_id if plan_ctx is not None else ""


async def _write_account(account_name: str = "") -> tuple[SayuPaperAccount | None, str]:
    """**写工具**的账户解析：只认 ``root_task_id``，返回 ``(account, 提示/拒绝理由)``。

    ``account_name`` 仅作一致性校验（对不上时纠正而非拒绝），绝不作为解析依据 ——
    详见 ``account_scope.resolve_account_for_write``。
    """
    acc, note = await account_scope.resolve_account_for_write(_root_task_id(), account_name=account_name)
    if acc is not None:
        disabled = account_scope.account_disabled_reason(acc)
        if disabled:
            return (None, disabled)
    return acc, note


def _current_profile() -> str:
    """当前执行体画像；不在任务上下文里（如主 persona 直聊）时为空串。"""
    plan_ctx: PlanRunContext | None = get_plan_context()
    return plan_ctx.agent_profile if plan_ctx is not None else ""


def _visible_to_papertrade_agent(ctx: RunContext[ToolContext]) -> bool:
    """写工具的展示层过滤（visible_when）。

    只是"不把工具端到模型面前"，**不是鉴权** —— profile 能被主 persona 临时委派
    出来。真正的闸门是每个写工具体内的 ``_deny_write``。
    """
    return _current_profile() in _write_agent_profiles()


async def _deny_write(account: SayuPaperAccount | None) -> str:
    """写工具的执行层鉴权；放行返回 ``""``，否则返回给 LLM 的拒绝理由。"""
    return await account_scope.deny_write_reason(_root_task_id(), account)


def _strategy_of(account: SayuPaperAccount) -> tuple[strategies.Strategy, dict[str, Any]]:
    """拿账户的策略对象 + 归一化参数。"""
    return strategies.resolve_with_params(
        account.strategy_id,
        db.parse_strategy_params(account.strategy_params),
    )


async def _gate_entry(
    account: SayuPaperAccount,
    *,
    stock_code: str,
    indicators: dict[str, Any],
    score: float,
    source: str,
    side: str,
) -> str:
    """落库硬闸。量能盘的顶底/放量在这里用日 K 函数算，覆盖 Agent 传入值。

    buy 侧再把宏观事件表里「进行中 + risk_off + 高危」的事实注入 indicators
    （``_macro_severe_*`` 内部键），让 ``macro_gate_reason`` 能拒掉与表矛盾的「进攻」。
    """
    from .strategies.base import _is_stop_triggered
    from .strategies.volume_extremum import VolumeExtremumStrategy, load_structure

    strategy, params = _strategy_of(account)
    merged = dict(normalize_plan_indicators(indicators))
    # 止损卖必须先放行：load_structure 失败会短路，把 stop_triggered 旁路锁死
    if str(side).strip().lower() == "sell" and _is_stop_triggered(merged):
        return ""
    if str(side).strip().lower() == "buy":
        from ..stock_macro.repo import MacroEventRepo
        from ..stock_macro.ai_tools import severe_risk_off_titles

        severe = await MacroEventRepo.list_open_severe()
        merged[MACRO_SEVERE_FLAG_KEY] = bool(severe)
        merged[MACRO_SEVERE_TITLES_KEY] = severe_risk_off_titles(severe)
    if strategy.id == VolumeExtremumStrategy.id:
        measured = await load_structure(stock_code, params, intent=side)
        if isinstance(measured, str):
            return measured
        merged.update(measured.as_indicators())
    return strategy.validate_entry(
        params,
        strategies.GateInput(
            stock_code=stock_code,
            indicators=merged,
            score=score,
            source=source,
            side=side,
        ),
    )


def _plan_dict_from_json(*raws: str) -> dict[str, Any]:
    """按参数顺序合并 snapshot/indicators JSON，后者覆盖前者，再摊平止损别名。"""
    merged: dict[str, object] = {}
    for raw in raws:
        merged.update(parse_llm_json_object(raw))
    return dict(normalize_plan_indicators(merged))


# ============================================================
# 0) Enrich Helper：把持仓补上"现价 / 市值 / 浮盈"
#
# 2026-07-01 新增：``papertrade_position_list`` / ``papertrade_account_query``
# 之前不返回现价，agent 拿到数据后无法算持仓市值 / 浮盈 / 总资产。本 helper
# 自动：
#
#   1. 读 DB 持仓
#   2. 找出 ``last_quote_at`` 超过 ``max_stale_seconds`` 的行（含 None）
#   3. 把 secid 喂 ``quote_service.get_quotes_batch``（60s TTL 内存缓存 + 东财 push2）
#   4. 成功的报价 ``PaperPositionRepo.bulk_set_quote`` 写回 DB（让下次调用立即看到）
#   5. 失败的报价降级 ``last_quote_price → avg_cost``
#
# 返回值每条带 ``quote_source`` 字段："live" / "db" / "cost"，LLM 据此知道
# 数据新鲜度，避免拿着过期报价瞎决策。
# ============================================================
from gsuid_core.logger import logger as _gslogger  # noqa: E402  -- pyright 看不见根包导入


async def _get_enriched_positions(
    account_id: int,
    *,
    max_stale_seconds: int = 60,
) -> list[tuple[SayuPaperPosition, dict]]:
    """拿 enriched 后的持仓列表。

    Args:
        account_id: 账户 id。
        max_stale_seconds: 报价超过多少秒就算 stale，触发刷新。

    Returns:
        ``[(position, enrichment_dict), ...]`` 其中 ``enrichment_dict``:
        ``current_price`` / ``market_value`` / ``unrealized_pnl`` /
        ``unrealized_pnl_pct`` / ``quote_age_seconds`` / ``quote_source``
        （"live"=60s 内/db=已有缓存但超龄/cost=未刷过用均价兜底）。
        ``quote_age_seconds`` 为 None 表示从未刷过价。
    """
    positions: list[SayuPaperPosition] = await db.PaperPositionRepo.list_by_account(account_id)
    if not positions:
        return []

    now = _dt.datetime.now()
    # 1) 找出需要刷新的持仓
    to_refresh: list[SayuPaperPosition] = []
    for p in positions:
        if not p.last_quote_at:
            to_refresh.append(p)
            continue
        try:
            age = (now - p.last_quote_at).total_seconds()
        except TypeError:
            # 老库 last_quote_at 是 None / 字符串乱码等异常情况
            to_refresh.append(p)
            continue
        if age > max_stale_seconds:
            to_refresh.append(p)

    # 2) 批量拉一次报价（缓存优先；缺失项并发穿透）。结果**就地复用**给"写 DB"
    #    和"组装 enrichment"，避免双重 HTTP 调用。
    secid_to_fresh: Dict[str, float] = {}
    if to_refresh:
        secids = [p.secid for p in to_refresh if p.secid]
        if secids:
            try:
                fetched = await quote_service.get_quotes_batch(secids)
            except Exception as e:
                _gslogger.debug(f"[SayuStock][PaperTrade] quote_service.get_quotes_batch 异常：{e}")
                fetched = {}
            secid_to_fresh = {secid: float(price) for secid, price in fetched.items() if price is not None}
            # 3) 写回 DB（让下一次调用立即看到新价，省一次 API）
            if secid_to_fresh:
                writes: list[dict] = [
                    {
                        "stock_code": p.stock_code,
                        "price": secid_to_fresh[p.secid],
                        "at": now,
                    }
                    for p in to_refresh
                    if p.secid in secid_to_fresh
                ]
                if writes:
                    try:
                        await db.PaperPositionRepo.bulk_set_quote(writes, account_id)
                    except Exception as e:
                        # 老库可能列未迁移完；这里 swallow 不影响主流程
                        _gslogger.debug(f"[SayuStock][PaperTrade] bulk_set_quote 写 DB 失败（降级）：{e}")

    # 4) 拼 enrichment——不再二次读 DB，组合原 position + secid_to_fresh
    enriched: list[tuple[SayuPaperPosition, dict]] = []
    for p in positions:
        fresh = secid_to_fresh.get(p.secid) if p.secid else None
        if fresh is not None:
            current_price = fresh
            quote_source = "live"
            quote_age = 0
            last_quote_at = now
        elif p.last_quote_price is not None and p.last_quote_at is not None:
            current_price = p.last_quote_price
            quote_source = "db"
            try:
                quote_age = int((now - p.last_quote_at).total_seconds())
            except TypeError:
                quote_age = None
            last_quote_at = p.last_quote_at
        else:
            # 用均价兜底；最后兜
            current_price = p.avg_cost if p.avg_cost else 0.0
            quote_source = "cost"
            quote_age = None
            last_quote_at = None

        cost_basis = p.avg_cost * p.qty if p.avg_cost else 0.0
        market_value = current_price * p.qty
        unrealized_pnl = (current_price - p.avg_cost) * p.qty if p.avg_cost else 0.0
        unrealized_pnl_pct = (unrealized_pnl / cost_basis * 100) if cost_basis else 0.0

        enrichment: dict[str, Any] = {
            "current_price": round(current_price, 4),
            "market_value": round(market_value, 2),
            "unrealized_pnl": round(unrealized_pnl, 2),
            "unrealized_pnl_pct": round(unrealized_pnl_pct, 4),
            "quote_age_seconds": quote_age,
            "quote_source": quote_source,
            "last_quote_at": last_quote_at.isoformat() if last_quote_at else None,
        }
        enriched.append((p, enrichment))
    return enriched


def _aggregate_enriched(
    enriched: list[tuple[SayuPaperPosition, dict]],
) -> dict[str, float]:
    """聚合 enriched 持仓用于 ``papertrade_account_query`` 输出。"""
    position_value: float = 0.0
    total_unrealized_pnl: float = 0.0
    quote_stale_count: int = 0
    for _, e in enriched:
        if e["quote_source"] != "live":
            quote_stale_count += 1
        position_value += float(e["market_value"])
        total_unrealized_pnl += float(e["unrealized_pnl"])
    return {
        "position_value": round(position_value, 2),
        "total_unrealized_pnl": round(total_unrealized_pnl, 2),
        "quote_stale_count": quote_stale_count,
    }


# ============================================================
# 1) 业务/账本工具（7 个，主人格 + 能力代理共用）
# ============================================================


@ai_tools(
    covers=["列出全部 AI 模拟盘：盘名/策略/总资产/状态"],
    category="common",
    capability_domain="AI模拟盘",
    context_tags=_PAPERTRADE_CTX_TAGS,
)
async def papertrade_account_list(ctx: RunContext[ToolContext]) -> str:
    """列出**所有**模拟盘（盘名 / 策略 / 总资产 / 状态）。

    ⚠️ 多盘之后这是**其它 papertrade_* 工具的前置**：用户说「你的模拟盘怎么样」
    而库里有多个盘时，先调本工具看有哪些盘，再拿 ``account_name`` 去查明细。
    **不要**凭空猜盘名——猜错会解析不到盘，用户会看到"不存在这个盘"。

    盘与群**无关**：任意群调用返回的都是同一份全量列表。

    返回 [{account_id, account_name, strategy_id, enabled, cash, initial_cash,
    total_equity, total_pnl_pct, position_count, last_decided_at}, ...]。
    ``total_equity`` 取最近一次收盘快照（当日盘中未刷新时会略滞后，需要精确
    实时值请对具体的盘调 ``papertrade_account_query``）。
    """
    accounts = await db.PaperAccountRepo.list_all()
    if not accounts:
        return account_scope.not_opened_message()
    items: list[dict[str, Any]] = []
    for a in accounts:
        if a.id is None:
            continue
        snap = await db.PaperSnapshotRepo.latest(a.id)
        positions = await db.PaperPositionRepo.list_codes(a.id)
        last_decided: _dt.datetime | None = a.last_decided_at
        items.append(
            {
                "account_id": a.id,
                "account_name": a.name,
                "strategy_id": a.strategy_id,
                "enabled": a.enabled,
                "cash": round(a.cash, 2),
                "initial_cash": a.initial_cash,
                "total_equity": snap.total_equity if snap is not None else None,
                "total_pnl_pct": snap.total_pnl_pct if snap is not None else None,
                "snapshot_date": snap.trade_date.isoformat() if snap is not None and snap.trade_date else None,
                "position_count": len(positions),
                "last_decided_at": last_decided.isoformat() if last_decided else None,
            }
        )
    return json.dumps(items, ensure_ascii=False)


@ai_tools(
    covers=["查询指定模拟盘现金/总资产/浮盈/已实现盈亏"],
    category="common",
    capability_domain="AI模拟盘",
    context_tags=_PAPERTRADE_CTX_TAGS,
)
async def papertrade_account_query(
    ctx: RunContext[ToolContext],
    account_name: str = "",
) -> str:
    """查询 AI 自己的模拟盘（虚拟盘）账户：现金 / 总资产 / 浮盈 / 已实现盈亏 / 持仓数。

    ⚠️ **这是"你（早柚/AI）自己经营的模拟盘账户"的权威数据源**，不是用户个人
    自选股。当有人问「你的模拟盘 / 你现在账户怎么样 / 盈利多少 / 总资产多少 /
    仓位几成 / 今天赚了没」时走这个工具。账户与持仓落在 SQLModel 表里，**不在**
    framework 的 ``record:`` 集合、``state_*`` 或 init 阶段的 artifact 里——**严禁**用
    ``record_list`` / ``state_get`` / ``artifact_get_recent`` 代答账户状态。

    ⚠️ **模拟盘是命名账户，不属于任何群**：同一个盘在任意群提问查到的都是同一份
    数据。返回里的 ``origin_group_id`` 只是**创建时所在的群**，**严禁**因为它与当前
    会话群号不同就说「这个群没有创建过模拟盘」。想知道有哪些盘用
    ``papertrade_account_list``。

    2026-07-01 修复：``total_equity`` 现在是 **真·总资产 = 现金 + Σ持仓市值**，
    不再返回 cash-only；同时给出 ``total_unrealized_pnl`` / ``realized_pnl`` /
    ``position_value`` / ``position_count`` / ``quote_stale_count``，agent
    可以直接做盈亏推算。

    Args:
        account_name: 盘名。留空 = 默认盘（或全库唯一的那个盘）。
    """
    acc = await _read_account(account_name)
    if acc is None or acc.id is None:
        return account_scope.not_opened_message(name=account_name)

    # ── enriched 持仓聚合（自动刷报价，含浮盈 / 现价） ──
    enriched: list[tuple[SayuPaperPosition, dict]] = await _get_enriched_positions(acc.id)
    agg: dict[str, float] = _aggregate_enriched(enriched)
    position_value: float = agg["position_value"]
    total_unrealized_pnl: float = agg["total_unrealized_pnl"]
    quote_stale_count: int = int(agg["quote_stale_count"])

    total_equity: float = round(acc.cash + position_value, 2)
    realized_pnl: float = round(acc.principal - acc.initial_cash, 2)
    total_unrealized_pnl_pct: float = (
        round(total_unrealized_pnl / acc.initial_cash * 100, 4) if acc.initial_cash else 0.0
    )

    last_decided: _dt.datetime | None = acc.last_decided_at
    view: _AccountView = {
        "account_id": acc.id,
        "account_name": acc.name,
        "strategy_id": acc.strategy_id,
        "origin_group_id": acc.group_id,
        "scope_note": account_scope.scope_note_for_llm(acc),
        "cash": acc.cash,
        "initial_cash": acc.initial_cash,
        "principal": acc.principal,
        "position_value": position_value,
        "total_equity": total_equity,
        "total_unrealized_pnl": total_unrealized_pnl,
        "total_unrealized_pnl_pct": total_unrealized_pnl_pct,
        "realized_pnl": realized_pnl,
        "position_count": len(enriched),
        "quote_stale_count": quote_stale_count,
        "mode": acc.mode,
        "frequency_minutes": acc.frequency_minutes,
        "enabled": acc.enabled,
        "kanban_init_root_id": acc.kanban_init_root_id,
        "kanban_period_root_id": acc.kanban_period_root_id,
        "last_decided_at": last_decided.isoformat() if last_decided else None,
    }
    return json.dumps(view, ensure_ascii=False)


@ai_tools(
    covers=["查询模拟盘当前持仓：代码/现价/市值/浮盈/入场止损止盈计划"],
    category="common",
    capability_domain="AI模拟盘",
    context_tags=_PAPERTRADE_CTX_TAGS,
)
async def papertrade_position_list(
    ctx: RunContext[ToolContext],
    account_name: str = "",
) -> str:
    """列出 AI 自己的模拟盘（虚拟盘）当前持仓：持有哪些股票 / 现价 / 市值 / 浮盈。

    ⚠️ **问「你现在持有什么 / 你的持仓 / 买了哪些股 / 现在几只仓」时走这个**——
    这是"你（早柚/AI）自己经营的模拟盘"的权威持仓表（SQLModel），**不是**用户
    个人自选股（那是 ``send_my_stock``）。持仓落在 SQLModel 表里，**不在**
    framework 的 ``record:`` 集合、``state_*`` 或 init artifact 里；返回
    ``ℹ️ ...当前无持仓`` 才代表真的空仓。**严禁**用 ``record_list`` /
    ``artifact_get_recent`` 代答持仓——init artifact 的"0 持仓"是建账时的旧
    快照，成交后永不更新，据它回答会误报空仓。

    ⚠️ **模拟盘是命名账户，不属于任何群**：在任意群提问都查同一份持仓。不要因为
    当前群不是创建盘的那个群就说「这个群没有模拟盘」。

    2026-07-01 修复：每行新增 ``current_price`` / ``market_value`` /
    ``unrealized_pnl`` / ``unrealized_pnl_pct`` / ``quote_age_seconds`` /
    ``quote_source`` 字段。``quote_source`` 语义：
        ``"live"`` = 60s 内新鲜报价
        ``"db"``   = DB 有缓存但超过 max_stale_seconds（默认 60s）
        ``"cost"`` = 从未刷过价，用 avg_cost 兜底

    2026-11-12 新增持仓入场计划字段：``plan_stop_price`` / ``plan_stop_pct`` /
    ``plan_take_price`` / ``plan_thesis``（买入时随成交写入）。卖出复核先读这里；
    历史老持仓为空再回查 ``papertrade_trade_list`` / ``papertrade_decision_list``。

    Args:
        account_name: 盘名。留空 = 默认盘。
    """
    # 未开户与「空仓」必须区分：解析不到账户才是"没有这个盘"，解析到但没持仓是空仓
    acc = await _read_account(account_name)
    if acc is None or acc.id is None:
        return account_scope.not_opened_message(name=account_name)

    enriched: list[tuple[SayuPaperPosition, dict]] = await _get_enriched_positions(acc.id)
    if not enriched:
        return f"ℹ️ 模拟盘「{acc.name}」当前无持仓。{account_scope.scope_note_for_llm(acc)}"

    items: list[_PositionItem] = []
    for p, e in enriched:
        opened_iso = p.opened_at.isoformat() if p.opened_at else None
        items.append(
            {
                "stock_code": p.stock_code,
                "stock_name": p.stock_name,
                "secid": p.secid,
                "qty": p.qty,
                "avg_cost": p.avg_cost,
                "current_price": e["current_price"],
                "market_value": e["market_value"],
                "unrealized_pnl": e["unrealized_pnl"],
                "unrealized_pnl_pct": e["unrealized_pnl_pct"],
                "quote_age_seconds": e["quote_age_seconds"],
                "quote_source": e["quote_source"],
                "opened_at": opened_iso,
                "plan_stop_price": p.plan_stop_price,
                "plan_stop_pct": p.plan_stop_pct,
                "plan_take_price": p.plan_take_price,
                "plan_thesis": p.plan_thesis,
                "plan_updated_at": p.plan_updated_at.isoformat() if p.plan_updated_at else None,
                "plan_rev_count": int(p.plan_rev_count or 0),
            }
        )
    return json.dumps(items, ensure_ascii=False)


@ai_tools(
    covers=["渲染并发送模拟盘持仓简图（含今日涨跌+浮盈）"],
    category="common",
    capability_domain="AI模拟盘",
    context_tags=_PAPERTRADE_CTX_TAGS,
)
async def papertrade_holdings_image(
    ctx: RunContext[ToolContext],
    account_name: str = "",
) -> str:
    """把 AI **模拟盘当前持仓**渲染成「模拟盘自选」HTML 持仓图并发出。

    与用户命令「**模拟盘自选**」/「**模拟盘持仓**」同一张图（也可不经 agent、直接发该命令）。
    模拟盘是命名账户：任意群调用同一个盘名都出同一份持仓图。省略盘名 = 默认盘。

    ⚠️ **这是简化快照，不是完整账户报告**：
    - **有**：账户摘要（现金 / 总资产 / 持仓市值 / 浮盈 / 累计 / 仓位环）、
      每只持仓的数量 / 成本 / 现价 / 市值、**今日涨跌幅**、**持仓收益率（相对成本）**、
      当日分时折线、图例、顶部宽基指数。
    - **没有**：交易流水、决策日志、候选池、群友关注、风控模式细节、历史净值曲线。
      需要完整数据请分别调 ``papertrade_account_query`` /
      ``papertrade_position_list`` / ``papertrade_trade_list`` /
      ``papertrade_decision_list``，或命令「模拟盘查看」「模拟盘记录」。

    与用户「我的自选」的区别：自选只有当日涨跌；本图是 **AI 模拟盘真实持仓**，
    每条同时标 **今日涨跌** 与 **持仓浮盈%**。

    适用：有人问「模拟盘自选 / 模拟盘持仓 / 你现在持仓怎么样 / 发张持仓图 / 仓位图」
    时出图；主 persona 可直接调，不必先委派决策代理。

    Args:
        account_name: 盘名。留空 = 默认盘。
    """
    from gsuid_core.segment import MessageSegment

    from .render import build_holdings_snapshot_image

    acc = await _read_account(account_name)
    if acc is None or acc.id is None:
        return account_scope.not_opened_message(name=account_name)

    bot = ctx.deps.bot
    if bot is None:
        return "❌ 当前上下文拿不到 Bot，无法发图；请改用 papertrade_position_list 文本查询。"

    try:
        result = await build_holdings_snapshot_image(acc.id)
    except Exception as e:
        _gslogger.exception(f"[SayuStock][PaperTrade] holdings_image 渲染失败: {e}")
        return f"❌ 持仓简图渲染失败：{e}；请改用 papertrade_position_list。"

    if isinstance(result, str):
        return result

    await bot.send(MessageSegment.image(result))
    return "✅ 已发送【模拟盘自选】持仓图（今日涨跌+持仓浮盈+分时，不含交易记录）。可再补一句点评，勿复述整表。"


@ai_tools(
    covers=["查询模拟盘历史买卖流水与已实现盈亏"],
    category="common",
    capability_domain="AI模拟盘",
    context_tags=_PAPERTRADE_CTX_TAGS,
)
async def papertrade_trade_list(
    ctx: RunContext[ToolContext],
    account_name: str = "",
    stock_code: str = "",
    limit: int = 20,
    include_snapshot: bool = True,
) -> str:
    """查询 AI 模拟盘（虚拟盘）历史买卖流水（买入/卖出记录 + 已实现盈亏）。

    问「你都买卖过什么 / 最近成交 / 交易记录 / 某只股什么时候买的」走这个。
    数据在 SQLModel 流水表，**不在** ``record:`` 集合 / ``state_*``。

    返回字段含 ``reason`` / ``snapshot``（买入时写入的指标与入场计划 JSON）/
    ``decision_id`` / ``mode``，供决策代理在卖出前回看入场止损止盈。

    Args:
        account_name: 盘名。留空 = 默认盘。
        include_snapshot: snapshot 是大段入场指标 JSON；批量扫流水（非复核某笔卖出）
            时传 False 可大幅省 token。默认 True。
    """
    acc = await _read_account(account_name)
    if acc is None or acc.id is None:
        return account_scope.not_opened_message(name=account_name)
    rows = await db.PaperTradeRepo.list_by_account(
        acc.id,
        limit=limit,
        stock_code=stock_code or None,
    )
    items: list[_TradeItem] = []
    for t in rows:
        decided_at: _dt.datetime | None = t.decided_at
        executed_at: _dt.datetime | None = t.executed_at
        items.append(
            {
                "id": t.id,
                "stock_code": t.stock_code,
                "stock_name": t.stock_name,
                "side": t.side,
                "price": t.price,
                "qty": t.qty,
                "amount": t.amount,
                "fee": t.fee,
                "realized_pnl": t.realized_pnl,
                "reason": t.reason,
                # 入场计划 / 指标快照：卖出复核时用（buy 时写入的 snapshot / decision_id）；
                # include_snapshot=False 时置空省 token（批量扫流水场景）
                "snapshot": (t.snapshot or "") if include_snapshot else "",
                "decision_id": t.decision_id,
                "mode": t.mode,
                "decided_at": decided_at.isoformat() if decided_at else None,
                "executed_at": executed_at.isoformat() if executed_at else None,
            }
        )
    return json.dumps(items, ensure_ascii=False)


@ai_tools(
    covers=["查询模拟盘决策日志：买卖持有理由/评分/风控"],
    category="common",
    capability_domain="AI模拟盘",
    context_tags=_PAPERTRADE_CTX_TAGS,
)
async def papertrade_decision_list(
    ctx: RunContext[ToolContext],
    account_name: str = "",
    stock_code: str = "",
    limit: int = 20,
    include_indicators: bool = True,
) -> str:
    """查询 AI 模拟盘的**决策日志**（buy/sell/hold 的理由 + 评分 + 指标 + 风控拦截）。

    ⚠️ 问「你最近做了什么决策 / 为什么买/卖/持有 XX / 上一轮怎么想的 / 为什么没动手」
    时走这个。模拟盘的决策推理**不会在群里主动播报**（只有真成交才由系统自动推一行
    冒泡），但每一条决策（含 hold）都落在 SQLModel 决策日志里，可随时查。与
    ``papertrade_trade_list`` 互补：trade_list 是"成交了什么"，decision_list 是"为什么
    这样决策（含没成交的 hold 理由）"。模拟盘是命名账户，任意群可查。

    Args:
        account_name: 盘名。留空 = 默认盘。
        stock_code: 只看某只票的决策（留空看全部）
        limit: 返回最近多少条（默认 20，按时间倒序）
        include_indicators: indicators 是大段指标 JSON；只扫决策脉络（不复盘单条指标）
            时传 False 省 token。默认 True。

    返回 [{id, action, stock_code, stock_name, score, reason, blocked_by, trade_id,
    indicators, decided_at}, ...]。
    """
    acc = await _read_account(account_name)
    if acc is None or acc.id is None:
        return account_scope.not_opened_message(name=account_name)
    rows = await db.PaperDecisionRepo.list_recent(
        acc.id,
        limit=limit,
        stock_code=stock_code or None,
    )
    if not rows:
        suffix: str = f"（{stock_code}）" if stock_code else ""
        return f"ℹ️ 模拟盘「{acc.name}」暂无决策记录{suffix}。"
    items: list[dict[str, Any]] = []
    for d in rows:
        created_at: _dt.datetime | None = d.created_at
        items.append(
            {
                "id": d.id,
                "action": d.action,
                "stock_code": d.stock_code,
                "stock_name": d.stock_name,
                "score": d.score,
                "reason": d.reason,
                "blocked_by": d.blocked_by,
                "trade_id": d.trade_id,
                # include_indicators=False 时置空省 token（只扫决策脉络场景）
                "indicators": d.indicators if include_indicators else "",
                "decided_at": created_at.isoformat() if created_at else None,
            }
        )
    return json.dumps(items, ensure_ascii=False)


@ai_tools(covers=["查询模拟盘群友关注列表"], category="common", capability_domain="AI模拟盘")
async def papertrade_watchlist_list(
    ctx: RunContext[ToolContext],
    account_name: str = "",
) -> str:
    """查询某个盘的群友关注列表（公开）。

    关注表挂在**盘**上而不是群上：候选池的保护集按盘算，挂在群上会让两个盘
    互相污染对方的"永不淘汰"集合。

    Args:
        account_name: 盘名。留空 = 默认盘。
    """
    acc = await _read_account(account_name)
    if acc is None or acc.id is None:
        return account_scope.not_opened_message(name=account_name)
    rows = await db.PaperWatchlistRepo.list_by_account(acc.id)
    items: list[_WatchlistItem] = []
    for w in rows:
        created_at: _dt.datetime | None = w.created_at
        items.append(
            {
                "stock_code": w.stock_code,
                "stock_name": w.stock_name,
                "user_id": w.user_id,
                "note": w.note,
                "created_at": created_at.isoformat() if created_at else None,
            }
        )
    return json.dumps(items, ensure_ascii=False)


@ai_tools(covers=["查询模拟盘内部候选池标的与优先级"], category="common", capability_domain="AI模拟盘")
async def papertrade_agent_pool_list(
    ctx: RunContext[ToolContext],
    account_name: str = "",
) -> str:
    """查询内部候选池（agent_pool）当前内容（公开只读）。

    返回 [{stock_code, stock_name, reason, priority, expires_at}, ...]。
    决策代理在每轮开头调此工具候选池充盈度，不足时调 papertrade_candidate_refresh
    增量补充；避免永远只看持仓股、不再找新标的的"锚定陷阱"。

    Args:
        account_name: 盘名。留空 = 默认盘。
    """
    acc = await _read_account(account_name)
    if acc is None or acc.id is None:
        return account_scope.not_opened_message(name=account_name)
    rows = await db.PaperAgentPoolRepo.list_by_account(acc.id)
    items: list[dict[str, Any]] = []
    for r in rows:
        expires_at: _dt.datetime | None = r.expires_at
        items.append(
            {
                "stock_code": r.stock_code,
                "stock_name": r.stock_name,
                "reason": r.reason,
                "priority": r.priority,
                "expires_at": expires_at.isoformat() if expires_at else None,
            }
        )
    return json.dumps(items, ensure_ascii=False)


# ============================================================
# 2) 能力代理私有工具（4 个，visible_when 限定）
# ============================================================


@ai_tools(
    covers=["写入模拟盘决策日志一条记录"],
    category="default",
    capability_domain="AI模拟盘",
    visible_when=_visible_to_papertrade_agent,
)
async def papertrade_decision_insert(
    ctx: RunContext[ToolContext],
    action: str,
    stock_code: str = "",
    stock_name: str = "",
    score: float = 0.0,
    reason: str = "",
    indicators: str = "",
    trade_id: int = 0,
    blocked_by: str = "",
) -> str:
    """写入模拟盘决策日志一条记录（仅 papertrade_*_agent 调用）。

    字段使用规约（**违反规约会导致群播报糊成一坨**）：

      - ``reason``  —— **纯决策理由**，一段中文，30~120 字为宜。
                       **严禁**塞：账户现金 / 持仓列表 / K 线 / 技术指标 JSON /
                       任何 markdown 标题符号 / emoji / 行情数据。
                       这些由 ``indicators`` 字段承载，或播报时由框架自 DB 读出。

                       ✅ 示例：'MA5<MA20 多头排列，但 ROE 同比下滑 3.2 pct 且估值偏高，主动持币'
                       ❌ 反例：'账户现金 ¥1,000,000\\n📈 当前持仓：无\\n理由：技术面...'

      - ``indicators`` —— JSON 字典字符串。技术/财务快照 + **入场计划**（buy 必写）：
                       建议键：
                         ``plan_entry`` 入场价、``plan_stop_pct`` 止损幅度（负小数，
                         如 -0.08）、``plan_stop_price`` 止损价、``plan_take_pct`` /
                         ``plan_take_price`` 止盈（若有）、``plan_thesis`` 一句话逻辑。
                       其余可拼 stock_indicators / stock_financials 摘要。
                       非法 JSON 会降级为空；**不要**把大段中文塞进 reason 冒充计划。
                       **buy 硬门**：必须含可解析 ``plan_stop_pct``(<0) 或
                       ``plan_stop_price``(>0)；多因子盘还须同时含止盈计划
                       ``plan_take_price``(>0) 或 ``plan_take_pct``(>0)，否则拒绝落库。
                       **buy 宏观硬门（多因子盘）**：还必须含 ``macro_regime``
                       （进攻/中性/防御）与 ``macro_note``（≥8 字依据）；宏观事件表有
                       severity≥4 的 risk_off 进行中事件时不得标进攻。
                       reason 开头建议写「宏观:{档位}|{相}|{依据}」。

      - ``score``    —— -1.0 ~ +1.0；buy → +，sell → -，hold → 0。

      - ``blocked_by`` —— 风控拦截原因；hold 不带风控时传 ''。
    """
    acc, note = await _write_account()
    if acc is None or acc.id is None:
        return note or "⚠️ 无法确定要写入的模拟盘。"
    denied: str = await _deny_write(acc)
    if denied:
        return denied

    action_lc: str = (action or "").lower().strip()

    # reason 归一化保留完整推理，下游推群播报由 proactive._clean_reason 截断
    norm_reason: str = "".join(ch if ch.isprintable() else " " for ch in (reason or "")).strip()

    # indicators：合法 JSON 对象；buy 时强制止损计划字段
    ind_obj: dict[str, Any] = _plan_dict_from_json(indicators)
    indicators = json.dumps(ind_obj, ensure_ascii=False) if ind_obj else ""

    if action_lc in ("buy", "sell") and (stock_code or "").strip():
        gate_msg: str = await _gate_entry(
            acc,
            stock_code=stock_code,
            indicators=ind_obj,
            score=score,
            source="decision",
            side=action_lc,
        )
        if gate_msg:
            return gate_msg

    d = await db.PaperDecisionRepo.append(
        acc.id,
        action=action,
        stock_code=stock_code or None,
        stock_name=stock_name or None,
        score=score,
        reason=norm_reason,
        indicators=indicators,
        trade_id=trade_id if trade_id > 0 else None,
        blocked_by=blocked_by,
    )

    # 决策 → 候选池 反馈闭环：sell 从池移除、buy 促成保留（hold 不动）
    if stock_code and action_lc in ("buy", "sell"):
        try:
            from .candidate_pool import post_decision_pool_update

            await post_decision_pool_update(
                acc.id,
                [
                    {
                        "action": action_lc,
                        "code": stock_code,
                        "name": stock_name,
                        "secid": "",
                        "score": score,
                    }
                ],
            )
        except Exception as e:
            _gslogger.debug(f"[SayuStock][PaperTrade] decision→pool 反馈失败: {e}")

    return f"ok decision_id={d.id}"


@ai_tools(
    covers=["写入模拟盘交易流水并维护账户现金"],
    category="default",
    capability_domain="AI模拟盘",
    visible_when=_visible_to_papertrade_agent,
)
async def papertrade_trade_insert(
    ctx: RunContext[ToolContext],
    stock_code: str,
    stock_name: str,
    secid: str,
    side: str,
    price: float,
    qty: int,
    amount: float,
    fee: float,
    realized_pnl: float = 0.0,
    reason: str = "",
    snapshot: str = "",
    indicators: str = "",
    decision_id: int = 0,
    mode: str = "balanced",
) -> str:
    """写入模拟盘交易流水一条记录（仅 papertrade_*_agent 调用）。

    **同一 session 原子地**：写流水 + 改现金 + 按成交改持仓。失败整笔回滚。
    **不要**再调 ``PaperAccountRepo.update_cash``，也**不必**再调
    ``papertrade_position_upsert`` 改股数（并行 upsert 会在流水被闸拒绝后
    留下无成交幽灵仓）。

    现金变化公式：
        - ``side='buy'``  → ``cash -= (amount + fee)``，principal 不动
        - ``side='sell'`` → ``cash += (amount - fee)``，
                             ``principal += realized_pnl``

    ``realized_pnl`` 只进 principal / 卖出冒泡，**不再加进现金**（否则盈亏记两遍）。
    ``side='sell'`` 时由账本按持仓均价自动计算 ``(sell_price - avg_cost) * qty - fee``，
    无需依赖调用方手算（传入值仅作兼容保留）。

    **A 股 T+1 拦截**（2026-07-01 加）：``side='sell'`` 时若该股 **今天**
    有任何买入记录，对应锁定股数即使有也不能卖。A 股 T+1 规则要求 "T 日买
    入，T+1 日开盘前不可卖"，错误信息直接返回给 LLM 让它调整决策（改 hold
    或换只老的卖）。其余 sell（昨天的买）合法。

    **实时价校验**（2026-07-06 加）：``price`` **必须**用同轮
    ``papertrade_match_order`` 返回的实时成交价。本工具会再拉一次实时行情
    对照：偏差 > 3% 时拒绝落库（说明传入的是入池旧价/隔夜价），返回错误
    让 LLM 重新走 match_order。行情不可达时放行（match_order 已把过关）。

    **buy 入场计划硬门**：``side='buy'`` 时 ``snapshot``（或 ``indicators``）JSON
    必须含可解析 ``plan_stop_pct``(<0) 或 ``plan_stop_price``(>0)（接受 ``stop_pct`` /
    ``stop_price`` 别名）；多因子盘还必须含止盈 ``plan_take_price``(>0) 或
    ``plan_take_pct``(>0)（只写百分比会自动按成交均价折算成 ``plan_take_price`` 落库）。

    **buy 宏观硬门（多因子盘）**：同一 JSON 顶层还必须带 ``macro_regime``
    （进攻 / 中性 / 防御）与 ``macro_note``（≥8 字宏观依据）；宏观事件表里有
    severity≥4 的 risk_off 进行中事件时不得标进攻。与 decision_insert 写同一份 JSON 即可。

    **持仓随成交原子写入**：成功后无需再调 ``papertrade_position_upsert`` 改股数。
    """
    # 交易执行统一走 TradeExecutor 抽象层（实时价偏差校验 / A 股 T+1 / 写流水
    # + 现金 + 持仓都在同一 session）；本工具只透传 + 成交后播报。
    from .trade_executor import get_executor

    acc, note = await _write_account()
    if acc is None or acc.id is None:
        return note or "⚠️ 无法确定要写入的模拟盘。"
    denied: str = await _deny_write(acc)
    if denied:
        return denied

    side_lc: str = (side or "").lower().strip()
    snap_obj: dict[str, Any] = _plan_dict_from_json(indicators, snapshot)
    if side_lc in ("buy", "sell"):
        gate_msg: str = await _gate_entry(
            acc,
            stock_code=stock_code,
            indicators=snap_obj,
            score=0.0,
            source="trade",
            side=side_lc,
        )
        if gate_msg:
            return gate_msg

    snap_json: str = json.dumps(snap_obj, ensure_ascii=False) if snap_obj else (snapshot or "")
    result = await get_executor().record_trade(
        account_id=acc.id,
        stock_code=stock_code,
        stock_name=stock_name,
        secid=secid,
        side=side,
        price=price,
        qty=qty,
        amount=amount,
        fee=fee,
        realized_pnl=realized_pnl,
        reason=reason,
        snapshot=snap_json,
        decision_id=decision_id,
        mode=mode,
    )
    # 成交成功 → 系统确定性向该盘订阅的所有群推一行成交冒泡（不依赖 agent 最终输出）。
    if result.ok:
        await broadcast.broadcast_fill(
            acc,
            side=side,
            stock_code=stock_code,
            stock_name=stock_name,
            qty=qty,
            price=price,
            realized_pnl=result.realized_pnl,
            reason=reason,
        )
    return result.message


@ai_tools(
    covers=["写入或删除模拟盘持仓记录"],
    category="default",
    capability_domain="AI模拟盘",
    visible_when=_visible_to_papertrade_agent,
)
async def papertrade_position_upsert(
    ctx: RunContext[ToolContext],
    stock_code: str,
    stock_name: str,
    secid: str,
    qty: int,
    avg_cost: float,
    last_quote_price: float = 0.0,
) -> str:
    """刷新已有持仓的报价（仅 papertrade_*_agent 调用）。

    **本工具不能建仓、不能改股数、不能清仓**。持仓股数由
    ``papertrade_trade_insert`` 在成交时原子写入。传入的 ``qty`` /
    ``avg_cost`` 会被忽略，避免「流水被闸拒绝但持仓已写上」的幽灵仓。

    无对应持仓时直接拒绝。只允许给已有持仓写 ``last_quote_price``。
    """
    from .trade_executor import get_executor

    acc, note = await _write_account()
    if acc is None or acc.id is None:
        return note or "⚠️ 无法确定要写入的模拟盘。"
    denied: str = await _deny_write(acc)
    if denied:
        return denied
    existing = await db.PaperPositionRepo.get(acc.id, stock_code)
    if existing is None:
        return (
            "⚠️ 禁止无流水建仓：持仓由 papertrade_trade_insert 在成交时原子写入。"
            "请先 match_order → trade_insert；本工具只给已有持仓刷新报价。"
        )
    pos_id: int = await get_executor().update_position(
        account_id=acc.id,
        stock_code=stock_code,
        stock_name=stock_name or existing.stock_name,
        secid=secid or existing.secid,
        qty=existing.qty,
        avg_cost=existing.avg_cost,
        last_quote_price=last_quote_price,
    )
    ignored: str = ""
    if qty != existing.qty:
        ignored = f"；已忽略传入 qty={qty}（股数={existing.qty} 由流水维护）"
    return f"ok pos_id={pos_id} qty={existing.qty}{ignored}"


_PLAN_REVISION_TYPES: frozenset[str] = frozenset({"backfill", "trail_stop", "macro_tighten", "take_adjust"})
_PLAN_REASON_MIN_LEN: int = 15
_PLAN_COOLDOWN_HOURS: float = 20.0
_PLAN_MIN_STEP_PCT: float = 0.02
_PLAN_NEAR_TAKE_LOCK_PCT: float = 0.02
_PLAN_MAX_TAKE_RAISE_PCT: float = 0.20


def _same_day_or_within_cooldown(last_touch: _dt.datetime, now: _dt.datetime) -> tuple[bool, float]:
    """判断是否与上次建仓/修订在同一自然日或未满冷却小时数。"""
    lt = last_touch.replace(tzinfo=None) if last_touch.tzinfo is not None else last_touch
    nw = now.replace(tzinfo=None) if now.tzinfo is not None else now
    elapsed_h = (nw - lt).total_seconds() / 3600.0
    if nw.date() == lt.date() or elapsed_h < _PLAN_COOLDOWN_HOURS:
        return True, max(0.0, elapsed_h)
    return False, elapsed_h


def _validate_plan_update(
    pos: SayuPaperPosition,
    *,
    mode: str,
    current_price: float,
    revision_type: str,
    reason: str,
    plan_stop_price: float = 0.0,
    plan_stop_pct: float = 0.0,
    plan_take_price: float = 0.0,
    plan_thesis: str = "",
    now: _dt.datetime | None = None,
) -> tuple[str, dict[str, object]]:
    """校验持仓止损/止盈计划修订硬闸；返回 ``(拒绝理由或空串, 归一后的更新载荷)``。"""
    rev = (revision_type or "").strip().lower()
    if rev not in _PLAN_REVISION_TYPES:
        allowed = " / ".join(sorted(_PLAN_REVISION_TYPES))
        return f"⚠️ revision_type 非法（{revision_type!r}），只能是 {allowed} 之一；已拒绝修订。", {}

    clean_reason = "".join(ch if ch.isprintable() else " " for ch in (reason or "")).strip()
    if len(clean_reason) < _PLAN_REASON_MIN_LEN:
        return (
            f"⚠️ reason 过短（需 ≥{_PLAN_REASON_MIN_LEN} 字，须写明原计划 → 新证据 → 修订原因）；已拒绝修订。",
            {},
        )

    if plan_stop_price < 0 or plan_take_price < 0:
        return "⚠️ plan_stop_price / plan_take_price 不能为负数；已拒绝修订。", {}

    want_stop_pct: float | None = None
    if plan_stop_pct != 0:
        want_stop_pct = normalize_stop_pct(plan_stop_pct)
        if want_stop_pct is None:
            return "⚠️ plan_stop_pct 必须是负小数（如 -0.06）；已拒绝修订。", {}

    avg_cost = float(pos.avg_cost or 0.0)
    want_stop_price: float | None = round(float(plan_stop_price), 4) if plan_stop_price > 0 else None
    if want_stop_price is None and want_stop_pct is not None and avg_cost > 0:
        want_stop_price = round(avg_cost * (1.0 + want_stop_pct), 4)
    elif want_stop_price is not None and want_stop_pct is None and avg_cost > 0:
        # 仅低于成本时反推负止损幅度；保本/盈利保护止损留空 pct，不污染负小数语义
        if want_stop_price < avg_cost:
            want_stop_pct = round((want_stop_price - avg_cost) / avg_cost, 4)

    want_take_price: float | None = round(float(plan_take_price), 4) if plan_take_price > 0 else None
    want_thesis: str | None = plan_thesis.strip() or None

    rules = MODE_RULES[mode if mode in MODE_RULES else "balanced"]
    mode_stop_pct = float(rules["stop_loss"])
    mode_hard_stop = round(avg_cost * (1.0 + mode_stop_pct), 4) if avg_cost > 0 else 0.0

    old_stop_pct = normalize_stop_pct(pos.plan_stop_pct)
    old_stop: float | None = (
        round(float(pos.plan_stop_price), 4)
        if pos.plan_stop_price is not None and pos.plan_stop_price > 0
        else (round(avg_cost * (1.0 + old_stop_pct), 4) if old_stop_pct is not None and avg_cost > 0 else None)
    )
    old_take: float | None = (
        round(float(pos.plan_take_price), 4) if pos.plan_take_price is not None and pos.plan_take_price > 0 else None
    )
    old_thesis: str | None = (pos.plan_thesis or "").strip() or None

    # 重传与现有计划完全相同的字段视为未变更（no-op），避免误判为放宽或微调
    if want_stop_price is not None and old_stop is not None and abs(want_stop_price - old_stop) < 1e-4:
        want_stop_price = None
        want_stop_pct = None
    if want_take_price is not None and old_take is not None and abs(want_take_price - old_take) < 1e-4:
        want_take_price = None
    if want_thesis is not None and old_thesis is not None and want_thesis == old_thesis:
        want_thesis = None

    if want_stop_price is None and want_take_price is None and want_thesis is None:
        return "⚠️ 未提供任何有实质变更的止损/止盈/逻辑字段（未变更字段可留空）；无需修订。", {}

    now_dt = now or _dt.datetime.now()

    if rev == "backfill":
        if want_stop_price is not None and old_stop is not None:
            return (
                f"⚠️ {pos.stock_code} 已有止损计划（{old_stop:.2f}），不能用 backfill 覆盖；"
                "如需上移保护请改用 trail_stop 或 macro_tighten。",
                {},
            )
        if want_take_price is not None and old_take is not None:
            return (
                f"⚠️ {pos.stock_code} 已有止盈计划（{old_take:.2f}），不能用 backfill 覆盖；"
                "如需调整请改用 take_adjust 或 macro_tighten。",
                {},
            )
        if want_stop_price is None and want_take_price is None and old_thesis is not None:
            return f"⚠️ {pos.stock_code} 已有计划逻辑，backfill 仅用于补齐缺失字段。", {}
    else:
        last_touch = pos.plan_updated_at or pos.opened_at
        if last_touch is not None:
            blocked, elapsed_h = _same_day_or_within_cooldown(last_touch, now_dt)
            if blocked:
                return (
                    f"⚠️ 计划修订冷却中：{pos.stock_code} 距上次建仓/修订仅 {elapsed_h:.1f} 小时"
                    f"（同交易日内或不足 {_PLAN_COOLDOWN_HOURS:.0f} 小时禁止重复改计划）；"
                    "请按现行计划执行或改 hold。",
                    {},
                )
        if rev == "trail_stop" and want_stop_price is None:
            return "⚠️ trail_stop 必须提供上移后的 plan_stop_price（或 plan_stop_pct）。", {}
        if rev == "take_adjust" and want_take_price is None:
            return "⚠️ take_adjust 必须提供新的 plan_take_price。", {}
        if rev == "macro_tighten" and want_stop_price is None and want_take_price is None:
            return "⚠️ macro_tighten 必须上移止损或下调止盈，不能只改 plan_thesis。", {}

    if want_stop_price is not None:
        if mode_hard_stop > 0 and want_stop_price < mode_hard_stop - 1e-4:
            return (
                f"⚠️ 新止损价 {want_stop_price:.2f} 低于模式硬底线 {mode_hard_stop:.2f}"
                f"（{mode} {mode_stop_pct:.0%}）；已拒绝修订。",
                {},
            )
        if current_price > 0 and want_stop_price >= current_price:
            return (
                f"⚠️ 新止损价 {want_stop_price:.2f} ≥ 当前现价 {current_price:.2f}："
                "现价已低于该防守位，请直接走卖出流程而非修改计划。",
                {},
            )
        if rev != "backfill":
            base_stop = old_stop if old_stop is not None else mode_hard_stop
            if base_stop > 0 and want_stop_price <= base_stop:
                return (
                    f"⚠️ 严禁放宽止损：新止损 {want_stop_price:.2f} ≤ 原有效止损 {base_stop:.2f}；"
                    "止损只能单向上移收紧，已拒绝修订。",
                    {},
                )
            if old_stop is not None and old_stop > 0:
                step = abs(want_stop_price - old_stop) / old_stop
                if step < _PLAN_MIN_STEP_PCT:
                    return (
                        f"⚠️ 止损变动过小（{old_stop:.2f} → {want_stop_price:.2f}，"
                        f"仅 {step:.2%} < {_PLAN_MIN_STEP_PCT:.0%} 台阶门槛）；拒绝高频微调。",
                        {},
                    )

    if want_take_price is not None:
        if current_price > 0 and want_take_price <= current_price:
            return (
                f"⚠️ 新止盈价 {want_take_price:.2f} ≤ 当前现价 {current_price:.2f}："
                "现价已达到目标位，请直接走卖出止盈流程而非下调计划。",
                {},
            )
        if rev != "backfill" and old_take is not None and old_take > 0:
            step = abs(want_take_price - old_take) / old_take
            if step < _PLAN_MIN_STEP_PCT:
                return (
                    f"⚠️ 止盈变动过小（{old_take:.2f} → {want_take_price:.2f}，"
                    f"仅 {step:.2%} < {_PLAN_MIN_STEP_PCT:.0%} 台阶门槛）；拒绝高频微调。",
                    {},
                )
            if want_take_price > old_take:
                if rev in ("macro_tighten", "trail_stop"):
                    return (
                        f"⚠️ {rev} 只允许收紧风控，不得上调止盈价"
                        f"（{old_take:.2f} → {want_take_price:.2f}）；已拒绝修订。",
                        {},
                    )
                if current_price > 0 and (old_take - current_price) / old_take < _PLAN_NEAR_TAKE_LOCK_PCT:
                    return (
                        f"⚠️ 现价 {current_price:.2f} 距原止盈 {old_take:.2f} 已不足 "
                        f"{_PLAN_NEAR_TAKE_LOCK_PCT:.0%}，禁止临门抬高止盈逃避落袋；请按原计划执行。",
                        {},
                    )
                raise_pct = (want_take_price - old_take) / old_take
                if raise_pct > _PLAN_MAX_TAKE_RAISE_PCT:
                    return (
                        f"⚠️ 单次上调止盈幅度 {raise_pct:.1%} 超过上限 "
                        f"{_PLAN_MAX_TAKE_RAISE_PCT:.0%}（{old_take:.2f} → {want_take_price:.2f}）；已拒绝修订。",
                        {},
                    )

    eff_stop = want_stop_price if want_stop_price is not None else old_stop
    eff_take = want_take_price if want_take_price is not None else old_take
    if eff_stop is not None and eff_take is not None and eff_take <= eff_stop:
        return f"⚠️ 止盈价 {eff_take:.2f} 必须高于止损价 {eff_stop:.2f}；已拒绝修订。", {}

    clear_stop_pct = bool(
        want_stop_price is not None and want_stop_pct is None and avg_cost > 0 and want_stop_price >= avg_cost
    )
    new_stop_pct: float | None = (
        None if clear_stop_pct else (want_stop_pct if want_stop_pct is not None else old_stop_pct)
    )

    payload: dict[str, object] = {
        "revision_type": rev,
        "reason": clean_reason,
        "plan_stop_price": want_stop_price,
        "plan_stop_pct": want_stop_pct,
        "clear_stop_pct": clear_stop_pct,
        "plan_take_price": want_take_price,
        "plan_thesis": want_thesis,
        "increment_rev": rev != "backfill",
        "old": {
            "plan_stop_price": old_stop,
            "plan_stop_pct": old_stop_pct,
            "plan_take_price": old_take,
            "plan_thesis": old_thesis,
        },
        "new": {
            "plan_stop_price": eff_stop,
            "plan_stop_pct": new_stop_pct,
            "plan_take_price": eff_take,
            "plan_thesis": want_thesis if want_thesis is not None else old_thesis,
        },
    }
    return "", payload


@ai_tools(
    covers=["补齐或低频修订已有持仓的止损止盈计划（不改股数）"],
    category="default",
    capability_domain="AI模拟盘",
    visible_when=_visible_to_papertrade_agent,
)
async def papertrade_position_plan_update(
    ctx: RunContext[ToolContext],
    stock_code: str,
    revision_type: str,
    reason: str,
    plan_stop_price: float = 0.0,
    plan_stop_pct: float = 0.0,
    plan_take_price: float = 0.0,
    plan_thesis: str = "",
) -> str:
    """补齐老仓缺失计划，或极低频修订已有持仓的止损/止盈计划（仅 papertrade_*_agent 调用）。

    **严禁用于高频动态改点位**：绝大多数心跳（>95%）都不应调用本工具。仅在以下场景使用：
      - ``revision_type="backfill"``：老持仓缺失 ``plan_stop_price`` 或 ``plan_take_price``
        时的首次补齐（豁免冷却期，但不能覆盖已有计划）。
      - ``revision_type="trail_stop"``：大幅浮盈（如 ≥+8%）后单向上移追踪/保本止损锁利。
      - ``revision_type="macro_tighten"``：宏观降档或重大 risk_off 事件时收紧止损/下调止盈。
      - ``revision_type="take_adjust"``：有效突破原结构且有新催化时调整止盈目标。

    代码硬闸（违规直接拒写）：
      1. 止损只许上移收紧、绝不放宽，且不低于模式硬底线、不高于当前市价；
      2. 非 backfill 受跨日冷却（同交易日内或不足 20 小时拒绝重复修改）；
      3. 已有数值单次改动幅度须 ≥2%，拒绝微小抖动；
      4. 现价距原止盈不足 2% 时禁止临时抬高止盈，单次上调上限 +20%；
      5. 本工具不改持仓股数/现金，并自动向决策日志写入 old → new 审计记录。
    """
    acc, note = await _write_account()
    if acc is None or acc.id is None:
        return note or "⚠️ 无法确定要写入的模拟盘。"
    denied: str = await _deny_write(acc)
    if denied:
        return denied

    pos = await db.PaperPositionRepo.get(acc.id, stock_code)
    if pos is None or pos.qty <= 0:
        return f"⚠️ 模拟盘「{acc.name}」当前未持有 {stock_code}，无法修订持仓计划。"

    live_price: float = 0.0
    if pos.secid:
        try:
            q = await quote_service.get_quote(pos.secid)
            if q is not None and q > 0:
                live_price = float(q)
        except Exception as e:
            _gslogger.debug(f"[SayuStock][PaperTrade] plan_update quote failed {stock_code}: {e}")
    if live_price <= 0:
        live_price = float(pos.last_quote_price or pos.avg_cost or 0.0)

    now = _dt.datetime.now()
    err, payload = _validate_plan_update(
        pos,
        mode=acc.mode or "balanced",
        current_price=live_price,
        revision_type=revision_type,
        reason=reason,
        plan_stop_price=plan_stop_price,
        plan_stop_pct=plan_stop_pct,
        plan_take_price=plan_take_price,
        plan_thesis=plan_thesis,
        now=now,
    )
    if err:
        return err

    rev_tag = str(payload["revision_type"])
    clean_reason = str(payload["reason"])
    audit_reason = f"[计划修订:{rev_tag}] {clean_reason}"
    audit_ind = json.dumps(
        {
            "plan_revision": {
                "type": rev_tag,
                "current_price": round(live_price, 4),
                "old": payload["old"],
                "new": payload["new"],
            }
        },
        ensure_ascii=False,
    )
    sp_val = payload["plan_stop_price"]
    spct_val = payload["plan_stop_pct"]
    tp_val = payload["plan_take_price"]
    th_val = payload["plan_thesis"]

    updated, decision_id = await db.PaperPositionRepo.update_plan(
        acc.id,
        pos.stock_code,
        plan_stop_price=float(sp_val) if isinstance(sp_val, (int, float)) else None,
        plan_stop_pct=float(spct_val) if isinstance(spct_val, (int, float)) else None,
        clear_stop_pct=bool(payload["clear_stop_pct"]),
        plan_take_price=float(tp_val) if isinstance(tp_val, (int, float)) else None,
        plan_thesis=str(th_val) if isinstance(th_val, str) else None,
        updated_at=now,
        increment_rev=bool(payload["increment_rev"]),
        audit_reason=audit_reason,
        audit_indicators=audit_ind,
    )
    if updated is None:
        return f"⚠️ {stock_code} 持仓已不存在，修订未落库。"
    return (
        f"ok plan_updated {updated.stock_code} ({rev_tag}) "
        f"stop={updated.plan_stop_price} stop_pct={updated.plan_stop_pct} "
        f"take={updated.plan_take_price} rev_count={updated.plan_rev_count} "
        f"audit_decision_id={decision_id}"
    )


@ai_tools(
    covers=["查询并刷新模拟盘内部候选池（轮换旧标的）"],
    category="default",
    capability_domain="AI模拟盘",
    visible_when=_visible_to_papertrade_agent,
)
async def papertrade_candidate_refresh(
    ctx: RunContext[ToolContext],
    target_size: int = 0,
    rotate_out: int = 0,
    batch_size: int = 0,
    macro_regime: str = "",
) -> str:
    """刷新当前模拟盘候选池（agent_pool）：淘汰旧标的 + 宽拉去 ST 补新鲜标的，防锚定死循环。

    仅 papertrade_*_agent 可见。由模拟盘决策代理在同一轮决策内按需调用（建议先审持仓与
    宏观定档，再传 ``macro_regime`` 刷新候选池）：

      1. 清理已过期候选（物理删除）。
      2. **淘汰**：优先淘汰已被本盘连续低分 hold 否决或刚卖出的 auto 候选，再按最旧补足
         ``rotate_out`` 只，并写入本盘短期淘汰冷却（严格按 ``account_id`` 隔离），防止
         刚淘汰的票立刻被榜首原样加回。
      3. **补蓝筹底仓**：按本盘策略补足 ``BASE_KEEP`` 只蓝筹，优先避开冷却集，不足时放宽
         冷却兜底不空池。
      4. **宽拉多源动量 + 硬红线质检**：行业 / 概念 / 热股 / 涨幅 / 跌幅 / 成交额 / 高 ROE
         / 快讯宽页拉取并按 ``macro_regime`` 比例调节已启用源权重（禁用源 0.0 永不打开）；
         统一剔除 ST / *ST / 退市 / 停牌 / 涨停过热 / 跌停封板，并写入证券名称。
      5. **两层防空池填充**：优先填入未在冷却集的新鲜标的；极端行情不足目标数时仅放宽
         软冷却（绝不放宽 ST / 停牌 / 涨跌停硬红线）。

    Args:
        target_size: 轮换后候选池目标只数（0=用默认 ``POOL_TARGET_SIZE``，约 16）。
        rotate_out: 本轮强制淘汰几只 auto 候选（0=用默认 ``ROTATE_OUT_PER_REFRESH``）。
        batch_size: 兼容旧调用；>0 时额外限制本轮动量补入上限。
        macro_regime: 可选宏观档位（进攻 / 中性 / 防御），按档位微调已启用候选源权重。

    Returns:
        JSON：{"account_name", "strategy_id", "macro_regime", "expired", "evicted",
        "base_added", "added", "sources", "pool_size_before", "pool_size_after"}
    """
    from datetime import timedelta

    from .candidate_pool import (
        BASE_KEEP,
        BLUECHIP_BASE,
        POOL_TARGET_SIZE,
        AUTO_EXPIRE_HOURS,
        BASE_EXPIRE_HOURS,
        SOLD_COOLDOWN_HOURS,
        REJECT_HOLD_MAX_SCORE,
        REJECT_HOLD_MIN_COUNT,
        ROTATE_OUT_PER_REFRESH,
        REJECT_HOLD_COOLDOWN_HOURS,
        derive_secid,
        _from_position,
        _from_watchlist,
        pick_base_slice,
        record_evictions,
        _from_quality_roe,
        screen_candidates,
        _from_hotmap_top_n,
        _from_amount_leaders,
        _from_market_gainers,
        is_risk_warning_name,
        _from_market_laggards,
        _from_sector_top_picks,
        _from_concept_top_picks,
        interleave_source_pairs,
        active_eviction_cooldown,
        _from_news_extract_tickers,
        adjust_source_weights_for_regime,
    )

    acc, note = await _write_account()
    if acc is None or acc.id is None:
        return note or "⚠️ 无法确定要轮换候选池的模拟盘。"
    denied: str = await _deny_write(acc)
    if denied:
        return denied
    account_id: int = acc.id

    # ── 生效点 2：策略的候选池偏好 ──
    strategy, strategy_params = _strategy_of(acc)
    pref = strategy.pool_preference(strategy_params)

    tgt: int = target_size if target_size > 0 else (pref.target_size or POOL_TARGET_SIZE)
    tgt = max(5, min(tgt, 50))
    rot: int = rotate_out if rotate_out > 0 else (pref.rotate_out or ROTATE_OUT_PER_REFRESH)
    rot = max(0, min(rot, tgt))
    now = _dt.datetime.now()

    # ── 0) 清过期（物理删除，腾出轮换空间） ──
    expired: int = 0
    try:
        expired = await db.PaperAgentPoolRepo.cleanup_expired_for(account_id)
    except Exception as e:
        _gslogger.debug(f"[SayuStock][PaperTrade] candidate_refresh 清过期失败: {e}")

    # ── 保护集：本盘持仓 + 群友关注（永不淘汰） ──
    protected: Set[str] = set()
    try:
        protected.update(await _from_position(account_id))
    except Exception as e:
        _gslogger.debug(f"[SayuStock][PaperTrade] candidate_refresh position 保护集失败: {e}")
    try:
        protected.update(await _from_watchlist(account_id))
    except Exception as e:
        _gslogger.debug(f"[SayuStock][PaperTrade] candidate_refresh watchlist 保护集失败: {e}")

    # ── 本盘冷却集（严格按 account_id 隔离：刚卖出 + 连续低分 hold + 近期淘汰） ──
    recent_sold: Set[str] = set()
    try:
        recent_sold = await db.PaperTradeRepo.recent_sold_codes(
            account_id, since=now - timedelta(hours=SOLD_COOLDOWN_HOURS)
        )
    except Exception as e:
        _gslogger.debug(f"[SayuStock][PaperTrade] candidate_refresh recent_sold 失败: {e}")

    rejected_holds: Set[str] = set()
    try:
        rejected_holds = await db.PaperDecisionRepo.recent_rejected_hold_codes(
            account_id,
            since=now - timedelta(hours=REJECT_HOLD_COOLDOWN_HOURS),
            min_holds=REJECT_HOLD_MIN_COUNT,
            max_score=REJECT_HOLD_MAX_SCORE,
        )
    except Exception as e:
        _gslogger.debug(f"[SayuStock][PaperTrade] candidate_refresh rejected_holds 失败: {e}")

    entries = await db.PaperAgentPoolRepo.list_by_account(account_id)
    pool_size_before: int = len(entries)

    # ── 1) 淘汰：先清历史残留 ST 与本盘已否决/刚卖出的 auto，再按最旧补足 rot 只 ──
    autos = [e for e in entries if e.added_by == "auto_refresh" and e.stock_code not in protected]
    stale_st = [e for e in autos if is_risk_warning_name(e.stock_name)]
    stale_st_codes: Set[str] = {e.stock_code for e in stale_st}
    rest_autos = sorted(
        [e for e in autos if e.stock_code not in stale_st_codes],
        key=lambda e: (0 if (e.stock_code in rejected_holds or e.stock_code in recent_sold) else 1, e.created_at),
    )
    to_evict = stale_st + rest_autos[:rot]
    evicted: list[str] = []
    for e in to_evict:
        try:
            if await db.PaperAgentPoolRepo.remove(account_id, e.stock_code):
                evicted.append(e.stock_code)
        except Exception as ex:
            _gslogger.debug(f"[SayuStock][PaperTrade] candidate_refresh 淘汰 {e.stock_code} 失败: {ex}")

    if evicted:
        record_evictions(account_id, evicted)

    cooldown: Set[str] = set(evicted) | active_eviction_cooldown(account_id) | recent_sold | rejected_holds
    # 名额按候选池自身只数算（不再把不在池里的持仓从 target_size 里扣掉）
    pool_codes_now: Set[str] = set(await db.PaperAgentPoolRepo.list_codes(account_id))
    hard_skip: Set[str] = pool_codes_now | protected
    base_now: int = sum(1 for e in entries if e.added_by == "base" and e.stock_code not in evicted)

    # ── 2) 补蓝筹底仓到 BASE_KEEP（优先避开冷却集，不足时放宽冷却兜底） ──
    base_added: list[str] = []
    base_slots: int = max(0, min(BASE_KEEP - base_now, tgt - len(pool_codes_now)))
    if not pref.seed_bluechip:
        base_slots = 0
    if base_slots > 0:
        sampled_bluechips = pick_base_slice(len(BLUECHIP_BASE))
        ordered_bluechips = [p for p in sampled_bluechips if p[0] not in cooldown] + [
            p for p in sampled_bluechips if p[0] in cooldown
        ]
        for code, name in ordered_bluechips:
            if len(base_added) >= base_slots:
                break
            if code in hard_skip:
                continue
            secid = derive_secid(code)
            try:
                await db.PaperAgentPoolRepo.upsert(
                    account_id,
                    stock_code=code,
                    stock_name=name,
                    secid=secid,
                    reason="蓝筹底仓（大盘蓝筹/指数成分，质量地基）",
                    added_by="base",
                    priority=2,
                    expires_at=now + timedelta(hours=BASE_EXPIRE_HOURS),
                )
            except Exception as ex:
                _gslogger.debug(f"[SayuStock][PaperTrade] candidate_refresh 补底仓 {code} 失败: {ex}")
                continue
            pool_codes_now.add(code)
            hard_skip.add(code)
            base_added.append(code)

    # ── 3) 补动量标的（宽拉 + 多源交织 + 质检 + 两层防空池填充） ──
    sources: dict[str, int] = {
        "sector": 0,
        "concept": 0,
        "hotmap": 0,
        "gainer": 0,
        "laggard": 0,
        "amount": 0,
        "quality": 0,
        "news": 0,
        "deduped": 0,
        "overheated": 0,
        "st_filtered": 0,
        "suspended": 0,
        "cooldown_skipped": 0,
        "fallback_relaxed": 0,
    }
    added: list[dict[str, str]] = []
    momentum_cap: int = max(0, tgt - len(pool_codes_now))
    if batch_size > 0:
        momentum_cap = min(momentum_cap, batch_size)

    if momentum_cap > 0:
        import asyncio
        from collections.abc import Awaitable, Coroutine

        async def _safe_source(label: str, coro: Awaitable[list[str]]) -> list[tuple[str, str]]:
            try:
                codes = await coro
                return [(c, label) for c in codes]
            except Exception as ex:
                _gslogger.debug(f"[SayuStock][PaperTrade] candidate_refresh {label} 失败: {ex}")
                return []

        eff_weights = adjust_source_weights_for_regime(pref.source_weights, macro_regime)

        def _weight(label: str) -> float:
            return eff_weights[label] if label in eff_weights else 1.0

        chk = pref.filter_overheated
        planned: list[tuple[str, Coroutine[object, object, list[str]]]] = [
            ("sector", _from_sector_top_picks(top_sectors=5, per_sector=4, check_overheated=chk)),
            ("concept", _from_concept_top_picks(top_concepts=4, per_concept=4, check_overheated=chk)),
            ("hotmap", _from_hotmap_top_n(n=30, check_overheated=chk)),
            ("gainer", _from_market_gainers(n=20, check_overheated=chk)),
            ("laggard", _from_market_laggards(n=20, check_overheated=chk)),
            ("amount", _from_amount_leaders(n=30, check_overheated=chk)),
            ("quality", _from_quality_roe(n=30)),
            ("news", _from_news_extract_tickers()),
        ]
        active: list[tuple[str, Coroutine[object, object, list[str]]]] = []
        for label, coro in planned:
            if _weight(label) > 0:
                active.append((label, coro))
            else:
                coro.close()  # 未 await 的协程必须显式关闭，否则 RuntimeWarning 刷屏

        batches = await asyncio.gather(*(_safe_source(label, coro) for label, coro in active))
        raw_pairs: list[tuple[str, str]] = []
        for batch in batches:
            raw_pairs.extend(batch)

        # 去重（保留首次出现的 source），过滤非法 + 已在池/保护集
        uniq: list[tuple[str, str]] = []
        useen: Set[str] = set()
        for c, s in raw_pairs:
            if not (c and len(c) == 6 and c.isdigit()):
                continue
            if c in hard_skip:
                sources["deduped"] += 1
                continue
            if c in useen:
                continue
            useen.add(c)
            uniq.append((c, s))

        # 轮询交织后再按档位/策略权重稳定排序
        uniq = interleave_source_pairs(uniq)
        uniq.sort(key=lambda pair: -_weight(pair[1]))

        # 统一批量质检：过滤 ST/退市/停牌/涨跌停，并拿证券名称回填
        kept_list, names_map, screen_stats = await screen_candidates(
            [c for c, _ in uniq],
            check_overheated=pref.filter_overheated,
        )
        kept: Set[str] = set(kept_list)
        sources["overheated"] = screen_stats["overheated"]
        sources["st_filtered"] = screen_stats["st_filtered"]
        sources["suspended"] = screen_stats["suspended"]

        eligible: list[tuple[str, str]] = [(c, s) for c, s in uniq if c in kept]
        fresh_pairs: list[tuple[str, str]] = [(c, s) for c, s in eligible if c not in cooldown]
        relaxed_pairs: list[tuple[str, str]] = [(c, s) for c, s in eligible if c in cooldown]
        sources["cooldown_skipped"] = len(relaxed_pairs)

        _src_reason: dict[str, str] = {
            "sector": "行业板块龙头",
            "concept": "概念板块龙头",
            "hotmap": "大盘热股",
            "gainer": "沪深A涨幅榜",
            "laggard": "沪深A跌幅榜(超跌)",
            "amount": "成交额龙头",
            "quality": "高ROE财务质量",
            "news": "新闻提及",
        }

        async def _try_add(pairs: list[tuple[str, str]], *, is_fallback: bool) -> None:
            for c, s in pairs:
                if len(added) >= momentum_cap:
                    break
                if c in hard_skip:
                    continue
                secid = derive_secid(c)
                src_label = _src_reason[s] if s in _src_reason else s
                stock_name = names_map[c] if c in names_map else ""
                try:
                    await db.PaperAgentPoolRepo.upsert(
                        account_id,
                        stock_code=c,
                        stock_name=stock_name,
                        secid=secid,
                        reason=f"{src_label}扫描（已滤ST/涨跌停，priority=1）",
                        added_by="auto_refresh",
                        priority=1,
                        expires_at=now + timedelta(hours=AUTO_EXPIRE_HOURS),
                    )
                except Exception as ex:
                    _gslogger.debug(f"[SayuStock][PaperTrade] candidate_refresh 写入 {c} 失败: {ex}")
                    continue
                pool_codes_now.add(c)
                hard_skip.add(c)
                added.append({"stock_code": c, "stock_name": stock_name, "secid": secid, "source": s})
                if s in sources:
                    sources[s] += 1
                else:
                    sources[s] = 1
                if is_fallback:
                    sources["fallback_relaxed"] += 1

        await _try_add(fresh_pairs, is_fallback=False)
        if len(added) < momentum_cap and relaxed_pairs:
            await _try_add(relaxed_pairs, is_fallback=True)

    pool_after: list[str] = []
    try:
        pool_after = await db.PaperAgentPoolRepo.list_codes(account_id)
    except Exception as e:
        _gslogger.debug(f"[SayuStock][PaperTrade] candidate_refresh 读池失败: {e}")
        pool_after = list(pool_codes_now)

    return json.dumps(
        {
            "account_name": acc.name,
            "strategy_id": strategy.id,
            "macro_regime": macro_regime,
            "expired": expired,
            "evicted": evicted,
            "base_added": base_added,
            "added": added,
            "sources": sources,
            "pool_size_before": pool_size_before,
            "pool_size_after": len(pool_after),
        },
        ensure_ascii=False,
    )


@ai_tools(
    covers=["按实时行情撮合模拟盘买卖委托"],
    category="default",
    capability_domain="AI模拟盘",
    visible_when=_visible_to_papertrade_agent,
)
async def papertrade_match_order(
    ctx: RunContext[ToolContext],
    side: str,
    stock_code: str,
    qty: int,
    price: float = 0.0,
    cash_available: float = 0.0,
    position_qty: int = 0,
) -> str:
    """撮合一笔订单（A 股真实费率 + 涨跌停拦截 + 交易时段守卫）；返回 MatchResult JSON。

    **成交价规则（2026-07-06 修复）**：成交价 = **撮合此刻的实时行情价**
    （quote_service 60s 内报价），``price`` 参数只是调用方的参考价，可不传。
    之前实现按调用方传价成交，LLM 常把"股票入候选池当时的旧价"传进来，
    导致模拟盘成交价严重失真。现在：
      - 实时价可达 → 一律按实时价成交，返回的 ``price`` 即真实成交价，
        后续 ``papertrade_trade_insert`` / ``papertrade_position_upsert``
        **必须**用本工具返回的 price / amount / fee_total；
      - 实时价不可达 → ok=False 拒绝撮合（宁可不成交，不按旧价成交）。

    **交易时段守卫**：非 A 股交易日或不在 9:30-11:30 / 13:00-15:00 时段内时
    ok=False 拒绝撮合（真实市场此时也无法成交）。LLM 收到后应改 hold。

    内置涨跌停板拦截：按名义涨跌停 × 0.9 拦截——主板 ±9%、ST/*ST ±4.5%、
    科创/创业板 ±18%、北交所 ±27% 即视为触及涨跌停，买入触涨停 / 卖出触跌停
    直接 ok=False。调用方判断到 reason 含"涨停"或"跌停"后应改 hold。

    Args:
        side: buy / sell
        stock_code: 股票代码（用于识别主板 / 科创 / 创业板 / 北交所）
        qty: 请求股数
        price: 参考价（可不传；**实际成交永远按实时行情价**，两者偏差会写进 reason）
        cash_available: 账户可用现金（buy 时必填）
        position_qty: 当前持仓股数（sell 时必填）
    """
    # 交易执行统一走 TradeExecutor 抽象层（模拟盘/实盘可切换）；本工具只做
    # 参数透传 + 把 MatchResult 序列化成工具契约 JSON。
    from .trade_executor import get_executor

    res = await get_executor().match(
        side=side,
        stock_code=stock_code,
        qty=qty,
        price=price,
        cash_available=cash_available,
        position_qty=position_qty,
    )
    view: _MatchResultView = {
        "ok": res.ok,
        "side": res.side,
        "code": res.code,
        "requested_qty": res.requested_qty,
        "actual_qty": res.actual_qty,
        "price": res.price,
        "requested_price": price,  # 调用方参考价（executor 已按实时价成交）
        "price_source": "live",
        "amount": res.amount,
        "commission": res.commission,
        "stamp_tax": res.stamp_tax,
        "fee_total": res.fee_total,
        "reason": res.reason,
    }
    return json.dumps(view, ensure_ascii=False)


@ai_tools(
    covers=["写入模拟盘当日收盘净值快照"],
    category="default",
    capability_domain="AI模拟盘",
    visible_when=_visible_to_papertrade_agent,
)
async def papertrade_snapshot_write(
    ctx: RunContext[ToolContext],
) -> str:
    """写当日收盘净值快照（现金 + Σ持仓实时市值），按 trade_date 幂等 upsert。

    ⚠️ 仅 papertrade_*_agent 可见，**收盘快照代理专用**。一次做完：
      1. 读账户 + enriched 持仓（自动刷实时报价算 market_value）；
      2. total_equity = cash + Σmarket_value；
         total_pnl = total_equity - initial_cash；
         total_pnl_pct = total_pnl / initial_cash × 100；
         day_pnl = total_equity - 上一交易日快照的 total_equity（无历史则相对 initial_cash）；
      3. ``PaperSnapshotRepo.upsert_for_date`` 幂等写入（同一 trade_date 重跑只更新不新增）。

    这是**纯记账**，不做任何买卖 / 撮合 / 决策，收盘后（非交易时段）调用。
    trade_date 取东八区当天。
    """
    acc, note = await _write_account()
    if acc is None or acc.id is None:
        return note or "⚠️ 无法确定要写快照的模拟盘。"
    denied: str = await _deny_write(acc)
    if denied:
        return denied

    # 东八区当天作为 trade_date（系统时钟漂到 UTC 时避免快照记错日）
    try:
        from zoneinfo import ZoneInfo

        today_cn: _dt.date = _dt.datetime.now(ZoneInfo("Asia/Shanghai")).date()
    except Exception:
        today_cn = _dt.date.today()

    orphans = await db.drop_orphan_positions(acc.id)
    if orphans:
        _gslogger.warning(f"[SayuStock][PaperTrade] 快照前丢弃无流水幽灵仓 account_id={acc.id} codes={orphans}")

    enriched: list[tuple[SayuPaperPosition, dict]] = await _get_enriched_positions(acc.id)
    agg: dict[str, float] = _aggregate_enriched(enriched)
    position_value: float = agg["position_value"]
    total_equity: float = round(acc.cash + position_value, 2)
    total_pnl: float = round(total_equity - acc.initial_cash, 2)
    total_pnl_pct: float = round(total_pnl / acc.initial_cash * 100, 4) if acc.initial_cash else 0.0

    # day_pnl：相对上一交易日快照的 total_equity；无历史则相对初始本金
    prev = await db.PaperSnapshotRepo.prev_before(acc.id, today_cn)
    baseline_equity: float = prev.total_equity if prev is not None else acc.initial_cash
    day_pnl: float = round(total_equity - baseline_equity, 2)
    day_pnl_pct: float = round(day_pnl / baseline_equity * 100, 4) if baseline_equity else 0.0

    snap = await db.PaperSnapshotRepo.upsert_for_date(
        acc.id,
        today_cn,
        cash=round(acc.cash, 2),
        position_value=position_value,
        total_equity=total_equity,
        day_pnl=day_pnl,
        day_pnl_pct=day_pnl_pct,
        total_pnl=total_pnl,
        total_pnl_pct=total_pnl_pct,
    )
    return json.dumps(
        {
            "ok": True,
            "account_id": acc.id,
            "account_name": acc.name,
            "snapshot_id": snap.id,
            "trade_date": today_cn.isoformat(),
            "cash": round(acc.cash, 2),
            "position_value": position_value,
            "position_count": len(enriched),
            "total_equity": total_equity,
            "day_pnl": day_pnl,
            "day_pnl_pct": day_pnl_pct,
            "total_pnl": total_pnl,
            "total_pnl_pct": total_pnl_pct,
        },
        ensure_ascii=False,
    )


# ============================================================
# 3) 通用辅助（3 个）
# ============================================================


@ai_tools(
    category="common",
    capability_domain="AI模拟盘",
    covers=[
        "股票财报与基本面：F10/利润表/资产负债表/现金流/ROE/毛利率/营收与净利同比",
    ],
)
async def stock_financials(
    ctx: RunContext[ToolContext],
    stock_code: str,
    report: str = "main",
) -> str:
    """获取股票财报数据（F10 / 利润表 / 资产负债表 / 现金流 / 主要指标）。

    ⚠️ **模拟盘心跳用法**：财报日内几乎不变，底层已有约 1440 分钟文件缓存。
    **不要**在每 30 分钟决策里对候选全集每只都调 main+income。优先复用
    ``papertrade_decision_list`` / 入场 indicators 里的 fund 摘要；仅新票、
    拟首次买入、或 report_date 跨季过期时再调。income 多期环比仅买前或疑拐点时用。

    Args:
        stock_code: 6 位股票代码
        report: ``main``（最新一期主要指标）/ ``income`` / ``balance`` / ``cashflow``

    返回 ``report='main'`` 时是一段 JSON 字典，字段（跨行业通用，本就是一张
    跨行业主指标表）：
        ``roe``（加权净资产收益率 %）/ ``revenue_yoy``（营收同比 %）/
        ``profit_yoy``（归母净利同比 %）/ ``gross_margin``（毛利率 %）/
        ``net_margin``（净利率 %）/ ``debt_ratio``（资产负债率 %）/
        ``eps``（基本每股收益 元）/ ``bps``（每股净资产 元）/
        ``report_date`` / ``_industry_type`` / ``_gap`` / ``_raw_keys_present``

        **银行股专属**（``_industry_type='bank'`` 时追加）：
            ``net_interest_margin``（净息差 %，本报表唯一给到的银行特色指标）

    ⚠️ **行业识别**：本报表里只有银行会给 ``NET_INTEREST_MARGIN``（净息差），
       据此判 bank，其余判 standard。NPL / 拨备 / 资本充足率 / 偿付能力等
       **不在本接口**（在专门的 F10 银行/保险指标表里），本工具不返回。

    ⚠️ **银行股典型返回**（如 000001 平安银行，2026Q1）：
        '{"_industry_type": "bank", "roe": 2.83, "revenue_yoy": 4.65,
          "profit_yoy": 3.03, "gross_margin": null, "net_margin": 41.17,
          "debt_ratio": 90.98, "eps": 0.67, "bps": 23.91,
          "net_interest_margin": 1.79, "report_date": "2026-03-31",
          "_gap": ["gross_margin"]}'

        → 银行股 ``gross_margin`` 为 null 是正常（银行没有毛利率口径），
          但 ``roe`` / ``net_margin`` / ``net_interest_margin`` 都有值，
          **不要**因 gross_margin 缺失就说"数据缺失"。

    在 ``papertrade_decision_insert(reason=...)`` 里的推荐写法：
        标准股：'ROE 10.6%（同比-3.2pct），毛利率 89.8% 稳定，资产负债率 12.1% 极低'
        银行股：'ROE 2.83%（单季）、净息差 1.79%、净利率 41.2%、资产负债率 90.98%'
    """
    if not stock_code or len(stock_code) != 6 or not stock_code.isdigit():
        return f"⚠️ stock_code 需为 6 位数字代码: {stock_code!r}"
    if report == "main":
        # 上游 ``get_financial_snapshot`` 返回 ``dict[str, Any]`` + ``_gap``
        snap: dict[str, object] = await get_financial_snapshot(stock_code)
        return json.dumps(_stringify_values(snap), ensure_ascii=False)
    if report == "income":
        rows: list[dict[str, object]] = await get_income_statement(stock_code)
    elif report == "balance":
        rows = await get_balance_sheet(stock_code)
    elif report == "cashflow":
        rows = await get_cash_flow(stock_code)
    else:
        return f"⚠️ report 非法: {report}"
    return json.dumps([_stringify_values(r) for r in rows[:8]], ensure_ascii=False)


def _stringify_values(d: dict[str, object]) -> dict[str, str]:
    """把任意 dict 的 value 转 str，方便 JSON 序列化上游 ``Any`` 字段。

    主要用于 ``Dict[str, Any]`` —— 没有更好的元信息强行 narrow 时，
    把每个 value 用 ``str(...)`` 收敛成稳定字符串，避免运行时 ``TypeError``。
    """
    out: dict[str, str] = {}
    for k, v in d.items():
        out[k] = "" if v is None else str(v)
    return out


@ai_tools(
    category="common",
    capability_domain="AI模拟盘",
    covers=[
        "任意标的K线技术指标：A股/港股/美股/指数/ETF/期货/现货贵金属（黄金XAU、白银）/外汇",
        "日K/周K/月K/分钟K 的 MA、MACD、RSI、KDJ、BOLL、支撑压力、波动率",
        "实时行情数据支撑的技术面分析（现价/K线形态/超买超卖）",
    ],
)
async def stock_indicators(
    ctx: RunContext[ToolContext],
    stock_code: str,
    periods: int = 60,
    kline_period: int = 101,
) -> str:
    """计算标的K线技术指标（MA / MACD / RSI / KDJ / CMF / BOLL / CCI / BBI / 支撑压力 / 波动率等）。

    标的经 get_code_id 解析，覆盖 A股/港股/美股/指数/ETF/期货/现货贵金属（如
    XAU=现货黄金）/外汇——**不止 A 股**。问「黄金/XAU 技术面、K 线」也应走本工具。

    KDJ（9,3,3，通达信/东财口径）返回字段：``kdj_k`` / ``kdj_d`` / ``kdj_j``
    （K/D 常态 0~100，J 可越界）、``kdj_golden_cross_in_3d`` / ``kdj_death_cross_in_3d``
    （近 3 日 K 上穿/下穿 D）、``kdj_overbought``（J>100 或 K>80）/ ``kdj_oversold``
    （J<0 或 K<20）。低位金叉 + 超卖偏多，高位死叉 + 超买偏空。

    Args:
        stock_code: 标的代码或名称（A股 6 位代码/名称，或 XAU/现货黄金/纳指等，
                    经 get_code_id 解析，支持股票/指数/期货/现货/外汇）
        periods: 取最近多少根 K 线（默认 60）
        kline_period: K 线周期（默认 101 = 日 K；可选 5/15/30/60 = 分钟 K；
                       102 = 周 K，103 = 月 K）

    典型用法（决策时）：

      - 日 K 决策（默认）：
          stock_indicators('000001', periods=120)            # 120 日日 K
      - 多周期共振：
          stock_indicators('000001', periods=60, kline_period=5)   # 60 根 5 分钟 K
          stock_indicators('000001', periods=60, kline_period=60)  # 60 根 60 分钟 K
      - BOLL 跨周期敞口比（同标的两次调用后 diff）：
          short = stock_indicators(code, periods=20, kline_period=101)['boll20_bandwidth']
          mid   = stock_indicators(code, periods=60, kline_period=101)['boll60_bandwidth']
          → short / mid > 1.3 表示短期波动显著放大（突破/破位高发期）
    """
    # 解析代码（get_code_id 已显式返回 Optional[Tuple[str, str, str]]）
    code_id: tuple[str, str, str] | None = await get_code_id(stock_code)
    if code_id is None:
        return f"⚠️ 未找到股票: {stock_code}"
    code, name, _ = code_id

    # 校验 kline_period —— 允许 5/15/30/60/101/102/103
    allowed_periods: set[int] = {5, 15, 30, 60, 101, 102, 103}
    if kline_period not in allowed_periods:
        return (
            f"⚠️ kline_period 非法: {kline_period}，"
            f"仅支持 {sorted(allowed_periods)}（5/15/30/60=分钟 K，101=日，102=周，103=月）"
        )
    is_min_k: bool = kline_period in (5, 15, 30, 60)

    end: _dt.datetime = _dt.datetime.now()
    if is_min_k:
        start: _dt.datetime = end - _dt.timedelta(days=10)
    else:
        start = end - _dt.timedelta(days=int(periods * 1.5) + 30)
    try:
        period = KlinePeriod(str(kline_period))
    except ValueError:
        period = KlinePeriod.D1
    series = await get_market().kline(code, period, start=start.date(), end=end.date())
    if is_market_error(series):
        return f"⚠️ 拉 K 线失败: {series.message}"
    df = kline_to_df(series)
    if df.empty or len(df) < 20:
        return f"⚠️ K 线数据不足（{len(df)} 行, kline_period={kline_period}）"
    df = df.tail(periods).reset_index(drop=True)
    ind_dict: dict[str, float | bool | None] = compute_indicators(df)
    # 元数据（股票代码 / 名称 / K 线周期）拼进去；用 dict 字面量直接构造，避免 TypedDict
    # 与匿名 dict[str, ...] 的结构赋值兼容问题
    result: dict[str, float | bool | None | str] = {
        **ind_dict,
        # "as_of" 时效契约字段（框架方案七）：freshness 账本据此识别新鲜读数
        "as_of": _dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "stock_code": code,
        "stock_name": name,
        "kline_period": kline_period,
        "kline_label": (
            f"{kline_period}m"
            if is_min_k
            else "D"
            if kline_period == 101
            else "W"
            if kline_period == 102
            else "M"
            if kline_period == 103
            else "?"
        ),
        "kline_count": len(df),
    }
    return json.dumps(result, ensure_ascii=False, default=str)


@ai_tools(covers=["查询个股底部/顶部放量结构（日 K）"], category="common", capability_domain="AI模拟盘")
async def papertrade_volume_scan(
    ctx: RunContext[ToolContext],
    stock_code: str,
    lookback_m: int = 60,
    vol_ma_n: int = 20,
) -> str:
    """只读：用日 K 函数算出这只票现在是底部放量 / 顶部放量 / 都不是。

    硬闸自己会再算一遍，不依赖本工具的返回值。
    """
    from .strategies.volume_extremum import load_structure

    _, params = strategies.resolve_with_params(
        "volume_extremum",
        {"lookback_m": lookback_m, "vol_ma_n": vol_ma_n},
    )
    measured = await load_structure(stock_code, params, intent="scan")
    if isinstance(measured, str):
        return measured
    zone = "none"
    rel = measured.rel_volume
    pct = measured.close_percentile
    if rel is not None and pct is not None and rel >= float(params["vol_ratio_min"]):
        if pct <= float(params["bottom_pct"]):
            zone = "bottom_volume_buy"
        elif pct >= float(params["top_pct"]):
            zone = "top_volume_sell"
    return json.dumps(
        {
            "stock_code": stock_code,
            **measured.as_indicators(),
            "lookback_m": measured.lookback_m,
            "vol_ma_n": measured.vol_ma_n,
            "structure": zone,
        },
        ensure_ascii=False,
        default=str,
    )


@ai_tools(covers=["查询当前是否 A 股交易日以及是否在交易时段"], category="common", capability_domain="AI模拟盘")
async def stock_is_trading_day(ctx: RunContext[ToolContext]) -> str:
    """查询当前是否 A 股交易日以及是否在交易时段。"""
    td: bool = is_a_share_trading_day()
    tt: bool = is_trading_time()
    _, _, desc = trading_day_summary()
    view: _TradingDayView = {
        "is_trading_day": td,
        "is_trading_time": tt,
        "should_decide": td and tt,
        "desc": desc,
    }
    return json.dumps(view, ensure_ascii=False)
