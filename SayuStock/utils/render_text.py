"""图表数据 → 文字 —— 给**看不到图**的 AI 用。

## 为什么必须有这个模块

插件的输出主体是图片，但并非所有模型都有视觉能力。对看不到图的 AI 来说，
``ai_return`` 的这段文字**就是它拿到的全部信息**。所以这里的原则是：

> **图上画了什么，文字里就必须有什么。**

历史上这层只吐最近 10 根 K 线的 OHLC —— 图上画着 MA / BOLL / BBI / KDJ / RSI /
MACD / CMF，AI 一个都拿不到，等于让它裸看 K 线数字瞎猜。对比图更是连刚修好的
「区间最大涨幅/回撤」都没进文字。

指标一律走 ``utils/indicators.py``（图表画的是同一份），所以文字与图**不会漂**。

新增图表元素时，请同步在这里补上对应文字，并在 ``test/test_render_text.py`` 加断言。
"""

from typing import Any, cast
from datetime import date

import pandas as pd

from .indicators import swing_stats, normalize_pct, compute_indicators
from .time_range import get_session_anchor_date
from .render_data import IpoCalendarRow, IpoCalendarRenderData
from .market.enums import IpoStage, AssetClass
from .market.models import Quote, KlineSeries, BoardSnapshot, IntradaySeries
from .market.convert.dataframe import kline_to_df

__all__ = [
    "cloudmap_text",
    "compare_text",
    "ipo_calendar_text",
    "kline_text",
    "single_stock_text",
]

# 东财 K 线接口的周期码 → 中文名
PERIOD_NAMES = {
    "5": "5分钟",
    "15": "15分钟",
    "30": "30分钟",
    "60": "60分钟",
    "100": "K线",
    "101": "日K",
    "102": "周K",
    "103": "月K",
    "104": "季K",
    "105": "半年K",
    "106": "年K",
}


def _fmt(value: object, digits: int = 2, suffix: str = "") -> str:
    """数值 → 字符串；None（指标数据不足）显示为 N/A 而不是 0，避免 AI 误读。"""
    if value is None or isinstance(value, bool):
        return "N/A"
    if isinstance(value, (int, float)):
        return f"{value:.{digits}f}{suffix}"
    return str(value)


def _pct(value: object, digits: int = 2, signed: bool = True) -> str:
    """小数比率 → 百分数文字（0.0325 → +3.25%）。

    ``signed=False`` 用于恒非负的量（带宽、ATR%），带 ``+`` 号反而像在表示方向。
    """
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return "N/A"
    return f"{value * 100:{'+' if signed else ''}.{digits}f}%"


def _flags(pairs: list[tuple[str, object]]) -> str:
    """把命中的形态标签拼成一串；一个都没命中返回空串。"""
    hit = [name for name, on in pairs if on is True]
    return "，".join(hit)


def period_name(sector: str) -> str:
    """'single-stock-kline-101' → '日K'。"""
    code = sector.replace("single-stock-kline-", "")
    return PERIOD_NAMES.get(code, "K线")


