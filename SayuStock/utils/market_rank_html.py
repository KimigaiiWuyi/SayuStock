"""Presentation adapter for daily trading volume / turnover rankings."""

from __future__ import annotations

from collections.abc import Sequence

from .utils import number_to_chinese
from .market import RankBy, RankRow, DisplayItem, RankSnapshot
from .warn_box import Failure
from .market.display import source_footer
from ..render.holdings import SINGLE_WIDTH, holdings_html
from ..render.card_widgets import (
    Card,
    QuoteRow,
    tone,
    row_spark,
    price_text,
    signed_pct,
    mood_number,
    heat_card_bg,
)

PAGE_W = SINGLE_WIDTH
DOUBLE_RANK_WIDTH = 1240
TWO_COLUMNS_FROM = 16
SPARK_W = 100.0
SPARK_H = 42.0

_BOARD_LIST_SCOPES = frozenset({"行业板块", "概念板块", "地域板块"})
_SHARE_UNIT_SCOPES = frozenset({"港股", "美股", "中概股", "中国概念股"})


def rank_page_width(row_count: int) -> int:
    return DOUBLE_RANK_WIDTH if row_count >= TWO_COLUMNS_FROM else SINGLE_WIDTH


def is_board_list_scope(scope: str | None) -> bool:
    return (scope or "") in _BOARD_LIST_SCOPES


def _uses_share_unit(scope: str | None, unit_hint: str) -> bool:
    return (scope or "") in _SHARE_UNIT_SCOPES and unit_hint.strip() == "股"


def volume_in_lots(volume: float | None, *, unit_hint: str = "") -> float | None:
    """将新浪「股」口径换算为 A 股常用「手」；东财 clist 原值已是手。"""
    if volume is None or volume < 0:
        return None
    return volume / 100.0 if unit_hint.strip() == "股" else volume


def format_rank_amount(amount: float | None) -> str:
    if amount is None or amount < 0:
        return ""
    return number_to_chinese(amount)


def format_rank_volume(
    volume: float | None,
    *,
    unit_hint: str = "",
    scope: str | None = None,
) -> str:
    if volume is None or volume < 0:
        return ""
    if _uses_share_unit(scope, unit_hint):
        return f"{number_to_chinese(volume)}股"
    lots = volume_in_lots(volume, unit_hint=unit_hint)
    if lots is None:
        return ""
    return f"{number_to_chinese(lots)}手"


def rank_average_change(rows: Sequence[RankRow]) -> float | None:
    changes = [r.change_pct for r in rows if r.change_pct is not None]
    return sum(changes) / len(changes) if changes else None


def rank_scope_title(scope: str | None, *, is_volume: bool) -> str:
    suffix = "成交量榜" if is_volume else "成交额榜"
    clean = (scope or "").strip()
    if not clean or clean == "沪深A":
        return f"沪深A股{suffix}"
    return f"{clean}{suffix}"


def _is_volume_rank(rank_by: str) -> bool:
    return rank_by == RankBy.VOLUME.value


def _display_code(code: str) -> str:
    # 过滤新浪内部节点代码（new_*/gn_*/hangye_*），避免把内部键印到图上
    if not code or code.startswith(("new_", "gn_", "hangye_")):
        return ""
    return code


def _lead_label(item: RankRow) -> str:
    if not item.lead_name:
        return ""
    if item.lead_change_pct is not None:
        return f"领涨 {item.lead_name} {item.lead_change_pct:+.2f}%"
    return f"领涨 {item.lead_name}"


def _rank_row(
    item: RankRow,
    *,
    is_volume: bool,
    is_board_list: bool,
    scope: str | None,
    unit_hint: str,
    two_columns: bool,
    sparklines: dict[str, str] | None,
) -> QuoteRow:
    amount_val = item.amount if item.amount is not None else (None if is_volume else item.metric)
    volume_val = item.volume if item.volume is not None else (item.metric if is_volume else None)
    amount_text = format_rank_amount(amount_val)
    volume_text = format_rank_volume(volume_val, unit_hint=unit_hint, scope=scope)

    if is_volume:
        weight_label = "成交量"
        weight = volume_text
    else:
        weight_label = "成交额"
        weight = amount_text

    code_text = "" if is_board_list else _display_code(item.code)
    tag = _lead_label(item) if is_board_list else (item.sector or "")

    # 双列模式把代码挪到首行副标，给次行换手与量额留出空间避免截断
    if two_columns:
        market = " · ".join(part for part in (code_text, tag) if part)
        parts: list[str] = []
    else:
        market = tag
        parts = [code_text] if code_text else []
    if item.turnover_pct is not None:
        parts.append(f"换 {item.turnover_pct:.2f}%")
    if is_volume and amount_text:
        parts.append(f"额 {amount_text}")
    elif not is_volume and volume_text:
        parts.append(f"量 {volume_text}")

    return QuoteRow(
        name=item.name or item.code,
        details=" · ".join(parts),
        price=price_text(item.price),
        change=signed_pct(item.change_pct),
        tone=tone(item.change_pct),
        market=market,
        spark=row_spark(sparklines, item.code, item.name),
        weight=weight,
        bg=heat_card_bg(item.change_pct, angle=105),
        rank=item.rank,
        weight_label=weight_label,
    )


