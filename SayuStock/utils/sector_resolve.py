"""把用户输入的行业/概念名对上板块菜单，并复用大盘 hotmap 组装云图。

行业云图：成分代码优先仓库内申万三级表，缺表再走 board_members 30 天缓存。
概念云图：成分代码走 board_members 单请求缓存（常规 24 小时 / 动态 60 分钟）。
行情统一复用大盘 hotmap，仅在名单/热图失败或交集为空时回退 board 成分行情。
"""

from __future__ import annotations

import json
import time
import asyncio
from typing import Literal
from pathlib import Path
from weakref import WeakValueDictionary
from datetime import datetime
from tempfile import NamedTemporaryFile
from dataclasses import replace
from collections.abc import AsyncIterator

import aiofiles

from gsuid_core.logger import logger

from .market import MarketDataPort, get_market, is_market_error
from .constant import ErroText, chinese_stocks
from .stock.utils import get_file
from .market.enums import BoardKind
from .market.errors import MarketError
from .market.models import BoardRow, BoardSnapshot
from .market.adapters._base import BJ_CODE_PREFIXES

_QUERY_TAILS = ("云图", "板块", "行业", "概念")
_LEVEL_TAILS = ("Ⅲ", "Ⅱ", "III", "II")
_INDUSTRY_L1 = frozenset(info["industry_l1"] for info in chinese_stocks.values() if info["industry_l1"] != "未知")
# 行业成分几乎不变（30 天）；常规概念 24 小时，动态/规则概念 60 分钟
INDUSTRY_MEMBER_CACHE_MINUTES = 30 * 24 * 60
CONCEPT_MEMBER_CACHE_MINUTES = 24 * 60
DYNAMIC_CONCEPT_MEMBER_CACHE_MINUTES = 60
# 超过上限说明 hotmap 本身异常残缺，直接回退 board() 而非大批量补价
_MAX_HOTMAP_BACKFILL = 300
_member_mem: dict[tuple[Literal["industry", "concept"], str], tuple[float, list[str]]] = {}
_member_locks: WeakValueDictionary[
    tuple[asyncio.AbstractEventLoop, Literal["industry", "concept"], str], asyncio.Lock
] = WeakValueDictionary()


def _strip_known_tails(text: str, tails: tuple[str, ...]) -> str:
    stripped = text.strip()
    changed = True
    while changed:
        changed = False
        for tail in tails:
            if len(stripped) > len(tail) and stripped.endswith(tail):
                stripped = stripped[: -len(tail)].strip()
                changed = True
                break
    return stripped


def normalize_sector_query(query: str) -> str:
    text = _strip_known_tails(query.strip(), _QUERY_TAILS)
    text = _strip_known_tails(text, _LEVEL_TAILS)
    return text.casefold()


def match_sector_menu(query: str, menu: dict[str, str]) -> tuple[str, str] | None:
    """返回 (菜单原名, 板块代码)；精确名优先于「水泥制品」这类前缀扩展。"""
    raw = query.strip()
    if not raw:
        return None

    probes = [raw, raw.upper()]
    stripped = _strip_known_tails(raw, _QUERY_TAILS)
    if stripped and stripped not in probes:
        probes.append(stripped)
        probes.append(stripped.upper())

    for probe in probes:
        if probe in menu:
            return probe, menu[probe]
        probe_upper = probe.upper()
        for name, code in menu.items():
            if name.upper() == probe_upper:
                return name, code

    needle = normalize_sector_query(raw)
    if not needle:
        return None

    ranked: list[tuple[int, int, int, str, str]] = []
    for name, code in menu.items():
        key = normalize_sector_query(name)
        if not key:
            continue
        # 前缀模糊时优先申万一级，避免「医药」落到「医药商业」
        l1_penalty = 0 if name in _INDUSTRY_L1 else 1
        if key == needle:
            ranked.append((0, 0, len(name), name, code))
        elif key.startswith(needle):
            ranked.append((1, l1_penalty, len(name), name, code))
        elif needle in key:
            ranked.append((2, l1_penalty, len(name), name, code))
    if not ranked:
        return None
    ranked.sort()
    best = ranked[0]
    return best[3], best[4]


