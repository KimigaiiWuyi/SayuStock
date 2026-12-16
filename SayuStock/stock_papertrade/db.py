"""模拟盘数据库 Repo 层（8 张表 CRUD 包装）。

**账本主键是 ``account_id``**：模拟盘是"命名的盘"，不是"群的财产"。所有子表
的读写都按 ``account_id`` 过滤；``group_id`` / ``bot_id`` 仍然双写（等于账户的
origin），只为人肉查库时能看出这条流水属于哪个盘的原群，业务读路径**不许**用它们。

所有方法走 ``@with_session`` 自动管理事务；返回 list / instance / None。
"""

import json
from typing import Any, Dict, List, Optional
from datetime import date, datetime

from sqlmodel import col
from sqlalchemy import or_, and_, case, func, select
from sqlalchemy.engine import Result, CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from gsuid_core.models import Event
from gsuid_core.utils.database.base_models import with_session

from .matcher import calc_realized_pnl, apply_fill_qty_cost, cash_delta_for_fill
from .strategy import resolve_plan_prices, parse_llm_json_object
from ..utils.database.papertrade_models import (
    DEFAULT_STRATEGY_ID,
    DEFAULT_ACCOUNT_NAME,
    SayuPaperTrade,
    SayuPaperAccount,
    SayuPaperDecision,
    SayuPaperPosition,
    SayuPaperSnapshot,
    SayuPaperAgentPool,
    SayuPaperWatchlist,
    SayuPaperBroadcastTarget,
    platform_family,
)


def _rowcount(result: Result[Any]) -> int:
    # execute() 静态返回 Result（无 rowcount），DML 运行时实为 CursorResult
    return result.rowcount if isinstance(result, CursorResult) else 0


# ============================================================
# Account Repo
# ============================================================
class PaperAccountRepo:
    # update() 的字段白名单 — 替代 hasattr/setattr 兜底（§17 红线）
    # name 刻意不在其中：改名走 rename()，那里做唯一性校验。
    _UPDATABLE_FIELDS: frozenset[str] = frozenset(
        {
            "cash",
            "principal",
            "mode",
            "strategy_id",
            "strategy_params",
            "frequency_minutes",
            "enabled",
            "kanban_init_root_id",
            "kanban_period_root_id",
            "last_decided_at",
        }
    )

    @classmethod
    @with_session
    async def get_by_id(cls, session: AsyncSession, account_id: int) -> Optional[SayuPaperAccount]:
        if account_id <= 0:
            return None
        stmt = select(SayuPaperAccount).where(col(SayuPaperAccount.id) == account_id)
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    @classmethod
    @with_session
    async def get_by_name(cls, session: AsyncSession, name: str) -> Optional[SayuPaperAccount]:
        """精确匹配盘名（已 strip）。空名返回 None。"""
        key = (name or "").strip()
        if not key:
            return None
        stmt = select(SayuPaperAccount).where(col(SayuPaperAccount.name) == key)
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_session
    async def get_by_kanban_root(cls, session: AsyncSession, root_task_id: str) -> Optional[SayuPaperAccount]:
        """按 Kanban 根任务 ID 反查账户 —— **写工具唯一的账户解析入口**。

        写路径不能信 LLM 传的盘名：拼错一个字轻则整轮心跳被 ``deny_write_reason``
        拒到空转，重则把成交写进别的盘。而 ``root_task_id`` 是框架派发任务时注入
        的，LLM 无法伪造，且与 ``deny_write_reason`` 查的是同一份数据 —— 解析成功
        必然鉴权通过，不会出现"解析到 A、鉴权按 B"的裂缝。
        """
        key = (root_task_id or "").strip()
        if not key:
            return None
        stmt = select(SayuPaperAccount).where(
            or_(
                col(SayuPaperAccount.kanban_init_root_id) == key,
                col(SayuPaperAccount.kanban_period_root_id) == key,
            )
        )
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_session
    async def search(cls, session: AsyncSession, keyword: str) -> List[SayuPaperAccount]:
        """盘名包含匹配（精确匹配请用 ``get_by_name``）。"""
        key = (keyword or "").strip()
        if not key:
            return []
        stmt = select(SayuPaperAccount).where(col(SayuPaperAccount.name).contains(key))
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def list_by_origin_group(cls, session: AsyncSession, group_id: str) -> List[SayuPaperAccount]:
        """按创建原群查盘（兼容「模拟盘查询 <旧gid>」）。"""
        key = (group_id or "").strip()
        if not key:
            return []
        stmt = select(SayuPaperAccount).where(col(SayuPaperAccount.group_id) == key)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def create(
        cls,
        session: AsyncSession,
        name: str,
        group_id: str,
        bot_id: str,
        *,
        strategy_id: str = DEFAULT_STRATEGY_ID,
        strategy_params: str = "{}",
        initial_cash: float = 1_000_000.0,
        mode: str = "balanced",
        initialized_by: Optional[str] = None,
    ) -> SayuPaperAccount:
        """建一个新盘。调用方须先用 ``get_by_name`` 查重（这里不再查，避免双查）。"""
        now = datetime.now()
        acc = SayuPaperAccount(
            name=name.strip(),
            strategy_id=strategy_id,
            strategy_params=strategy_params or "{}",
            group_id=group_id,
            bot_id=bot_id,
            cash=initial_cash,
            initial_cash=initial_cash,
            principal=initial_cash,
            mode=mode,
            frequency_minutes=30,
            enabled=1,
            schema_migrated_v2=1,
            initialized_by=initialized_by,
            created_at=now,
            started_at=now,
        )
        session.add(acc)
        await session.flush()
        return acc

    @classmethod
    @with_session
    async def update(
        cls,
        session: AsyncSession,
        account_id: int,
        **fields: Any,
    ) -> Optional[SayuPaperAccount]:
        acc = await cls.get_by_id(account_id)
        if not acc:
            return None
        # 仅白名单字段可写 — 既保护业务不被乱改，又过 §17 hasattr 自省
        for k, v in fields.items():
            if k in cls._UPDATABLE_FIELDS:
                setattr(acc, k, v)
        session.add(acc)
        await session.flush()
        return acc

    @classmethod
    @with_session
    async def rename(cls, session: AsyncSession, account_id: int, new_name: str) -> Optional[SayuPaperAccount]:
        """改名。调用方须先查重；这里只做 strip + 落库。"""
        acc = await cls.get_by_id(account_id)
        if not acc:
            return None
        acc.name = new_name.strip()
        session.add(acc)
        await session.flush()
        return acc

    @classmethod
    @with_session
    async def update_cash(
        cls,
        session: AsyncSession,
        account_id: int,
        delta: float,
    ) -> Optional[SayuPaperAccount]:
        """原地增减现金；不做 realized_pnl 写入，principal 由 sell 路径单独维护。"""
        acc = await cls.get_by_id(account_id)
        if not acc:
            return None
        acc.cash += delta
        session.add(acc)
        await session.flush()
        return acc

    @classmethod
    @with_session
    async def get_earliest(cls, session: AsyncSession) -> Optional[SayuPaperAccount]:
        """全库最早建的那个账户。

        多账户改造后不再用于"钉死全局账户键"，只保留给迁移路径挑默认盘、
        以及"库里只有一个盘时的兜底解析"。

        用 created_at asc + id asc 双排序：老库 created_at 可能为 NULL，
        单靠它排序在各方言下 NULL 的位置不一致，id 兜底保证结果稳定唯一。
        """
        stmt = (
            select(SayuPaperAccount)
            .order_by(
                col(SayuPaperAccount.created_at).asc(),
                col(SayuPaperAccount.id).asc(),
            )
            .limit(1)
        )
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_session
    async def list_enabled(cls, session: AsyncSession) -> List[SayuPaperAccount]:
        stmt = select(SayuPaperAccount).where(col(SayuPaperAccount.enabled) == 1)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def list_all(cls, session: AsyncSession) -> List[SayuPaperAccount]:
        stmt = select(SayuPaperAccount).order_by(col(SayuPaperAccount.id).asc())
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def list_by_strategy(cls, session: AsyncSession, strategy_id: str) -> List[SayuPaperAccount]:
        stmt = select(SayuPaperAccount).where(col(SayuPaperAccount.strategy_id) == strategy_id)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def bind_kanban_init(
        cls,
        session: AsyncSession,
        account_id: int,
        root_id: str,
    ) -> None:
        acc = await cls.get_by_id(account_id)
        if acc:
            acc.kanban_init_root_id = root_id
            session.add(acc)
            await session.flush()

    @classmethod
    @with_session
    async def bind_kanban_period(
        cls,
        session: AsyncSession,
        account_id: int,
        root_id: str,
    ) -> None:
        acc = await cls.get_by_id(account_id)
        if acc:
            acc.kanban_period_root_id = root_id
            session.add(acc)
            await session.flush()

    @classmethod
    @with_session
    async def touch_decided(cls, session: AsyncSession, account_id: int) -> None:
        acc = await cls.get_by_id(account_id)
        if acc:
            acc.last_decided_at = datetime.now()
            session.add(acc)
            await session.flush()

    @classmethod
    @with_session
    async def reset_account(cls, session: AsyncSession, account_id: int) -> Dict[str, int]:
        """重置**指定盘**：清空账户 + 持仓 + 流水 + 决策 + 快照 + 内部池 + 关注 + 播报目标。

        多账户改造后按 ``account_id`` 删——绝不能再按 group_id 删，否则会把同一个
        群里另一个盘的数据一起清掉。

        Returns:
            {"account": 1, "position": N, "trade": N, ...} 各表删除条数
        """
        from sqlalchemy import delete

        deleted: Dict[str, int] = {}
        if account_id <= 0:
            return deleted

        child_specs: tuple[tuple[str, Any, Any], ...] = (
            ("position", SayuPaperPosition, SayuPaperPosition.account_id),
            ("trade", SayuPaperTrade, SayuPaperTrade.account_id),
            ("decision", SayuPaperDecision, SayuPaperDecision.account_id),
            ("snapshot", SayuPaperSnapshot, SayuPaperSnapshot.account_id),
            ("watchlist", SayuPaperWatchlist, SayuPaperWatchlist.account_id),
            ("agent_pool", SayuPaperAgentPool, SayuPaperAgentPool.account_id),
            # 播报目标必须一起删：孤儿目标会在 id 被复用时误播到别的群
            ("broadcast", SayuPaperBroadcastTarget, SayuPaperBroadcastTarget.account_id),
        )
        for label, model, account_col in child_specs:
            r = await session.execute(delete(model).where(col(account_col) == account_id))
            deleted[label] = _rowcount(r)

        r = await session.execute(delete(SayuPaperAccount).where(col(SayuPaperAccount.id) == account_id))
        deleted["account"] = _rowcount(r)
        return deleted


