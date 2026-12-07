"""固定 OSS 展示图标及 Mock 图标编码。"""

import re
from urllib.parse import urlsplit

from app.core.config import get_settings

BUILTIN_ICONS = frozenset({
    "book-open", "briefcase", "cpu", "headphones", "image", "mic", "shirt", "smile", "sun",
})
ICON_CODE = re.compile(r"[a-z][a-z0-9_-]{0,49}")


def resolve_display_icon(value: str) -> str:
    """已发布的内置编码转换为固定地址，Mock 配置沿用编码。"""
    base = get_settings().object_storage_display_icon_base_url.rstrip("/")
    if ICON_CODE.fullmatch(value):
        if not base:
            return value
        if value not in BUILTIN_ICONS:
            raise ValueError("请填写已发布的图标编码或固定 OSS HTTPS 地址")
        value = f"{base}/{value}.png"
    try:
        url = urlsplit(value)
        if (
            len(value) <= 500 and not any(char.isspace() for char in value)
            and url.scheme == "https" and url.hostname and url.path.strip("/")
            and url.username is None and url.password is None
            and not url.query and not url.fragment and "?" not in value and "#" not in value
        ):
            return value
    except ValueError:
        pass
    raise ValueError("图标须使用固定 HTTPS 地址，且不得包含临时签名")