def _codes_by_industry_name(needle: str, *, normalize_fields: bool) -> list[str] | None:
    """三级行业命中取并集，不逐级早退。

    上游表一旦被污染出伪 l1 小簇（f100 细分名灌进 industry_l1），逐级早退
    会让 2 只伪命中遮蔽 188 只真实 l2 成分；并集下污染行通常也被其自身
    l2 覆盖，结果自愈。
    """

    def _eq(value: str) -> bool:
        if normalize_fields:
            return normalize_sector_query(value) == needle
        return value == needle

    levels = (
        [code for code, info in chinese_stocks.items() if _eq(info["industry_l1"])],
        [code for code, info in chinese_stocks.items() if _eq(info["industry_l2"])],
        [code for code, info in chinese_stocks.items() if "industry_l3" in info and _eq(info["industry_l3"])],
    )
    hit = [codes for codes in levels if codes]
    if len(hit) > 1:
        logger.warning(f"[SayuStock] 行业名 {needle!r} 命中多个级别，成分已并集（上游表可能存在脏行业字段）")
    merged = list(dict.fromkeys(code for codes in hit for code in codes))
    return merged or None


def local_industry_member_codes(canonical_name: str) -> list[str] | None:
    """申万一/二/三级用仓库内 chinese_stocks，不打东财成分接口。"""
    exact = _codes_by_industry_name(canonical_name, normalize_fields=False)
    if exact is not None:
        return exact
    needle = normalize_sector_query(canonical_name)
    if not needle:
        return None
    return _codes_by_industry_name(needle, normalize_fields=True)


def _codes_from_payload(payload: object) -> list[str] | None:
    if not isinstance(payload, dict):
        return None
    if "codes" not in payload:
        return None
    raw_codes = payload["codes"]
    if not isinstance(raw_codes, list):
        return None
    codes = [item for item in raw_codes if isinstance(item, str) and item]
    if not codes:
        return None
    return codes


def _ttl_minutes(kind: Literal["industry", "concept"], *, is_dynamic: bool) -> int:
    if kind == "industry":
        return INDUSTRY_MEMBER_CACHE_MINUTES
    return DYNAMIC_CONCEPT_MEMBER_CACHE_MINUTES if is_dynamic else CONCEPT_MEMBER_CACHE_MINUTES


def _cache_bucket(kind: Literal["industry", "concept"]) -> str:
    return "industry-members" if kind == "industry" else "concept-members"


async def _read_member_cache(
    kind: Literal["industry", "concept"],
    bk_code: str,
) -> tuple[list[str], float] | None:
    file_path = get_file(_cache_bucket(kind), "json", bk_code)
    if not file_path.exists():
        return None
    try:
        async with aiofiles.open(file_path, mode="r", encoding="utf-8") as f:
            payload: object = json.loads(await f.read())
        mtime = file_path.stat().st_mtime
    except (OSError, json.JSONDecodeError) as error:
        logger.warning(f"[SayuStock] 读取板块成分缓存失败 {file_path.name}: {error}")
        return None
    codes = _codes_from_payload(payload)
    if codes is None:
        return None
    is_dynamic = bool(payload["is_dynamic"]) if isinstance(payload, dict) and "is_dynamic" in payload else False
    ttl_seconds = _ttl_minutes(kind, is_dynamic=is_dynamic) * 60.0
    age_seconds = (datetime.now() - datetime.fromtimestamp(mtime)).total_seconds()
    if age_seconds >= ttl_seconds:
        return None
    return codes, min(ttl_seconds, max(ttl_seconds - age_seconds, 1.0))


def _atomic_write_text(file_path: Path, body: str) -> None:
    file_path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=file_path.parent,
        prefix=".members-",
        delete=False,
    ) as tmp:
        staged = Path(tmp.name)
        try:
            tmp.write(body)
            tmp.close()
            staged.replace(file_path)
        finally:
            staged.unlink(missing_ok=True)


async def _write_member_cache(
    kind: Literal["industry", "concept"],
    bk_code: str,
    codes: list[str],
    *,
    is_dynamic: bool,
) -> None:
    file_path = get_file(_cache_bucket(kind), "json", bk_code)
    body = json.dumps({"codes": codes, "is_dynamic": is_dynamic}, ensure_ascii=False, indent=2)
    try:
        await asyncio.to_thread(_atomic_write_text, file_path, body)
    except OSError as error:
        logger.warning(f"[SayuStock] 写入板块成分缓存失败 {file_path.name}: {error}")