def _rank_subtitle(snapshot: RankSnapshot, *, is_volume: bool) -> str:
    rows = snapshot.rows
    changes = [r.change_pct for r in rows if r.change_pct is not None]
    parts = [f"TOP {len(rows)}"]
    if changes:
        rise = sum(c > 0 for c in changes)
        fall = sum(c < 0 for c in changes)
        flat = len(changes) - rise - fall
        parts.append(f"涨 {rise} / 平 {flat} / 跌 {fall}")
    if is_volume:
        if _uses_share_unit(snapshot.scope, snapshot.unit_hint):
            raw_values = [
                val for r in rows if (val := (r.volume if r.volume is not None else r.metric)) is not None and val >= 0
            ]
            if raw_values:
                parts.append(f"合计成交量 {number_to_chinese(sum(raw_values))}股")
        else:
            vol_values = [
                lots
                for r in rows
                if (
                    lots := volume_in_lots(
                        r.volume if r.volume is not None else r.metric,
                        unit_hint=snapshot.unit_hint,
                    )
                )
                is not None
            ]
            if vol_values:
                parts.append(f"合计成交量 {number_to_chinese(sum(vol_values))}手")
    else:
        amt_values = [
            val for r in rows if (val := (r.amount if r.amount is not None else r.metric)) is not None and val >= 0
        ]
        if amt_values:
            parts.append(f"合计成交额 {number_to_chinese(sum(amt_values))}")
    return " · ".join(parts)


def build_market_rank_html(
    *,
    snapshot: RankSnapshot,
    index_items: Sequence[DisplayItem],
    sparklines: dict[str, str] | None = None,
    sources: Sequence[str | None] = (),
    failures: Sequence[Failure] = (),
) -> str:
    is_volume = _is_volume_rank(snapshot.rank_by)
    board_list = is_board_list_scope(snapshot.scope)
    rows = snapshot.rows
    average = rank_average_change(rows)
    eyebrow = "当日板块成交排行" if board_list else "当日成交排行"
    title = rank_scope_title(snapshot.scope, is_volume=is_volume)
    if board_list:
        section_title = "板块成交量排行" if is_volume else "板块成交额排行"
    else:
        section_title = "成交量排行" if is_volume else "成交额排行"
    section_note = "当日分时 · 按成交量降序" if is_volume else "当日分时 · 按成交额降序"
    warning_title = f"⚠ {len(failures)}/{len(rows)} 只分时走势获取失败（已保留榜单行情）" if failures else ""
    two_columns = len(rows) >= TWO_COLUMNS_FROM
    return holdings_html(
        eyebrow=eyebrow,
        title=title,
        subtitle=_rank_subtitle(snapshot, is_volume=is_volume),
        average=average,
        title_num=mood_number(average),
        cards=[
            Card(
                i.name,
                price_text(i.price),
                signed_pct(i.change_pct),
                tone(i.change_pct),
                bg=heat_card_bg(i.change_pct, angle=120),
            )
            for i in index_items
        ],
        rows=[
            _rank_row(
                row,
                is_volume=is_volume,
                is_board_list=board_list,
                scope=snapshot.scope,
                unit_hint=snapshot.unit_hint,
                two_columns=two_columns,
                sparklines=sparklines,
            )
            for row in rows
        ],
        section_title=section_title,
        section_note=section_note,
        source=source_footer(snapshot.provider, *sources, *(i.provider for i in index_items)),
        width=rank_page_width(len(rows)),
        two_columns=two_columns,
        failures=failures,
        warning_title=warning_title,
    )
