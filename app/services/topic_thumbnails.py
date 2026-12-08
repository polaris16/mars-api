"""以点题授权签发短时封面地址，按需缩放图片或提取视频首帧。"""

import hmac
import logging
import secrets
import subprocess
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory

from fastapi import HTTPException
# [删除-旧] from PIL import Image, ImageDraw, ImageOps
from PIL import Image, ImageOps

from app.core.config import get_settings
from app.services.object_storage_service import ObjectStorageService

VISUAL_TYPES = ("image", "video")
THUMBNAIL_SIZE = 192
PROCESS_SECRET = secrets.token_bytes(32)


def _signature(payload: str) -> str:
    secret = get_settings().topic_thumbnail_signing_secret.get_secret_value()
    return hmac.digest(secret.encode("utf-8") or PROCESS_SECRET, payload.encode("ascii"), "sha256").hex()


def issue(base_url: str, topic_id: int, actor: int) -> tuple[str, datetime]:
    expires = datetime.now(timezone.utc) + timedelta(seconds=get_settings().object_storage_read_ttl_seconds)
    payload = f"{topic_id}.{actor}.{int(expires.timestamp())}"
    url = f"{base_url.rstrip('/')}/api/topics/thumbnails/{payload}.{_signature(payload)}"
    return url, expires.replace(microsecond=0)


def verify(token: str) -> tuple[int, int]:
    try:
        topic_id, actor, expires, signature = token.split(".")
        if (
            not all(value.isascii() and value.isdecimal() for value in (topic_id, actor, expires))
            or not all(0 < int(value) < 2**63 for value in (topic_id, actor, expires))
            or int(expires) <= int(datetime.now(timezone.utc).timestamp())
            or not hmac.compare_digest(signature.encode("ascii"), _signature(
                f"{topic_id}.{actor}.{expires}"
            ).encode("ascii"))
        ):
            raise ValueError
    except ValueError:
        raise HTTPException(404, "点题封面不可访问") from None
    return int(topic_id), int(actor)


def _frame(storage, key, limit):
    ffmpeg = which("ffmpeg")
    if ffmpeg is None:
        raise FileNotFoundError("ffmpeg")
    with TemporaryDirectory(prefix="mars-topic-") as temp:
        path = Path(temp) / "source.mp4"
        with path.open("wb") as output:
            storage.copy_object_to(key, output, limit, 10)
        result = subprocess.run(
            [ffmpeg, "-v", "error", "-nostdin", "-protocol_whitelist", "file,pipe",
             "-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0", "-i", str(path),
             "-map", "0:v:0", "-frames:v", "1",
             "-vf", f"scale={THUMBNAIL_SIZE}:{THUMBNAIL_SIZE}:force_original_aspect_ratio=decrease",
             "-c:v", "png", "-f", "image2pipe", "pipe:1"],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.stdout


@lru_cache(maxsize=128)
def _render(target_code, key, digest, media_type, size):
    # 摘要用于缓存键，防止同一对象内容修复后继续显示旧图。
    settings = get_settings()
    target = ObjectStorageService("http://localhost", settings=settings).for_target(target_code)
    limit = min(size, getattr(settings, f"object_storage_max_{media_type}_bytes"))
    if media_type == "image":
        payload = target.read_object(key, limit, 10)
        if len(payload) > limit:
            raise ValueError("oversized image")
    else:
        payload = _frame(target, key, limit)
    with Image.open(BytesIO(payload)) as source:
        if source.width * source.height > 40_000_000:
            raise ValueError("oversized image dimensions")
        image = ImageOps.exif_transpose(source).convert("RGB")
    image.thumbnail((THUMBNAIL_SIZE, THUMBNAIL_SIZE), Image.Resampling.LANCZOS)
    output = BytesIO()
    image.save(output, format="JPEG", quality=82, optimize=True)
    return output.getvalue()


def render(assets) -> bytes | None:
    for asset in assets:
        try:
            return _render(
                asset.storage_target_code, asset.object_key, asset.content_sha256,
                asset.media_type, asset.size_bytes,
            )
        except (HTTPException, OSError, ValueError, Image.DecompressionBombError, subprocess.SubprocessError):
            logging.getLogger(__name__).warning("点题封面无法生成，媒体 ID %s", asset.id)
    return None


# [删除-旧] 缩略图不可生成时原先返回本地默认图标。
# @lru_cache(maxsize=1)
# def default_image() -> bytes:
#     """Mock 下的本地图标回退，提供可直接加载的 JPEG。"""
#     img = Image.new("RGB", (96, 96), "#E7F3FF")
#     draw = ImageDraw.Draw(img)
#     draw.rounded_rectangle((18, 23, 78, 73), radius=6, outline="#16456E", width=4)
#     draw.ellipse((30, 33, 41, 44), outline="#16456E", width=3)
#     draw.line([(20, 65), (38, 50), (50, 62), (61, 48), (76, 62)], fill="#16456E", width=4)
#     data = BytesIO()
#     img.save(data, format="JPEG", quality=82, optimize=True)
#     return data.getvalue()