async def load_board_member_codes(
    bk_code: str,
    *,
    kind: Literal["industry", "concept"] = "industry",
) -> list[str] | str:
    """加载板块成分代码列表；优先内存与本地文件缓存，未命中走 board_members。"""
    cache_key = (kind, bk_code)
    now = time.monotonic()
    if cache_key in _member_mem:
        expires_at, cached_codes = _member_mem[cache_key]
        if now < expires_at:
            return cached_codes
        del _member_mem[cache_key]

    # 同板块并发冷启动只发一次远端请求并串行落盘
    lock_key = (asyncio.get_running_loop(), kind, bk_code)
    lock = _member_locks.setdefault(lock_key, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        if cache_key in _member_mem:
            expires_at, cached_codes = _member_mem[cache_key]
            if now < expires_at:
                return cached_codes
            del _member_mem[cache_key]

        disk_hit = await _read_member_cache(kind, bk_code)
        if disk_hit is not None:
            codes, remaining = disk_hit
            _member_mem[cache_key] = (now + remaining, codes)
            return codes

        members = await get_market().board_members(bk_code)
        if is_market_error(members):
            return members.message
        codes = [code for code in members.codes if code]
        if not codes:
            return ErroText["notData"]
        ttl_seconds = _ttl_minutes(kind, is_dynamic=members.is_dynamic) * 60.0
        _member_mem[cache_key] = (time.monotonic() + ttl_seconds, codes)
        await _write_member_cache(kind, bk_code, codes, is_dynamic=members.is_dynamic)
        return codes


def filter_snapshot_by_codes(
    snap: BoardSnapshot,
    codes: list[str],
    title: str,
    *,
    kind: BoardKind | None = None,
) -> BoardSnapshot | str:
    wanted = frozenset(codes)
    rows = tuple(row for row in snap.rows if row.code in wanted)
    if not rows:
        return ErroText["notData"]
    return BoardSnapshot(
        kind=kind if kind is not None else snap.kind,
        title=title,
        rows=rows,
        provider=snap.provider,
    )


async def _iter_sector_menus(
    kind: Literal["industry", "concept"],
) -> AsyncIterator[tuple[str, dict[str, str] | MarketError]]:
    """按板块源链逐个取菜单。命中一份不含目标名字的菜单时，继续问下一个源。"""
    from .market.provider_registry import ConfigurableEquityMarket
    from .market.adapters.composite import CompositeMarketData

    port = get_market()
    equity = port.equity if isinstance(port, CompositeMarketData) else port
    if isinstance(equity, ConfigurableEquityMarket):
        async for pid, menu in equity.iter_sector_menus(kind):
            yield pid, menu
        return
    yield "market", await port.sector_menu(kind)


def _a_share_exchange_symbol(code: str) -> str | None:
    """6 位 A 股纯代码 → 交易所符号（sh/sz/bj）；B 股等非 A 股返回 None。"""
    if len(code) != 6 or not code.isdigit():
        return None
    if code.startswith(("60", "68")):
        return f"sh{code}"
    if code.startswith(("00", "30")):
        return f"sz{code}"
    if code.startswith(BJ_CODE_PREFIXES):
        return f"bj{code}"
    return None


def _merge_provider(primary: str | None, extra: str | None) -> str | None:
    parts: list[str] = []
    for raw in (primary, extra):
        if not raw:
            continue
        for item in raw.split(","):
            pid = item.strip()
            if pid and pid not in parts:
                parts.append(pid)
    return ",".join(parts) if parts else None


async def _backfill_hotmap_rows(
    port: MarketDataPort,
    snap: BoardSnapshot,
    codes: list[str],
    *,
    label: str,
    title: str,
) -> tuple[BoardSnapshot, bool]:
    """用 batch_quotes 补齐 hotmap 约 5% 加密行造成的缺失成分。

    返回 (补齐后的快照, 缺口是否超过上限需回退 board)。
    """
    present = {row.code for row in snap.rows}
    missing_pairs: list[tuple[str, str]] = []
    for code in dict.fromkeys(codes):
        if code in present:
            continue
        sym = _a_share_exchange_symbol(code)
        if sym is not None:
            missing_pairs.append((code, sym))
    if not missing_pairs:
        return snap, False
    if len(missing_pairs) > _MAX_HOTMAP_BACKFILL:
        logger.warning(f"[SayuStock] {label} {title} 热图缺口过大({len(missing_pairs)} 只)，改拉成分行情")
        return snap, True

    quotes = await port.batch_quotes([sym for _, sym in missing_pairs])
    if is_market_error(quotes):
        logger.warning(f"[SayuStock] {label} {title} 缺失 {len(missing_pairs)} 只成分补齐失败: {quotes.message}")
        return snap, False

    extra_rows: list[BoardRow] = []
    provider = snap.provider
    for code, sym in missing_pairs:
        if sym not in quotes:
            continue
        q = quotes[sym]
        if q.change_pct is None or q.market_cap is None or q.market_cap <= 0:
            continue
        info = chinese_stocks[code] if code in chinese_stocks else None
        is_untraded = (
            (q.open is None or q.open <= 0)
            and (q.volume is None or q.volume <= 0)
            and (q.amount is None or q.amount <= 0)
        )
        if is_untraded and info is None:
            # 剔除未上市/退市占位行（如 688688 蚂蚁集团：不在上市表且零开盘零成交）
            continue
        name = info["name"] if info is not None else (q.symbol.name or code)
        industry = info["industry_l1"] if info is not None else (q.industry or "-")
        extra_rows.append(
            BoardRow(
                code=code,
                name=name,
                price=q.price,
                change_pct=q.change_pct,
                amount=q.amount,
                market_cap=q.market_cap,
                industry=industry,
                lead_name=None,
                lead_change_pct=None,
            )
        )
        provider = _merge_provider(provider, q.provider)

    if not extra_rows:
        logger.warning(f"[SayuStock] {label} {title} 批量补齐无可用市值/涨跌幅（仍缺 {len(missing_pairs)} 只）")
        return snap, False
    unfilled = len(missing_pairs) - len(extra_rows)
    if unfilled > 0:
        logger.info(f"[SayuStock] {label} {title} 已补齐 {len(extra_rows)}/{len(missing_pairs)} 只热图缺失成分")
    return (
        BoardSnapshot(
            kind=snap.kind,
            title=snap.title,
            rows=(*snap.rows, *extra_rows),
            provider=provider,
        ),
        False,
    )


async def resolve_sector_match(
    kind: Literal["industry", "concept"],
    query: str,
) -> tuple[str, str] | str:
    """返回 (菜单名, 板块代码)，或给用户的错误文案。"""
    errors: list[str] = []
    saw_menu = False
    async for pid, menu in _iter_sector_menus(kind):
        if is_market_error(menu):
            if menu.code != "unsupported":
                errors.append(f"{pid}: {menu.message}")
            continue
        saw_menu = True
        matched = match_sector_menu(query, menu)
        if matched is not None:
            return matched
        logger.info(f"[SayuStock] 板块菜单 {pid} 不含 {query!r}，继续下一源")
    if errors and not saw_menu:
        return "；".join(errors)
    return ErroText["typemap"]


async def fetch_board_from_hotmap(
    kind: Literal["industry", "concept"],
    query: str,
) -> tuple[str, BoardSnapshot | str]:
    """成分名单（本地或数据中心缓存）∩ 大盘 hotmap，不并发拉个股。

    名单、热图失败或交集为空（如非 A 股概念 B 股）时回退板块成分行情。
    """
    port = get_market()
    matched = await resolve_sector_match(kind, query)
    if isinstance(matched, str):
        return query.strip(), matched
    name, bk_code = matched
    board_kind = BoardKind.INDUSTRY if kind == "industry" else BoardKind.CONCEPT
    label = "行业云图" if kind == "industry" else "概念云图"

    codes: list[str] | None = local_industry_member_codes(name) if kind == "industry" else None
    member_err: str | None = None
    if codes is None:
        loaded = await load_board_member_codes(bk_code, kind=kind)
        if isinstance(loaded, str):
            member_err = loaded
        else:
            codes = loaded

    if codes is None:
        logger.warning(f"[SayuStock] {label}成分名单失败，改拉成分行情: {member_err}")
        snap = await port.board(bk_code, limit=None, sort_asc=False)
        if is_market_error(snap):
            return name, f"{member_err}；成分行情：{snap.message}"
        return name, replace(snap, kind=board_kind, title=name)

    hot = await port.hotmap()
    if is_market_error(hot):
        logger.warning(f"[SayuStock] {label}热力图失败，改拉成分行情: {hot.message}")
        snap = await port.board(bk_code, limit=None, sort_asc=False)
        if is_market_error(snap):
            return name, f"{hot.message}；成分行情：{snap.message}"
        return name, replace(snap, kind=board_kind, title=name)

    filtered = filter_snapshot_by_codes(hot, codes, title=name, kind=board_kind)
    if isinstance(filtered, str):
        # 交集为空（如 B 股等非 A 股概念）时回退板块成分行情
        logger.warning(f"[SayuStock] {label}热力图交集为空，改拉成分行情: {name}({bk_code})")
        snap = await port.board(bk_code, limit=None, sort_asc=False)
        if is_market_error(snap):
            return name, filtered if snap.code == "unsupported" else snap.message
        return name, replace(snap, kind=board_kind, title=name)
    filled, need_fallback = await _backfill_hotmap_rows(port, filtered, codes, label=label, title=name)
    if need_fallback:
        snap = await port.board(bk_code, limit=None, sort_asc=False)
        if not is_market_error(snap):
            return name, replace(snap, kind=board_kind, title=name)
    return name, filled


async def fetch_industry_from_hotmap(query: str) -> tuple[str, BoardSnapshot | str]:
    return await fetch_board_from_hotmap("industry", query)


async def fetch_named_board(
    kind: Literal["industry", "concept"],
    query: str,
) -> tuple[str, BoardSnapshot | str]:
    return await fetch_board_from_hotmap(kind, query)