def kline_text(series: KlineSeries, sector: str) -> str:
    """K 线图的全量文字版：图上每一条线都在这里有对应读数。

    含：最新价/区间极值与涨跌幅/均线与排列/BBI/BOLL 双轨/KDJ/RSI 三线/MACD/
    CMF/量比/乖离/ATR/支撑压力/叉信号，外加最近 10 根明细。
    """
    if not isinstance(series, KlineSeries) or not series.bars:
        return ""
    name = series.symbol.display_name or "N/A"
    df = kline_to_df(series)
    if df.empty:
        return ""

    ind = compute_indicators(df)
    close = pd.Series(df["close"], dtype="float64")
    high = pd.Series(df["high"], dtype="float64")
    low = pd.Series(df["low"], dtype="float64")

    lines: list[str] = [
        f"【{name} {period_name(sector)}数据】共 {len(df)} 根，{df['date'].iloc[0]} ~ {df['date'].iloc[-1]}"
    ]

    # —— 最新一根 ——
    last_chg = df["chg_pct"].iloc[-1]
    lines.append(
        f"最新: 收盘 {_fmt(ind['last_close'])}  涨跌幅 {last_chg:+.2f}%  "
        f"换手率 {_fmt(ind['turnover_pct'])}%  成交量 {df['volume'].iloc[-1]:.0f}"
    )

    # —— 区间极值 + 区间涨跌（与对比图同一套 swing_stats 口径）——
    hi_idx = int(high.to_numpy().argmax())
    lo_idx = int(low.to_numpy().argmin())
    pct_series = normalize_pct(close) * 100
    runup, drawdown = swing_stats(pct_series)
    lines.append(
        f"区间: 最高 {high.max():.2f}({df['date'].iloc[hi_idx]})  最低 {low.min():.2f}({df['date'].iloc[lo_idx]})  "
        f"区间最大涨幅 +{runup:.2f}%  区间最大回撤 {drawdown:.2f}%  "
        f"首尾累计 {pct_series.iloc[-1]:+.2f}%"
    )

    # —— 均线 ——
    align = _flags(
        [
            ("多头排列(MA5>MA10>MA20)", ind["ma_bull_alignment"]),
            ("空头排列(MA5<MA10<MA20)", ind["ma_bear_alignment"]),
            ("站上MA20", ind["close_above_ma20"]),
            ("跌破MA20", ind["close_below_ma20"]),
        ]
    )
    lines.append(
        f"均线: MA5 {_fmt(ind['ma5'])}  MA10 {_fmt(ind['ma10'])}  "
        f"MA20 {_fmt(ind['ma20'])}  MA60 {_fmt(ind['ma60'])}" + (f"  [{align}]" if align else "")
    )

    # —— BBI ——
    bbi_flag = _flags(
        [("收盘在BBI上方(多头占优)", ind["close_above_bbi"]), ("收盘在BBI下方(空头占优)", ind["close_below_bbi"])]
    )
    lines.append(f"BBI: {_fmt(ind['bbi'])}" + (f"  [{bbi_flag}]" if bbi_flag else ""))

    # —— BOLL 双轨 ——
    boll_flag = _flags([("上破上轨", ind["boll20_breakout_up"]), ("下破下轨", ind["boll20_breakout_down"])])
    lines.append(
        f"BOLL(20,2): 上 {_fmt(ind['boll20_upper'])}  中 {_fmt(ind['boll20_mid'])}  下 {_fmt(ind['boll20_lower'])}  "
        f"带宽 {_pct(ind['boll20_bandwidth'], signed=False)}  %B {_fmt(ind['boll20_pct_b'])}"
        + (f"  [{boll_flag}]" if boll_flag else "")
    )
    lines.append(
        f"BOLL(60,3): 上 {_fmt(ind['boll60_upper'])}  中 {_fmt(ind['boll60_mid'])}  下 {_fmt(ind['boll60_lower'])}  "
        f"带宽 {_pct(ind['boll60_bandwidth'], signed=False)}  "
        f"短/中敞口比 {_fmt(ind['boll_opening_ratio_short_vs_mid'])}"
    )

    # —— KDJ ——
    kdj_flag = _flags(
        [
            ("超买", ind["kdj_overbought"]),
            ("超卖", ind["kdj_oversold"]),
            ("近3日金叉", ind["kdj_golden_cross_in_3d"]),
            ("近3日死叉", ind["kdj_death_cross_in_3d"]),
        ]
    )
    lines.append(
        f"KDJ(9,3,3): K {_fmt(ind['kdj_k'])}  D {_fmt(ind['kdj_d'])}  J {_fmt(ind['kdj_j'])}"
        + (f"  [{kdj_flag}]" if kdj_flag else "")
    )

    # —— RSI（6/12/24，国内口径）——
    lines.append(
        f"RSI: RSI6 {_fmt(ind['rsi6'])}  RSI12 {_fmt(ind['rsi12'])}  RSI24 {_fmt(ind['rsi24'])}  (>80 超买 / <20 超卖)"
    )

    # —— MACD（BAR 为通达信口径，已 ×2）——
    bar = ind["macd_bar"]
    bar_color = ""
    if isinstance(bar, (int, float)) and not isinstance(bar, bool):
        bar_color = "红柱" if bar >= 0 else "绿柱"
    macd_flag = _flags([("近3日金叉", ind["macd_golden_cross_in_3d"]), ("近3日死叉", ind["macd_death_cross_in_3d"])])
    lines.append(
        f"MACD(12,26,9): DIF {_fmt(ind['macd_dif'])}  DEA {_fmt(ind['macd_dea'])}  "
        f"BAR {_fmt(bar)}{f'({bar_color})' if bar_color else ''}" + (f"  [{macd_flag}]" if macd_flag else "")
    )

    # —— 资金/波动/支撑压力 ——
    lines.append(
        f"CMF(20): {_fmt(ind['cmf20'], 4)} ({'资金流入' if _is_pos(ind['cmf20']) else '资金流出'})  "
        f"量比 {_fmt(ind['volume_ratio'])}  乖离率(20) {_pct(ind['bias'])}  "
        f"ATR% {_pct(ind['atr_pct'], signed=False)}  CCI(14) {_fmt(ind['cci14'])}"
    )
    lines.append(f"支撑(20日最低) {_fmt(ind['support'])}  压力(20日最高) {_fmt(ind['resistance'])}")

    # —— 明细 ——
    lines.append("")
    lines.append("最近 10 根:")
    lines.append("日期        开盘      收盘      最高      最低      涨跌幅    换手率")
    for _, row in df.tail(10).iterrows():
        lines.append(
            f"{row['date']} {row['open']:>8.2f} {row['close']:>9.2f} {row['high']:>9.2f} "
            f"{row['low']:>9.2f} {row['chg_pct']:>8.2f}% {row['turnover_rate']:>8.2f}%"
        )
    return "\n".join(lines)


