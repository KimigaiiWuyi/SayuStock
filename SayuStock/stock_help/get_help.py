import json
from typing import Dict, Literal
from pathlib import Path
from dataclasses import dataclass

import aiofiles
from PIL import Image

from gsuid_core.sv import get_plugin_available_prefix
from gsuid_core.help.model import PluginHelp
from gsuid_core.help.draw_new_plugin_help import cache as help_cache, get_new_help

from ..version import SayuStock_version
from ..stock_config.stock_config import STOCK_CONFIG

HELP_DIR = Path(__file__).resolve().parent
ICON = HELP_DIR.parents[1] / "ICON.png"
HELP_DATA = HELP_DIR / "help.json"

CAG_BG_COUNT = 8


@dataclass(frozen=True)
class HelpThemeSpec:
    key: Literal["light", "dark"]
    texture_dir: Path
    icon_dir: Path
    version_badge_color: str
    banner_title_color: tuple[int, int, int]
    banner_sub_color: tuple[int, int, int]
    cag_title_color: tuple[int, int, int]
    cag_sub_color: tuple[int, int, int]


THEME_SPECS: dict[Literal["light", "dark"], HelpThemeSpec] = {
    "light": HelpThemeSpec(
        key="light",
        texture_dir=HELP_DIR / "texture2d",
        icon_dir=HELP_DIR / "icon_path",
        version_badge_color="#e63946",
        banner_title_color=(24, 24, 27),
        banner_sub_color=(82, 82, 91),
        cag_title_color=(24, 24, 27),
        cag_sub_color=(96, 102, 114),
    ),
    "dark": HelpThemeSpec(
        key="dark",
        texture_dir=HELP_DIR / "themes" / "dark" / "texture2d",
        icon_dir=HELP_DIR / "themes" / "dark" / "icon_path",
        version_badge_color="#f6465d",
        banner_title_color=(248, 250, 252),
        banner_sub_color=(168, 179, 196),
        cag_title_color=(244, 247, 252),
        cag_sub_color=(148, 163, 184),
    ),
}

_LAST_RENDERED_SIGNATURE: dict[int, tuple[str, str]] = {}


def is_help_dark_mode() -> bool:
    return bool(STOCK_CONFIG.get_config("help_dark_mode").data)


def get_theme_spec(dark_mode: bool | None = None) -> HelpThemeSpec:
    use_dark = is_help_dark_mode() if dark_mode is None else dark_mode
    return THEME_SPECS["dark"] if use_dark else THEME_SPECS["light"]


def _load_rgba(path: Path) -> Image.Image:
    with Image.open(path) as im:
        return im.convert("RGBA")


async def get_help_data() -> Dict[str, PluginHelp]:
    async with aiofiles.open(HELP_DATA, "rb") as file:
        return json.loads(await file.read())


async def get_help(
    pm: int = 6,
    *,
    dark_mode: bool | None = None,
    enable_cache: bool = True,
    plugin_prefix: str | None = None,
) -> bytes | str:
    spec = get_theme_spec(dark_mode)
    prefix = get_plugin_available_prefix("SayuStock") if plugin_prefix is None else plugin_prefix
    sig = (spec.key, prefix)

    # 运行期切换浅/暗色模式或前缀时主动穿透 Core 缓存并重绘
    use_cache = enable_cache and _LAST_RENDERED_SIGNATURE.get(pm) == sig
    if not use_cache:
        help_cache.pop("SayuStock", None)

    plugin_icon_path = spec.texture_dir / "plugin_icon.png"
    icon_file = plugin_icon_path if plugin_icon_path.is_file() else ICON
    cag_bgs = [_load_rgba(spec.texture_dir / f"cag_bg_{i}.png") for i in range(CAG_BG_COUNT)]

    result = await get_new_help(
        plugin_name="SayuStock",
        plugin_info={f"v{SayuStock_version}": spec.version_badge_color},
        plugin_icon=_load_rgba(icon_file),
        plugin_help=await get_help_data(),
        plugin_prefix=prefix,
        help_mode=spec.key,
        banner_bg=_load_rgba(spec.texture_dir / "banner_bg.jpg"),
        banner_sub_text="一图速览多源行情与 AI 投研指令",
        help_bg=_load_rgba(spec.texture_dir / "bg.jpg"),
        cag_bg=cag_bgs,
        item_bg=_load_rgba(spec.texture_dir / "item.png"),
        icon_path=spec.icon_dir,
        footer=_load_rgba(spec.texture_dir / "footer.png"),
        column=4,
        enable_cache=use_cache,
        pm=pm,
        banner_title_color=spec.banner_title_color,
        banner_sub_color=spec.banner_sub_color,
        cag_title_color=spec.cag_title_color,
        cag_sub_color=spec.cag_sub_color,
    )
    _LAST_RENDERED_SIGNATURE[pm] = sig
    return result
