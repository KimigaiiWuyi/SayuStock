"""标的标识。"""

from __future__ import annotations

from dataclasses import dataclass

from ..enums import AssetClass


def is_cn_index_secid(secid: str) -> bool:
    """东财 secid 是否为 A 股指数（沪 1.000*、深 0.399*、北 0.899*、中证 2.*）。"""
    if "." not in secid:
        return False
    prefix, code = secid.split(".", 1)
    if prefix == "1":
        return code.startswith("000")
    if prefix == "0":
        return code.startswith(("399", "899"))
    return prefix == "2"


def is_index_secid(secid: str) -> bool:
    """东财 secid 是否为指数（A 股指数或 100.* 全球主要指数）。"""
    return is_cn_index_secid(secid) or secid.startswith("100.")


@dataclass(frozen=True, slots=True)
class SymbolRef:
    """供应商无关的标的引用；provider_symbol 仅透传给对应 adapter。"""

    code: str
    name: str
    asset_class: AssetClass
    exchange: str
    provider_symbol: str
    # 东财 SecurityTypeName / 版块标签，如 沪A、创业板、美股、韩股
    sec_type: str = ""

    @property
    def is_cn_index(self) -> bool:
        """是否为 A 股指数（分时黄线对应不含加权领先指标，而非日内均价）。"""
        if self.asset_class != AssetClass.INDEX:
            return False
        if self.provider_symbol:
            return is_cn_index_secid(self.provider_symbol)
        return self.exchange in ("SSE", "SZSE", "BSE", "")

    @property
    def display_name(self) -> str:
        """带市场/版块后缀的展示名，例如「三星电子 (韩股)」「宁德时代 (创业板)」。"""
        base = (self.name or "").strip()
        st = (self.sec_type or "").strip()
        if base and st:
            if f"({st})" in base or f"（{st}）" in base:
                return base
            return f"{base} ({st})"
        return base or st