# ============================================================
# Position Repo
# ============================================================
class PaperPositionRepo:
    @classmethod
    @with_session
    async def get(
        cls,
        session: AsyncSession,
        account_id: int,
        stock_code: str,
    ) -> Optional[SayuPaperPosition]:
        stmt = select(SayuPaperPosition).where(
            and_(
                col(SayuPaperPosition.account_id) == account_id,
                col(SayuPaperPosition.stock_code) == stock_code,
            )
        )
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_session
    async def list_by_account(cls, session: AsyncSession, account_id: int) -> List[SayuPaperPosition]:
        stmt = (
            select(SayuPaperPosition)
            .where(
                and_(
                    col(SayuPaperPosition.account_id) == account_id,
                    col(SayuPaperPosition.qty) > 0,
                )
            )
            .order_by(col(SayuPaperPosition.updated_at).desc())
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def list_codes(cls, session: AsyncSession, account_id: int) -> List[str]:
        stmt = select(col(SayuPaperPosition.stock_code)).where(
            and_(
                col(SayuPaperPosition.account_id) == account_id,
                col(SayuPaperPosition.qty) > 0,
            )
        )
        result = await session.execute(stmt)
        return [row[0] for row in result.all()]

    @classmethod
    @with_session
    async def upsert(
        cls,
        session: AsyncSession,
        account_id: int,
        stock_code: str,
        stock_name: str,
        secid: str,
        qty: int,
        avg_cost: float,
        *,
        group_id: str = "",
        bot_id: str = "",
        last_quote_price: Optional[float] = None,
        last_quote_at: Optional[datetime] = None,
        plan_stop_price: Optional[float] = None,
        plan_stop_pct: Optional[float] = None,
        plan_take_price: Optional[float] = None,
        plan_thesis: Optional[str] = None,
    ) -> Optional[SayuPaperPosition]:
        """新建或更新持仓。qty=0 时删除持仓记录。

        ``last_quote_price`` / ``last_quote_at``：让决策代理在买入/卖出撮合时把
        当前 quote 一起落库，省一次单独的报价写回 round-trip；留 None 时不覆盖
        已有值（保留历史的报价）。

        qty=0 分支直接走 DELETE，避开跨会话的 detached instance。
        """
        if qty <= 0:
            from sqlalchemy import delete as _sa_delete

            stmt = _sa_delete(SayuPaperPosition).where(
                and_(
                    col(SayuPaperPosition.account_id) == account_id,
                    col(SayuPaperPosition.stock_code) == stock_code,
                )
            )
            await session.execute(stmt)
            await session.flush()
            return None
        existing = await cls.get(account_id, stock_code)
        now = datetime.now()
        if existing:
            existing.qty = qty
            existing.avg_cost = avg_cost
            existing.stock_name = stock_name
            existing.secid = secid
            existing.updated_at = now
            if last_quote_price is not None:
                existing.last_quote_price = last_quote_price
                existing.last_quote_at = last_quote_at or now
            if plan_stop_price is not None:
                existing.plan_stop_price = plan_stop_price
            if plan_stop_pct is not None:
                existing.plan_stop_pct = plan_stop_pct
            if plan_take_price is not None:
                existing.plan_take_price = plan_take_price
            if plan_thesis is not None:
                existing.plan_thesis = plan_thesis
            session.add(existing)
            await session.flush()
            return existing
        pos = SayuPaperPosition(
            account_id=account_id,
            group_id=group_id,
            bot_id=bot_id,
            stock_code=stock_code,
            stock_name=stock_name,
            secid=secid,
            qty=qty,
            avg_cost=avg_cost,
            last_quote_price=last_quote_price,
            last_quote_at=last_quote_at or now if last_quote_price is not None else None,
            opened_at=now,
            updated_at=now,
            plan_stop_price=plan_stop_price,
            plan_stop_pct=plan_stop_pct,
            plan_take_price=plan_take_price,
            plan_thesis=plan_thesis,
        )
        session.add(pos)
        await session.flush()
        return pos

    @classmethod
    @with_session
    async def bulk_set_quote(
        cls,
        session: AsyncSession,
        quotes: List[Dict[str, Any]],
        account_id: int,
    ) -> int:
        """批量写报价。``quotes`` 形如 ``[{stock_code, price, at}, ...]``。

        用于 ``quote_service.get_quotes_batch`` 一次拉多只股票后批量落库。
        实现上仍是逐条 ``UPDATE``（同一 ``session`` 内），共享一次 ``flush``。

        Returns:
            受影响总行数；调用方不强制使用。
        """
        from sqlalchemy import update as _sa_update

        affected: int = 0
        for q in quotes:
            code = q.get("stock_code")
            price = q.get("price")
            at = q.get("at")
            if not code or price is None:
                continue
            stmt = (
                _sa_update(SayuPaperPosition)
                .where(
                    and_(
                        col(SayuPaperPosition.account_id) == account_id,
                        col(SayuPaperPosition.stock_code) == code,
                    )
                )
                .values(last_quote_price=price, last_quote_at=at)
            )
            result = await session.execute(stmt)
            affected += _rowcount(result)
        await session.flush()
        return affected

    @classmethod
    @with_session
    async def delete_codes(
        cls,
        session: AsyncSession,
        account_id: int,
        codes: List[str],
    ) -> int:
        """按代码删持仓（幽灵仓修复 / 快照对账）。空列表不写库。"""
        from sqlalchemy import delete as _sa_delete

        cleaned = [c.strip() for c in codes if c and c.strip()]
        if account_id <= 0 or not cleaned:
            return 0
        stmt = _sa_delete(SayuPaperPosition).where(
            and_(
                col(SayuPaperPosition.account_id) == account_id,
                col(SayuPaperPosition.stock_code).in_(cleaned),
            )
        )
        result = await session.execute(stmt)
        await session.flush()
        return _rowcount(result)

    @classmethod
    @with_session
    async def update_plan(
        cls,
        session: AsyncSession,
        account_id: int,
        stock_code: str,
        *,
        plan_stop_price: Optional[float] = None,
        plan_stop_pct: Optional[float] = None,
        clear_stop_pct: bool = False,
        plan_take_price: Optional[float] = None,
        plan_thesis: Optional[str] = None,
        updated_at: Optional[datetime] = None,
        increment_rev: bool = True,
        audit_reason: str = "",
        audit_indicators: str = "",
    ) -> tuple[Optional[SayuPaperPosition], int]:
        """原子更新已有持仓的止损/止盈计划，并同事务写入决策审计记录。"""
        stmt = select(SayuPaperPosition).where(
            and_(
                col(SayuPaperPosition.account_id) == account_id,
                col(SayuPaperPosition.stock_code) == stock_code,
                col(SayuPaperPosition.qty) > 0,
            )
        )
        pos: Optional[SayuPaperPosition] = (await session.execute(stmt)).scalars().first()
        if pos is None:
            return None, 0

        now = updated_at or datetime.now()
        if plan_stop_price is not None:
            pos.plan_stop_price = plan_stop_price
        if clear_stop_pct:
            pos.plan_stop_pct = None
        elif plan_stop_pct is not None:
            pos.plan_stop_pct = plan_stop_pct
        if plan_take_price is not None:
            pos.plan_take_price = plan_take_price
        if plan_thesis is not None:
            pos.plan_thesis = plan_thesis
        pos.plan_updated_at = now
        if increment_rev:
            pos.plan_rev_count = int(pos.plan_rev_count or 0) + 1
        pos.updated_at = now
        session.add(pos)

        decision = SayuPaperDecision(
            account_id=account_id,
            group_id=pos.group_id,
            bot_id=pos.bot_id,
            action="hold",
            stock_code=pos.stock_code,
            stock_name=pos.stock_name,
            score=0.0,
            reason=audit_reason,
            indicators=audit_indicators,
            trade_id=None,
            blocked_by="",
            created_at=now,
        )
        session.add(decision)
        await session.flush()
        return pos, int(decision.id or 0)


# ============================================================
# Trade Repo（append-only）
# ============================================================
class PaperTradeRepo:
    @classmethod
    @with_session
    async def locked_qty_today(
        cls,
        session: AsyncSession,
        account_id: int,
        stock_code: str,
        today: Optional[date] = None,
    ) -> int:
        """查某股票今日已买入数量（A 股 T+1 锁定股数）。

        这是 A 股 T+1 结算的核心：在 T 日买入的股数，到 T+1 日开盘前都不能卖。
        "今天"按调用方传入的 ``today`` 决定（避免在工具里掺入隐式时区），缺省
        用系统 ``date.today()``。返回 ``>=0``。
        """
        if today is None:
            today = date.today()
        stmt = select(func.coalesce(func.sum(SayuPaperTrade.qty), 0)).where(
            and_(
                col(SayuPaperTrade.account_id) == account_id,
                col(SayuPaperTrade.stock_code) == stock_code,
                col(SayuPaperTrade.side) == "buy",
                func.date(col(SayuPaperTrade.executed_at)) == today,
            )
        )
        result = await session.execute(stmt)
        return int(result.scalar_one() or 0)

    @classmethod
    @with_session
    async def append(
        cls,
        session: AsyncSession,
        account_id: int,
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
        decision_id: Optional[int] = None,
        mode: str = "balanced",
        group_id: str = "",
        bot_id: str = "",
    ) -> SayuPaperTrade:
        trade = SayuPaperTrade(
            account_id=account_id,
            group_id=group_id,
            bot_id=bot_id,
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
            snapshot=snapshot,
            decided_at=datetime.now(),
            executed_at=datetime.now(),
            decision_id=decision_id,
            mode=mode,
        )
        session.add(trade)
        await session.flush()
        return trade

    @classmethod
    @with_session
    async def append_with_cash_update(
        cls,
        session: AsyncSession,
        account_id: int,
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
        decision_id: Optional[int] = None,
        mode: str = "balanced",
    ) -> tuple[SayuPaperTrade, int]:
        """同一 session：写流水 + 改现金 + 按成交改持仓。

        持仓不再等 LLM 另调 ``position_upsert``：并行调用会在流水被闸拒绝后
        留下无成交幽灵仓，净值被持仓市值凭空抬高，成交播报也不会发。

        现金：buy ``cash -= amount+fee``；sell ``cash += amount-fee``。
        ``realized_pnl`` 只累加 ``principal``，不再加进现金（否则盈亏记两遍）。

        Returns:
            (trade, 成交后持仓股数)；清仓后股数为 0。

        Raises:
            ValueError: side 非法 / 卖出超过持仓。
            RuntimeError: 账户不存在。
        """
        if side not in ("buy", "sell"):
            raise ValueError(f"side 非法: {side!r}（期望 buy 或 sell）")

        acc_stmt = select(SayuPaperAccount).where(col(SayuPaperAccount.id) == account_id)
        acc: Optional[SayuPaperAccount] = (await session.execute(acc_stmt)).scalars().first()
        if acc is None:
            raise RuntimeError(f"SayuPaperAccount 不存在 (account_id={account_id})；请先创建模拟盘")

        pos_stmt = select(SayuPaperPosition).where(
            and_(
                col(SayuPaperPosition.account_id) == account_id,
                col(SayuPaperPosition.stock_code) == stock_code,
            )
        )
        existing: Optional[SayuPaperPosition] = (await session.execute(pos_stmt)).scalars().first()
        old_qty: int = existing.qty if existing is not None else 0
        old_avg: float = existing.avg_cost if existing is not None else 0.0
        if side == "sell" and old_qty < qty:
            raise ValueError(f"持仓不足：{stock_code} 持仓 {old_qty} 股，卖出 {qty} 股；已拒绝落库")

        # 卖出盈亏由账本按持仓均价权威计算，避免调用方漏传或传 0 导致账本与播报失真
        if side == "sell":
            effective_pnl: float = (
                round(calc_realized_pnl(old_avg, qty, price, fee), 4) if old_avg > 0 else realized_pnl
            )
        else:
            effective_pnl = 0.0

        now = datetime.now()
        trade = SayuPaperTrade(
            account_id=account_id,
            group_id=acc.group_id,
            bot_id=acc.bot_id,
            stock_code=stock_code,
            stock_name=stock_name,
            secid=secid,
            side=side,
            price=price,
            qty=qty,
            amount=amount,
            fee=fee,
            realized_pnl=effective_pnl,
            reason=reason,
            snapshot=snapshot,
            decided_at=now,
            executed_at=now,
            decision_id=decision_id,
            mode=mode,
        )
        session.add(trade)

        acc.cash += cash_delta_for_fill(side, amount, fee)
        if side == "sell":
            acc.principal += effective_pnl
        acc.last_decided_at = now
        session.add(acc)

        new_qty, new_avg = apply_fill_qty_cost(old_qty, old_avg, side, qty, price, fee)
        sp: float | None = None
        spct: float | None = None
        tp: float | None = None
        th: str | None = None
        if side == "buy" and snapshot:
            entry_ref = new_avg if new_avg > 0 else price
            sp, spct, tp, th = resolve_plan_prices(parse_llm_json_object(snapshot), entry_price=entry_ref)

        if new_qty <= 0:
            if existing is not None:
                from sqlalchemy import delete as _sa_delete

                await session.execute(
                    _sa_delete(SayuPaperPosition).where(
                        and_(
                            col(SayuPaperPosition.account_id) == account_id,
                            col(SayuPaperPosition.stock_code) == stock_code,
                        )
                    )
                )
        elif existing is not None:
            existing.qty = new_qty
            existing.avg_cost = new_avg
            existing.stock_name = stock_name or existing.stock_name
            existing.secid = secid or existing.secid
            existing.last_quote_price = price
            existing.last_quote_at = now
            existing.updated_at = now
            if sp is not None:
                existing.plan_stop_price = sp
                if spct is None and new_avg > 0 and sp >= new_avg:
                    existing.plan_stop_pct = None
            if spct is not None:
                existing.plan_stop_pct = spct
            if tp is not None:
                existing.plan_take_price = tp
            if th is not None:
                existing.plan_thesis = th
            if sp is not None or spct is not None or tp is not None or th is not None:
                existing.plan_updated_at = now
            session.add(existing)
        else:
            session.add(
                SayuPaperPosition(
                    account_id=account_id,
                    group_id=acc.group_id,
                    bot_id=acc.bot_id,
                    stock_code=stock_code,
                    stock_name=stock_name,
                    secid=secid,
                    qty=new_qty,
                    avg_cost=new_avg,
                    last_quote_price=price,
                    last_quote_at=now,
                    opened_at=now,
                    updated_at=now,
                    plan_stop_price=sp,
                    plan_stop_pct=spct,
                    plan_take_price=tp,
                    plan_thesis=th,
                )
            )
        await session.flush()
        return trade, new_qty

    @classmethod
    @with_session
    async def net_qty_by_code(cls, session: AsyncSession, account_id: int) -> Dict[str, int]:
        """按股票汇总流水净持仓：Σbuy qty − Σsell qty。"""
        qty_expr = func.coalesce(
            func.sum(
                case(
                    (col(SayuPaperTrade.side) == "buy", col(SayuPaperTrade.qty)),
                    else_=-col(SayuPaperTrade.qty),
                )
            ),
            0,
        )
        stmt = (
            select(col(SayuPaperTrade.stock_code), qty_expr)
            .where(col(SayuPaperTrade.account_id) == account_id)
            .group_by(col(SayuPaperTrade.stock_code))
        )
        result = await session.execute(stmt)
        return {str(row[0]): int(row[1]) for row in result.all()}

    @classmethod
    @with_session
    async def list_by_account(
        cls,
        session: AsyncSession,
        account_id: int,
        limit: int = 50,
        stock_code: Optional[str] = None,
    ) -> List[SayuPaperTrade]:
        stmt = (
            select(SayuPaperTrade)
            .where(col(SayuPaperTrade.account_id) == account_id)
            .order_by(col(SayuPaperTrade.executed_at).desc())
            .limit(limit)
        )
        if stock_code:
            stmt = stmt.where(col(SayuPaperTrade.stock_code) == stock_code)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def list_ascending(
        cls,
        session: AsyncSession,
        account_id: int,
    ) -> List[SayuPaperTrade]:
        """画买卖点用：成交时间正序、不截断（limit 会把早期成交切掉）。"""
        stmt = select(SayuPaperTrade).where(col(SayuPaperTrade.account_id) == account_id)
        stmt = stmt.order_by(col(SayuPaperTrade.executed_at).asc(), col(SayuPaperTrade.id).asc())
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def count_today(
        cls,
        session: AsyncSession,
        account_id: int,
        today: date,
    ) -> int:
        stmt = select(func.count(col(SayuPaperTrade.id))).where(
            and_(
                col(SayuPaperTrade.account_id) == account_id,
                func.date(col(SayuPaperTrade.executed_at)) == today,
            )
        )
        result = await session.execute(stmt)
        return int(result.scalar() or 0)

    @classmethod
    @with_session
    async def count_today_by_code(
        cls,
        session: AsyncSession,
        account_id: int,
        today: date,
    ) -> Dict[str, int]:
        """返回 {stock_code: count}（今日每只股票加仓次数）。

        GROUP BY 必须包含所有非聚合列，否则 PG 在严格模式下会报错
        （SQLite/MySQL 会自动扩展）。
        """
        stmt = (
            select(col(SayuPaperTrade.stock_code), func.count(col(SayuPaperTrade.id)))
            .where(
                and_(
                    col(SayuPaperTrade.account_id) == account_id,
                    col(SayuPaperTrade.side) == "buy",
                    func.date(col(SayuPaperTrade.executed_at)) == today,
                )
            )
            .group_by(
                col(SayuPaperTrade.account_id),
                col(SayuPaperTrade.stock_code),
            )
        )
        result = await session.execute(stmt)
        return {row[0]: int(row[1]) for row in result.all()}

    @classmethod
    @with_session
    async def recent_sold_codes(
        cls,
        session: AsyncSession,
        account_id: int,
        *,
        since: datetime,
    ) -> set[str]:
        """返回本盘在 ``since`` 之后有卖出成交的股票代码集合（严格按 account_id 隔离）。"""
        stmt = (
            select(col(SayuPaperTrade.stock_code))
            .where(
                and_(
                    col(SayuPaperTrade.account_id) == account_id,
                    col(SayuPaperTrade.side) == "sell",
                    col(SayuPaperTrade.executed_at) >= since,
                )
            )
            .distinct()
        )
        result = await session.execute(stmt)
        return {str(row[0]) for row in result.all() if row[0]}

    @classmethod
    @with_session
    async def aggregate_pnl(
        cls,
        session: AsyncSession,
        account_id: int,
        since: Optional[datetime] = None,
    ) -> Dict[str, float]:
        """聚合已实现盈亏等指标。无成交时全返回 0。"""
        stmt = select(
            func.coalesce(func.sum(col(SayuPaperTrade.realized_pnl)), 0.0).label("total_pnl"),
            func.coalesce(func.sum(col(SayuPaperTrade.amount)), 0.0).label("total_amount"),
            func.coalesce(func.sum(col(SayuPaperTrade.fee)), 0.0).label("total_fee"),
            func.coalesce(func.count(col(SayuPaperTrade.id)), 0).label("trade_count"),
        ).where(col(SayuPaperTrade.account_id) == account_id)
        if since:
            stmt = stmt.where(col(SayuPaperTrade.executed_at) >= since)
        result = await session.execute(stmt)
        row = result.one()
        return {
            "total_pnl": float(row.total_pnl),
            "total_amount": float(row.total_amount),
            "total_fee": float(row.total_fee),
            "trade_count": int(row.trade_count),
        }


async def drop_orphan_positions(account_id: int) -> List[str]:
    """删掉流水净持仓 ≤0 但仍挂在持仓表上的幽灵仓，返回被删代码。"""
    if account_id <= 0:
        return []
    nets = await PaperTradeRepo.net_qty_by_code(account_id)
    positions = await PaperPositionRepo.list_by_account(account_id)
    orphans = [p.stock_code for p in positions if int(nets.get(p.stock_code, 0)) <= 0]
    if not orphans:
        return []
    await PaperPositionRepo.delete_codes(account_id, orphans)
    return orphans


# ============================================================
# Decision Repo（append-only）
# ============================================================
class PaperDecisionRepo:
    @classmethod
    @with_session
    async def append(
        cls,
        session: AsyncSession,
        account_id: int,
        action: str,
        stock_code: Optional[str] = None,
        stock_name: Optional[str] = None,
        score: float = 0.0,
        reason: str = "",
        indicators: str = "",
        trade_id: Optional[int] = None,
        blocked_by: str = "",
        group_id: str = "",
        bot_id: str = "",
    ) -> SayuPaperDecision:
        d = SayuPaperDecision(
            account_id=account_id,
            group_id=group_id,
            bot_id=bot_id,
            action=action,
            stock_code=stock_code,
            stock_name=stock_name,
            score=score,
            reason=reason,
            indicators=indicators,
            trade_id=trade_id,
            blocked_by=blocked_by,
        )
        session.add(d)
        await session.flush()
        return d

    @classmethod
    @with_session
    async def list_recent(
        cls,
        session: AsyncSession,
        account_id: int,
        limit: int = 50,
        stock_code: Optional[str] = None,
    ) -> List[SayuPaperDecision]:
        stmt = (
            select(SayuPaperDecision)
            .where(col(SayuPaperDecision.account_id) == account_id)
            .order_by(col(SayuPaperDecision.created_at).desc())
            .limit(limit)
        )
        if stock_code:
            stmt = stmt.where(col(SayuPaperDecision.stock_code) == stock_code)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def recent_rejected_hold_codes(
        cls,
        session: AsyncSession,
        account_id: int,
        *,
        since: datetime,
        min_holds: int = 2,
        max_score: float = 0.15,
        scan_limit: int = 250,
    ) -> set[str]:
        """返回本盘在 ``since`` 之后连续低分 hold 达到阈值的代码集合（按 account_id 隔离）。"""
        # 倒序按主键截断扫描窗口，避免 created_at 无索引时在历史大表上全表扫描
        stmt = (
            select(
                col(SayuPaperDecision.stock_code),
                col(SayuPaperDecision.action),
                col(SayuPaperDecision.score),
                col(SayuPaperDecision.created_at),
            )
            .where(col(SayuPaperDecision.account_id) == account_id)
            .order_by(col(SayuPaperDecision.id).desc())
            .limit(scan_limit)
        )
        rows = (await session.execute(stmt)).all()
        streaks: Dict[str, tuple[int, float]] = {}
        for code_raw, action_raw, score_raw, created_at in reversed(rows):
            if created_at is None or created_at < since:
                continue
            code = str(code_raw or "").strip()
            if not code:
                continue
            action = str(action_raw or "").strip().lower()
            score = float(score_raw) if score_raw is not None else 0.0
            if action == "hold":
                prev_cnt = streaks[code][0] if code in streaks else 0
                streaks[code] = (prev_cnt + 1, score)
            else:
                streaks.pop(code, None)
        return {code for code, (cnt, last_score) in streaks.items() if cnt >= min_holds and last_score < max_score}


# ============================================================
# Snapshot Repo
# ============================================================
class PaperSnapshotRepo:
    @classmethod
    @with_session
    async def append(
        cls,
        session: AsyncSession,
        account_id: int,
        trade_date: date,
        cash: float,
        position_value: float,
        total_equity: float,
        day_pnl: float = 0.0,
        day_pnl_pct: float = 0.0,
        total_pnl: float = 0.0,
        total_pnl_pct: float = 0.0,
        group_id: str = "",
        bot_id: str = "",
    ) -> SayuPaperSnapshot:
        snap = SayuPaperSnapshot(
            account_id=account_id,
            group_id=group_id,
            bot_id=bot_id,
            trade_date=trade_date,
            cash=cash,
            position_value=position_value,
            total_equity=total_equity,
            day_pnl=day_pnl,
            day_pnl_pct=day_pnl_pct,
            total_pnl=total_pnl,
            total_pnl_pct=total_pnl_pct,
        )
        session.add(snap)
        await session.flush()
        return snap

    @classmethod
    @with_session
    async def latest(cls, session: AsyncSession, account_id: int) -> Optional[SayuPaperSnapshot]:
        stmt = (
            select(SayuPaperSnapshot)
            .where(col(SayuPaperSnapshot.account_id) == account_id)
            .order_by(col(SayuPaperSnapshot.trade_date).desc())
            .limit(1)
        )
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_session
    async def list_range(
        cls,
        session: AsyncSession,
        account_id: int,
        since: Optional[date] = None,
    ) -> List[SayuPaperSnapshot]:
        stmt = (
            select(SayuPaperSnapshot)
            .where(col(SayuPaperSnapshot.account_id) == account_id)
            .order_by(col(SayuPaperSnapshot.trade_date).asc())
        )
        if since:
            stmt = stmt.where(col(SayuPaperSnapshot.trade_date) >= since)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def prev_before(
        cls,
        session: AsyncSession,
        account_id: int,
        trade_date: date,
    ) -> Optional[SayuPaperSnapshot]:
        """取 ``trade_date`` **之前**最近的一条快照（用于算 day_pnl 的基准）。"""
        stmt = (
            select(SayuPaperSnapshot)
            .where(
                and_(
                    col(SayuPaperSnapshot.account_id) == account_id,
                    col(SayuPaperSnapshot.trade_date) < trade_date,
                )
            )
            .order_by(col(SayuPaperSnapshot.trade_date).desc())
            .limit(1)
        )
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_session
    async def upsert_for_date(
        cls,
        session: AsyncSession,
        account_id: int,
        trade_date: date,
        cash: float,
        position_value: float,
        total_equity: float,
        day_pnl: float = 0.0,
        day_pnl_pct: float = 0.0,
        total_pnl: float = 0.0,
        total_pnl_pct: float = 0.0,
        group_id: str = "",
        bot_id: str = "",
    ) -> SayuPaperSnapshot:
        """按 ``(account_id, trade_date)`` 幂等写快照：已存在则更新，否则新建。

        表本身是 append-only（无唯一约束），同一天收盘快照若重跑一次会产生重复行；
        这里先查当天行，命中就原地更新，避免排行/复盘取到重复日的净值。
        """
        stmt = (
            select(SayuPaperSnapshot)
            .where(
                and_(
                    col(SayuPaperSnapshot.account_id) == account_id,
                    col(SayuPaperSnapshot.trade_date) == trade_date,
                )
            )
            .limit(1)
        )
        existing = (await session.execute(stmt)).scalars().first()
        if existing is not None:
            existing.cash = cash
            existing.position_value = position_value
            existing.total_equity = total_equity
            existing.day_pnl = day_pnl
            existing.day_pnl_pct = day_pnl_pct
            existing.total_pnl = total_pnl
            existing.total_pnl_pct = total_pnl_pct
            existing.created_at = datetime.now()
            session.add(existing)
            await session.flush()
            return existing
        snap = SayuPaperSnapshot(
            account_id=account_id,
            group_id=group_id,
            bot_id=bot_id,
            trade_date=trade_date,
            cash=cash,
            position_value=position_value,
            total_equity=total_equity,
            day_pnl=day_pnl,
            day_pnl_pct=day_pnl_pct,
            total_pnl=total_pnl,
            total_pnl_pct=total_pnl_pct,
        )
        session.add(snap)
        await session.flush()
        return snap

    @classmethod
    @with_session
    async def list_latest_all_accounts(cls, session: AsyncSession, limit: int = 20) -> List[SayuPaperSnapshot]:
        """跨盘排行：返回每个盘最新一条快照 + total_pnl_pct。"""
        subq = (
            select(
                col(SayuPaperSnapshot.account_id),
                func.max(col(SayuPaperSnapshot.trade_date)).label("max_date"),
            )
            .where(col(SayuPaperSnapshot.account_id) > 0)
            .group_by(col(SayuPaperSnapshot.account_id))
            .subquery()
        )
        stmt = (
            select(SayuPaperSnapshot)
            .join(
                subq,
                and_(
                    col(SayuPaperSnapshot.account_id) == subq.c.account_id,
                    col(SayuPaperSnapshot.trade_date) == subq.c.max_date,
                ),
            )
            .order_by(col(SayuPaperSnapshot.total_pnl_pct).desc())
            .limit(limit)
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())


# ============================================================
# Watchlist Repo（公开）
# ============================================================
class PaperWatchlistRepo:
    @classmethod
    @with_session
    async def add(
        cls,
        session: AsyncSession,
        account_id: int,
        user_id: str,
        stock_code: str,
        stock_name: str = "",
        secid: str = "",
        note: str = "",
        group_id: str = "",
        bot_id: str = "",
    ) -> SayuPaperWatchlist:
        # 同一盘同一股票已存在则覆盖（last writer wins）
        # 注意：lookup 必须走本方法的 session；不能跨会话调用带 @with_session 的 helper
        stmt = select(SayuPaperWatchlist).where(
            and_(
                col(SayuPaperWatchlist.account_id) == account_id,
                col(SayuPaperWatchlist.stock_code) == stock_code,
            )
        )
        result = await session.execute(stmt)
        existing = result.scalars().first()
        if existing:
            existing.user_id = user_id
            existing.stock_name = stock_name
            existing.secid = secid
            existing.note = note
            session.add(existing)
            await session.flush()
            return existing
        item = SayuPaperWatchlist(
            account_id=account_id,
            group_id=group_id,
            bot_id=bot_id,
            user_id=user_id,
            stock_code=stock_code,
            stock_name=stock_name,
            secid=secid,
            note=note,
        )
        session.add(item)
        await session.flush()
        return item

    @classmethod
    @with_session
    async def remove(cls, session: AsyncSession, account_id: int, stock_code: str) -> bool:
        from sqlalchemy import delete as _sa_delete

        stmt = _sa_delete(SayuPaperWatchlist).where(
            and_(
                col(SayuPaperWatchlist.account_id) == account_id,
                col(SayuPaperWatchlist.stock_code) == stock_code,
            )
        )
        result = await session.execute(stmt)
        await session.flush()
        return _rowcount(result) > 0

    @classmethod
    @with_session
    async def list_by_account(cls, session: AsyncSession, account_id: int) -> List[SayuPaperWatchlist]:
        stmt = (
            select(SayuPaperWatchlist)
            .where(col(SayuPaperWatchlist.account_id) == account_id)
            .order_by(col(SayuPaperWatchlist.created_at).desc())
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def list_codes(cls, session: AsyncSession, account_id: int) -> List[str]:
        stmt = select(col(SayuPaperWatchlist.stock_code)).where(col(SayuPaperWatchlist.account_id) == account_id)
        result = await session.execute(stmt)
        return [row[0] for row in result.all()]


# ============================================================
# AgentPool Repo（AI 私有）
# ============================================================
class PaperAgentPoolRepo:
    @classmethod
    @with_session
    async def get(
        cls,
        session: AsyncSession,
        account_id: int,
        stock_code: str,
    ) -> Optional[SayuPaperAgentPool]:
        stmt = select(SayuPaperAgentPool).where(
            and_(
                col(SayuPaperAgentPool.account_id) == account_id,
                col(SayuPaperAgentPool.stock_code) == stock_code,
            )
        )
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_session
    async def upsert(
        cls,
        session: AsyncSession,
        account_id: int,
        stock_code: str,
        stock_name: str = "",
        secid: str = "",
        reason: str = "",
        added_by: str = "ai",
        priority: int = 0,
        expires_at: Optional[datetime] = None,
        group_id: str = "",
        bot_id: str = "",
    ) -> SayuPaperAgentPool:
        # lookup 走本方法的 session，避免跨 @with_session 调用时 wrapper 把 session 当 cls
        stmt = select(SayuPaperAgentPool).where(
            and_(
                col(SayuPaperAgentPool.account_id) == account_id,
                col(SayuPaperAgentPool.stock_code) == stock_code,
            )
        )
        result = await session.execute(stmt)
        existing = result.scalars().first()
        if existing:
            existing.stock_name = stock_name
            existing.secid = secid
            existing.reason = reason
            existing.priority = priority
            existing.expires_at = expires_at
            session.add(existing)
            await session.flush()
            return existing
        item = SayuPaperAgentPool(
            account_id=account_id,
            group_id=group_id,
            bot_id=bot_id,
            stock_code=stock_code,
            stock_name=stock_name,
            secid=secid,
            reason=reason,
            added_by=added_by,
            priority=priority,
            expires_at=expires_at,
        )
        session.add(item)
        await session.flush()
        return item

    @classmethod
    @with_session
    async def remove(cls, session: AsyncSession, account_id: int, stock_code: str) -> bool:
        from sqlalchemy import delete as _sa_delete

        stmt = _sa_delete(SayuPaperAgentPool).where(
            and_(
                col(SayuPaperAgentPool.account_id) == account_id,
                col(SayuPaperAgentPool.stock_code) == stock_code,
            )
        )
        result = await session.execute(stmt)
        await session.flush()
        return _rowcount(result) > 0

    @classmethod
    @with_session
    async def list_codes(cls, session: AsyncSession, account_id: int) -> List[str]:
        """列出非过期的 AI 内部池股票代码"""
        now = datetime.now()
        stmt = select(col(SayuPaperAgentPool.stock_code)).where(
            and_(
                col(SayuPaperAgentPool.account_id) == account_id,
                # 未过期或无过期时间
                (col(SayuPaperAgentPool.expires_at).is_(None)) | (col(SayuPaperAgentPool.expires_at) > now),
            )
        )
        result = await session.execute(stmt)
        return [row[0] for row in result.all()]

    @classmethod
    @with_session
    async def list_by_account(cls, session: AsyncSession, account_id: int) -> List[SayuPaperAgentPool]:
        """列出非过期的 AI 内部池全量条目（含 name / priority / expires_at）。"""
        now = datetime.now()
        stmt = (
            select(SayuPaperAgentPool)
            .where(
                and_(
                    col(SayuPaperAgentPool.account_id) == account_id,
                    (col(SayuPaperAgentPool.expires_at).is_(None)) | (col(SayuPaperAgentPool.expires_at) > now),
                )
            )
            .order_by(col(SayuPaperAgentPool.priority).desc())
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def cleanup_expired(cls, session: AsyncSession) -> int:
        """清理过期项（全库）；返回删除条数"""
        from sqlalchemy import delete as _sa_delete

        now = datetime.now()
        stmt = _sa_delete(SayuPaperAgentPool).where(
            and_(
                col(SayuPaperAgentPool.expires_at).is_not(None),
                col(SayuPaperAgentPool.expires_at) <= now,
            )
        )
        result = await session.execute(stmt)
        await session.flush()
        return _rowcount(result)

    @classmethod
    @with_session
    async def cleanup_expired_for(cls, session: AsyncSession, account_id: int) -> int:
        """物理删除本盘下已过期的候选（refresh 每轮先调，让轮换真正腾出空间）。

        list_codes/list_by_account 只在读时过滤过期行，行仍留库；轮换逻辑要按
        created_at 排序淘汰最旧 auto 候选，必须先把过期行删掉再统计，否则计数偏高。
        """
        from sqlalchemy import delete as _sa_delete

        now = datetime.now()
        stmt = _sa_delete(SayuPaperAgentPool).where(
            and_(
                col(SayuPaperAgentPool.account_id) == account_id,
                col(SayuPaperAgentPool.expires_at).is_not(None),
                col(SayuPaperAgentPool.expires_at) <= now,
            )
        )
        result = await session.execute(stmt)
        await session.flush()
        return _rowcount(result)


# ============================================================
# Broadcast Target Repo
# ============================================================
class PaperBroadcastRepo:
    """播报目标：一个盘 → 任意多个群。

    ``add`` 是**幂等**的：Unique(account_id, bot_id, group_id) 命中时改为更新
    （重新启用 + 刷新 ws_bot_id / bot_self_id），而不是抛唯一约束异常——用户重复
    发一次「模拟盘推送添加」应该看到"已添加"，不是一堆报错。
    """

    @classmethod
    @with_session
    async def list_by_account(
        cls,
        session: AsyncSession,
        account_id: int,
        enabled_only: bool = False,
    ) -> List[SayuPaperBroadcastTarget]:
        stmt = select(SayuPaperBroadcastTarget).where(col(SayuPaperBroadcastTarget.account_id) == account_id)
        if enabled_only:
            stmt = stmt.where(col(SayuPaperBroadcastTarget.enabled) == 1)
        stmt = stmt.order_by(col(SayuPaperBroadcastTarget.id).asc())
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def list_by_group(
        cls,
        session: AsyncSession,
        group_id: str,
        enabled_only: bool = True,
    ) -> List[SayuPaperBroadcastTarget]:
        """某个群订阅了哪些盘（「模拟盘推送列表」在群里查用）。"""
        stmt = select(SayuPaperBroadcastTarget).where(col(SayuPaperBroadcastTarget.group_id) == group_id)
        if enabled_only:
            stmt = stmt.where(col(SayuPaperBroadcastTarget.enabled) == 1)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def add(
        cls,
        session: AsyncSession,
        account_id: int,
        bot_id: str,
        group_id: str,
        *,
        bot_self_id: str = "",
        ws_bot_id: str = "",
        real_bot_id: str = "",
        created_by: Optional[str] = None,
    ) -> SayuPaperBroadcastTarget:
        raw_bot = (bot_id or "").strip()
        raw_real = (real_bot_id or "").strip()
        norm_bot = platform_family(raw_bot or raw_real)
        norm_real = raw_real or (raw_bot if ":" in raw_bot else "")
        stmt = select(SayuPaperBroadcastTarget).where(
            and_(
                col(SayuPaperBroadcastTarget.account_id) == account_id,
                col(SayuPaperBroadcastTarget.bot_id) == norm_bot,
                col(SayuPaperBroadcastTarget.group_id) == group_id,
            )
        )
        existing = (await session.execute(stmt)).scalars().first()
        if existing is None and raw_bot and raw_bot != norm_bot:
            legacy_stmt = select(SayuPaperBroadcastTarget).where(
                and_(
                    col(SayuPaperBroadcastTarget.account_id) == account_id,
                    col(SayuPaperBroadcastTarget.bot_id) == raw_bot,
                    col(SayuPaperBroadcastTarget.group_id) == group_id,
                )
            )
            existing = (await session.execute(legacy_stmt)).scalars().first()
            if existing is not None:
                existing.bot_id = norm_bot
        if existing is not None:
            existing.enabled = 1
            # 重发命令时顺手补齐路由字段（迁移种子留空的那些就是靠这个补上的）
            if ws_bot_id:
                existing.ws_bot_id = ws_bot_id
            if bot_self_id:
                existing.bot_self_id = bot_self_id
            if norm_real:
                existing.real_bot_id = norm_real
            session.add(existing)
            await session.flush()
            return existing
        item = SayuPaperBroadcastTarget(
            account_id=account_id,
            bot_id=norm_bot,
            real_bot_id=norm_real,
            bot_self_id=bot_self_id,
            ws_bot_id=ws_bot_id,
            group_id=group_id,
            enabled=1,
            created_by=created_by,
        )
        session.add(item)
        await session.flush()
        return item

    @classmethod
    async def add_from_event(
        cls,
        account_id: int,
        ev: Event,
        *,
        group_id: Optional[str] = None,
    ) -> Optional[SayuPaperBroadcastTarget]:
        """从实时 ``Event`` 提取四段播报路由字段并幂等入库。"""
        gid = (group_id if group_id is not None else str(ev.group_id or "")).strip()
        if not gid:
            return None
        return await cls.add(
            account_id,
            bot_id=ev.bot_id or "",
            group_id=gid,
            bot_self_id=ev.bot_self_id or "",
            ws_bot_id=ev.WS_BOT_ID or "",
            real_bot_id=ev.real_bot_id or ev.bot_id or "",
            created_by=str(ev.user_id),
        )

    @classmethod
    @with_session
    async def remove(
        cls,
        session: AsyncSession,
        account_id: int,
        group_id: str,
        bot_id: str = "",
    ) -> int:
        """删除播报目标。``bot_id`` 留空表示删该群下该盘的所有 bot 记录。"""
        from sqlalchemy import delete as _sa_delete

        conds = [
            col(SayuPaperBroadcastTarget.account_id) == account_id,
            col(SayuPaperBroadcastTarget.group_id) == group_id,
        ]
        if bot_id:
            conds.append(col(SayuPaperBroadcastTarget.bot_id) == bot_id)
        result = await session.execute(_sa_delete(SayuPaperBroadcastTarget).where(and_(*conds)))
        await session.flush()
        return _rowcount(result)

    @classmethod
    @with_session
    async def set_enabled(
        cls,
        session: AsyncSession,
        target_id: int,
        enabled: int,
    ) -> bool:
        stmt = select(SayuPaperBroadcastTarget).where(col(SayuPaperBroadcastTarget.id) == target_id)
        item = (await session.execute(stmt)).scalars().first()
        if item is None:
            return False
        item.enabled = 1 if enabled else 0
        session.add(item)
        await session.flush()
        return True


# ============================================================
# 策略参数解析（strategy_params JSON → dict）
# ============================================================
def parse_strategy_params(raw: str) -> Dict[str, Any]:
    """把 ``account.strategy_params`` 解析成 dict；非法 JSON 返回空 dict。

    刻意不在这里 merge 默认参数——那是策略注册表的职责（它才知道默认值和类型）。
    """
    text = (raw or "").strip()
    if not text or text == "{}":
        return {}
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k): v for k, v in parsed.items()}


__all__ = [
    "DEFAULT_ACCOUNT_NAME",
    "DEFAULT_STRATEGY_ID",
    "PaperAccountRepo",
    "PaperPositionRepo",
    "PaperTradeRepo",
    "PaperDecisionRepo",
    "PaperSnapshotRepo",
    "PaperWatchlistRepo",
    "PaperAgentPoolRepo",
    "PaperBroadcastRepo",
    "parse_strategy_params",
]
