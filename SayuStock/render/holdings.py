"""The shared holdings layout; watchlist and fund supply their own row semantics."""

from __future__ import annotations

from collections.abc import Sequence

from .templates import render_template
from .card_widgets import Card, QuoteRow, tone, mood_uri, footer_uri, signed_pct
from ..utils.warn_box import Failure, failure_lines

PAD = 24
SINGLE_WIDTH, DOUBLE_WIDTH = 680, 1130
MOOD_WIDTH, MOOD_HEIGHT = 792, 250


def holdings_html(
    *,
    eyebrow: str,
    title: str,
    subtitle: str,
    average: float | None,
    title_num: str,
    cards: list[Card],
    rows: list[QuoteRow],
    section_title: str,
    section_note: str,
    source: str,
    width: int,
    two_columns: bool = False,
    failures: Sequence[Failure] = (),
    warning_title: str = "",
    right_rows: Sequence[QuoteRow] | None = None,
    column_headers: Sequence[tuple[str, str]] = (),
    summary_label: str = "平均涨跌",
) -> str:
    split = (len(rows) + 1) // 2
    mood_width = width - 2 * PAD
    if right_rows is not None:
        columns: tuple[list[QuoteRow], ...] = (rows, list(right_rows))
        empty = not rows and not right_rows
    else:
        columns = (rows[:split], rows[split:]) if two_columns else (rows,)
        empty = not rows
    return render_template(
        "holdings.html",
        eyebrow=eyebrow,
        title=title,
        subtitle=subtitle,
        summary=signed_pct(average) if average is not None else "",
        summary_tone=tone(average),
        summary_label=summary_label,
        mood=mood_uri(title_num),
        mood_width=mood_width,
        mood_height=round(mood_width * MOOD_HEIGHT / MOOD_WIDTH, 2),
        cards=cards,
        card_sparklines=any(card.spark for card in cards),
        columns=columns,
        column_headers=tuple(column_headers),
        empty=empty,
        section_title=section_title,
        section_note=section_note,
        source=source,
        brand=footer_uri(),
        width=width,
        warning_lines=failure_lines(failures, per_line=2),
        warning_title=warning_title,
    )