def _is_pos(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def compare_text(series_list: list[KlineSeries]) -> str:
    """个股对比图的文字版。

    图上每条线标了「最高点/最低点/区间最大涨幅/区间最大回撤/末点累计涨跌」，
    这里逐条给出同样的读数 —— 用的是与图完全相同的 ``swing_stats``。
    """
    blocks: list[str] = []
    for series in series_list:
        if not isinstance(series, KlineSeries) or not series.bars:
            continue
        name = series.symbol.display_name or "N/A"
        df = kline_to_df(series)
        if df.empty:
            continue

        close = pd.Series(df["close"], dtype="float64")
        pct = normalize_pct(close) * 100
        runup, drawdown = swing_stats(pct)
        hi_loc = int(cast(Any, pct.idxmax()))
        lo_loc = int(cast(Any, pct.idxmin()))
        blocks.append(
            f"{name}: 末点累计 {pct.iloc[-1]:+.2f}%  收盘 {close.iloc[-1]:.2f}\n"
            f"  最高点 {pct.max():+.2f}% ({df['date'].iloc[hi_loc]})  "
            f"最低点 {pct.min():+.2f}% ({df['date'].iloc[lo_loc]})\n"
            f"  区间最大涨幅 +{runup:.2f}%  区间最大回撤 {drawdown:.2f}%"
        )

    if not blocks:
        return ""
    header = (
        "【个股对比数据】各标的按首日收盘归一化为 0%，下列百分比均为相对首日的累计涨跌幅。\n"
        "区间最大涨幅/回撤以区间内的历史谷/峰为分母（非首日价），故回撤不会超过 100%。"
    )
    return header + "\n" + "\n".join(blocks)


def _intraday_ref_close(series: IntradaySeries) -> float | None:
    """多日分时 0 轴：窗口前收；缺省则用第一天最后一个有效价。"""
    if series.ref_close is not None and series.ref_close != 0:
        return float(series.ref_close)
    code_id = series.symbol.provider_symbol or series.symbol.code
    first_day: date | None = None
    last: float | None = None
    for point in series.points:
        if point.price == 0.0:
            continue
        day = get_session_anchor_date(code_id, now_bjt=point.ts) if code_id else point.ts.date()
        if first_day is None:
            first_day = day
        elif day != first_day:
            break
        last = float(point.price)
    return last


def _intraday_ndays_change_pct(series: IntradaySeries, last_px: float | None) -> float | None:
    if last_px is None:
        return None
    ref = _intraday_ref_close(series)
    if ref is None or ref == 0:
        return None
    return (float(last_px) / ref - 1.0) * 100.0


def _intraday_day_close_line(series: IntradaySeries) -> str:
    """五日分时：每个交易日最后一个有效价 + 相对前一日收盘的涨跌。"""
    code_id = series.symbol.provider_symbol or series.symbol.code
    last_by_day: dict[date, float] = {}
    order: list[date] = []
    for point in series.points:
        if point.price == 0.0:
            continue
        day = get_session_anchor_date(code_id, now_bjt=point.ts) if code_id else point.ts.date()
        if day not in last_by_day:
            order.append(day)
        last_by_day[day] = point.price
    if len(order) < 2:
        return ""
    parts: list[str] = []
    prev: float | None = series.ref_close if series.ref_close is not None and series.ref_close != 0 else None
    for day in order:
        last = last_by_day[day]
        label = f"{day.month:02d}-{day.day:02d}"
        if prev is None or prev == 0:
            parts.append(f"{label} {last}")
        else:
            pct = (last / prev - 1.0) * 100.0
            parts.append(f"{label} {last}({pct:+.2f}%)")
        prev = last
    return "分日收盘: " + "  ".join(parts)


def _format_signed_amount(value: float) -> str:
    rounded = round(value, 3)
    if rounded == 0.0:
        return "0"
    return f"{rounded:+.3f}".rstrip("0").rstrip(".")


def _ext_quote_text(quote: Quote | None) -> str:
    """延展时段报价文字（夜盘 / 盘前 / 盘后）；无延展数据时返回空串。"""
    if quote is None or not quote.ext_session or quote.ext_price is None:
        return ""
    bits: list[str] = []
    if quote.ext_change_pct is not None:
        pct = round(quote.ext_change_pct, 2)
        bits.append("0.00%" if pct == 0.0 else f"{pct:+.2f}%")
    if quote.ext_change_amount is not None:
        bits.append(_format_signed_amount(quote.ext_change_amount))
    tail = f" ({', '.join(bits)})" if bits else ""
    return f"{quote.ext_session}: {quote.ext_price}{tail}"


def _intraday_yellow_line_text(series: IntradaySeries, ndays: int) -> str:
    """单股/指数分时黄线文字摘要（与图表同口径，无有效黄线时返回空串）。"""
    if not series.points:
        return ""
    q = series.quote
    if ndays > 1:
        ref = series.ref_close or (series.points[0].open or series.points[0].price)
    elif q is not None and q.prev_close:
        ref = q.prev_close
    else:
        ref = series.points[0].open or series.points[0].price
    if not ref or ref <= 0:
        return ""
    valid_points = [
        p for p in series.points if p.price > 0 and p.avg_price > 0 and (ref * 0.2 <= p.avg_price <= ref * 5.0)
    ]
    if not valid_points or not any(abs(p.avg_price - p.price) > 1e-6 for p in valid_points):
        return ""
    last = valid_points[-1]
    avg_pct = (last.avg_price / ref - 1.0) * 100.0
    white_px = q.price if (ndays == 1 and q is not None and q.price > 0) else last.price
    white_pct = (white_px / ref - 1.0) * 100.0
    if series.symbol.asset_class == AssetClass.INDEX:
        diff = avg_pct - white_pct
        return f"黄线(领先指标): {last.avg_price:.2f} ({avg_pct:+.2f}%)  黄白差: {diff:+.2f}%"
    return f"分时均价(黄线): {last.avg_price:.2f} ({avg_pct:+.2f}%)"


def single_stock_text(
    series: IntradaySeries | list[IntradaySeries],
    is_multi: bool = False,
    *,
    ndays: int = 1,
) -> str:
    """分时图的文字版（单只或多只），读 Quote / IntradaySeries 语义字段。"""
    span = f"{ndays}日分时" if ndays > 1 else "分时"
    if is_multi or isinstance(series, list):
        items = series if isinstance(series, list) else [series]
        max_days = max((it.ndays for it in items if isinstance(it, IntradaySeries)), default=ndays)
        parts: list[str] = []
        for item in items:
            if not isinstance(item, IntradaySeries):
                continue
            short_tag = f" [仅{item.ndays}日]" if max_days > 1 and 0 < item.ndays < max_days else ""
            q = item.quote
            name = item.symbol.display_name
            if q is None:
                last = item.points[-1].price if item.points else None
                parts.append(f"{name}{short_tag}: 最新 {last}")
                continue
            ext_str = _ext_quote_text(q)
            ext_suffix = f"  {ext_str}" if ext_str else ""
            parts.append(
                f"{q.symbol.display_name}{short_tag}: 最新 {q.price}  "
                f"涨跌幅 {q.change_pct}%  换手率 {q.turnover_rate}%  "
                f"成交额 {q.amount}{ext_suffix}"
            )
        if not parts:
            return ""
        return f"【多股{span}行情】\n" + "\n".join(parts)

    if not isinstance(series, IntradaySeries):
        return ""
    q = series.quote
    day_line = _intraday_day_close_line(series) if ndays > 1 else ""
    yellow_line = _intraday_yellow_line_text(series, ndays)
    extra_lines = "\n".join(line for line in (yellow_line, day_line) if line)
    last_trend = next((p.price for p in reversed(series.points) if p.price != 0.0), None)
    last_px = q.price if q is not None else last_trend
    name = series.symbol.display_name
    if ndays > 1:
        ndays_pct = _intraday_ndays_change_pct(series, last_trend if last_trend is not None else last_px)
        ndays_bit = f"五日累计: {ndays_pct:+.2f}%" if ndays_pct is not None else "五日累计: N/A"
        if q is None:
            text = f"【{name} {span}行情】\n最新价: {last_px}  {ndays_bit}"
        else:
            ext_line = _ext_quote_text(q)
            ext_block = f"\n{ext_line}" if ext_line else ""
            text = (
                f"【{q.symbol.display_name} {span}行情】\n"
                f"最新价: {q.price}  {ndays_bit}  今日涨跌幅: {q.change_pct}%{ext_block}\n"
                f"最高价: {q.high}  最低价: {q.low}\n"
                f"换手率: {q.turnover_rate}%  成交额: {q.amount}  "
                f"成交量: {q.volume}"
            )
        if extra_lines:
            return text + "\n" + extra_lines
        return text
    if q is None:
        text = f"【{name} {span}行情】\n最新价: {last_px}"
        if extra_lines:
            return text + "\n" + extra_lines
        return text
    ext_line = _ext_quote_text(q)
    ext_block = f"\n{ext_line}" if ext_line else ""
    text = (
        f"【{q.symbol.display_name} {span}行情】\n"
        f"最新价: {q.price}  涨跌幅: {q.change_pct}%{ext_block}\n"
        f"开盘价: {q.prev_close}  "
        f"最高价: {q.high}  最低价: {q.low}\n"
        f"换手率: {q.turnover_rate}%  成交额: {q.amount}  "
        f"成交量: {q.volume}"
    )
    if extra_lines:
        return text + "\n" + extra_lines
    return text


def cloudmap_text(
    snap: BoardSnapshot,
    market: str,
    sector: str | None = None,
    top_n: int = 10,
) -> str:
    """云图文字版：直接读 BoardSnapshot。"""
    if not isinstance(snap, BoardSnapshot):
        return ""
    valid = [r for r in snap.rows if r.change_pct is not None and r.name]
    if not valid:
        return ""
    valid.sort(key=lambda r: float(r.change_pct or 0), reverse=True)

    title = market or "板块云图"
    if sector and market not in ("大盘云图",):
        title = f"{market} - {sector}"

    def _row(item) -> str:
        ind = item.industry or "-"
        return f"  {item.name}({ind}): {item.change_pct}%"

    lines = [f"【{title}】共 {len(valid)} 个标的"]
    if len(valid) <= top_n * 2:
        lines.append("全部（按涨跌幅降序）:")
        lines.extend(_row(i) for i in valid)
    else:
        lines.append(f"领涨 Top{top_n}:")
        lines.extend(_row(i) for i in valid[:top_n])
        lines.append(f"领跌 Top{top_n}:")
        lines.extend(_row(i) for i in valid[-top_n:][::-1])

    up = sum(1 for i in valid if float(i.change_pct or 0) > 0)
    down = sum(1 for i in valid if float(i.change_pct or 0) < 0)
    limit_up = sum(1 for i in valid if float(i.change_pct or 0) >= 9.8)
    limit_down = sum(1 for i in valid if float(i.change_pct or 0) <= -9.8)
    avg = sum(float(i.change_pct or 0) for i in valid) / len(valid)
    lines.append(
        f"统计: 上涨 {up} 家, 下跌 {down} 家, 平盘 {len(valid) - up - down} 家；"
        f"涨停约 {limit_up} 家, 跌停约 {limit_down} 家；平均涨跌幅 {avg:+.2f}%"
    )
    return "\n".join(lines)


def ipo_calendar_text(data: IpoCalendarRenderData) -> str:
    """IPO 日历渲染数据 → 文字（图上画了什么，文字里就有什么）。"""
    head = (
        f"【IPO日历】{data.window_start.month:02d}-{data.window_start.day:02d}"
        f" ~ {data.window_end.month:02d}-{data.window_end.day:02d}"
        f"（T-2至T+7，共{data.total}只）"
    )
    if data.total == 0:
        return head + "\n\n窗口内 A股/港股/美股 均无新股发行或上市安排。"
    sections: list[str] = []
    for group in data.groups:
        if not group.rows:
            sections.append(f"【{group.label}】0只\n- 窗口内无安排")
            continue
        lines = [f"【{group.label}】{len(group.rows)}只"]
        for r in group.rows:
            board = f" {r.board}" if r.board else ""
            parts = [f"- {r.name}({r.code}){board}"]
            if r.stage == IpoStage.APPLY:
                if r.apply_date is not None:
                    parts.append(f"{r.apply_date.month:02d}-{r.apply_date.day:02d}申购")
                elif r.apply_end_date is not None:
                    parts.append(f"申购至{r.apply_end_date.month:02d}-{r.apply_end_date.day:02d}")
            # 里程碑与图上副标题一致：不按阶段裁剪
            if r.ballot_date is not None and r.ballot_date == r.pay_date:
                parts.append(f"中签缴款{r.ballot_date.month:02d}-{r.ballot_date.day:02d}")
            else:
                if r.ballot_date is not None:
                    parts.append(f"中签公布{r.ballot_date.month:02d}-{r.ballot_date.day:02d}")
                if r.pay_date is not None:
                    parts.append(f"缴款{r.pay_date.month:02d}-{r.pay_date.day:02d}")
            if r.grey_market_date is not None:
                parts.append(f"暗盘{r.grey_market_date.month:02d}-{r.grey_market_date.day:02d}")
            if r.stage == IpoStage.LISTED and r.listing_date is not None:
                seg = f"{r.listing_date.month:02d}-{r.listing_date.day:02d}上市"
                if r.first_day_change is not None:
                    seg += f" 首日{r.first_day_change:+.1f}%"
                parts.append(seg)
                if r.oversubscription is not None:
                    parts.append(f"超购{r.oversubscription:g}倍")
                _ipo_price_into(parts, r)
            elif r.stage == IpoStage.PENDING and r.listing_date is not None:
                parts.append(f"{r.listing_date.month:02d}-{r.listing_date.day:02d}上市 待上市")
                _ipo_price_into(parts, r)
            elif r.listing_date is not None:
                parts.append(f"{r.listing_date.month:02d}-{r.listing_date.day:02d}上市")
                _ipo_price_into(parts, r)
            elif r.stage == IpoStage.FILED and r.filed_date is not None:
                parts.append(f"{r.filed_date.month:02d}-{r.filed_date.day:02d}申报 已申报")
            if r.raise_yi is not None:
                unit = "亿美元" if r.currency == "USD" else "亿元"
                parts.append(f"募资{r.raise_yi:.2f}{unit}")
            lines.append(" ".join(parts))
        sections.append("\n".join(lines))
    return head + "\n\n" + "\n".join(sections)


def _ipo_price_into(parts: list[str], r: IpoCalendarRow) -> None:
    unit = "美元" if r.currency == "USD" else ("港元" if r.currency == "HKD" else "元")
    if r.issue_price_text:
        parts.append(f"招股价{r.issue_price_text}{unit}")
    elif r.issue_price is not None:
        parts.append(f"发行价{r.issue_price:g}{unit}")
