"""[新增] 阿里云 Aidge 单件试穿与私有成图下载。"""

import logging
from contextlib import ExitStack
from http.client import HTTPException as DownloadError
from io import BytesIO
from ipaddress import ip_address
from math import sqrt
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener
from uuid import uuid4

from alibabacloud_aidge20260428.client import Client
from alibabacloud_aidge20260428.models import AiTryOnRequest
from alibabacloud_tea_openapi.utils_models import Config
from darabonba.policy.retry import RetryOptions
from fastapi import HTTPException
from PIL import Image
from Tea.exceptions import TeaException

from app.core.config import Settings
from app.models import MediaAsset
from app.schemas.product_experience import MAX_UPLOAD_BYTES
from app.services.object_storage_service import ObjectStorageService
from app.services.product_media import (
    PERSON_UPLOAD_PREFIX,
    is_aliyun_oss,
    product_storage_code,
    read_verified_image,
)
from app.services.text_extraction_model import NoRedirect

PROVIDER = "aliyun_aidge"
MODEL = "aidge-ai-try-on-20260428"
INPUT_FORMATS = ("jpeg", "webp", "png", "bmp")
LOGGER = logging.getLogger(__name__)


def _public_https_host(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if (
            parts.scheme != "https"
            or not host
            or "." not in host
            or host.endswith((".localhost", ".local", ".internal"))
            or parts.username is not None
            or parts.password is not None
            or parts.port not in (None, 443)
        ):
            return None
        try:
            ip = ip_address(host)
        except ValueError:
            return host
        return host if ip.is_global else None
    except ValueError:
        return None


def is_configured(settings: Settings) -> bool:
    # [删除-旧] code = settings.object_storage_meike_target_code or settings.product_experience_storage_target
    code = product_storage_code(settings)
    if code:
        target = ObjectStorageService.configured_targets(settings).get(
            code, {}
        )
        storage_ready = (
            target.get("mode") == "s3"
            and target.get("provider") == "aliyun_oss"
            and target.get("upload_authorization") == "sts"
            and _public_https_host(target.get("endpoint_url", ""))
            and target.get("bucket")
            and target.get("access_key_id")
            and target.get("secret_access_key")
            and target.get("sts_role_arn")
        )
    else:
        storage_ready = (
            settings.object_storage_mode == "s3"
            and not is_aliyun_oss(settings.object_storage_provider, settings.object_storage_endpoint_url)
            and _public_https_host(settings.object_storage_endpoint_url or "")
            and settings.object_storage_bucket
            and settings.object_storage_access_key_id
            and settings.object_storage_secret_access_key.get_secret_value()
        )
    return bool(
        storage_ready
        and settings.product_experience_aliyun_endpoint.strip()
        and settings.product_experience_aliyun_access_key_id.strip()
        and settings.product_experience_aliyun_access_key_secret.get_secret_value().strip()
    )


def _fits(settings: Settings, asset: MediaAsset) -> bool:
    width, height = asset.width_px or 0, asset.height_px or 0
    minimum = settings.product_experience_aliyun_input_min_side
    maximum = settings.product_experience_aliyun_input_max_side
    return bool(
        asset.size_bytes and asset.size_bytes <= settings.product_experience_aliyun_input_max_bytes
        and minimum <= width <= maximum and minimum <= height <= maximum
        and width * height <= settings.product_experience_aliyun_input_max_pixels
        and asset.content_type.removeprefix("image/") in settings.product_experience_aliyun_input_formats
    )


def _normalized_input(settings: Settings, image: Image.Image) -> tuple[bytes, str]:
    minimum = settings.product_experience_aliyun_input_min_side
    max_pixels = settings.product_experience_aliyun_input_max_pixels
    longest = min(settings.product_experience_aliyun_input_max_side, max_pixels // minimum)
    # 等比处理画面，必要时加边；窄幅照片也不会被拉伸或裁掉人物。
    scale = min(
        max(1, minimum / min(image.size)), longest / max(image.size),
        sqrt(max_pixels / (image.width * image.height)),
    )
    formats = [fmt for fmt in INPUT_FORMATS if fmt in settings.product_experience_aliyun_input_formats]
    size = tuple(max(1, int(side * scale)) for side in image.size)
    while True:
        frame = image.resize(size, Image.Resampling.LANCZOS)
        padded_size = tuple(max(minimum, side) for side in size)
        if size != padded_size:
            canvas = Image.new("RGB", padded_size, "white")
            canvas.paste(frame, tuple((outer - inner) // 2 for outer, inner in zip(padded_size, size)))
            frame = canvas
        for fmt in formats:
            for quality in ((90, 75, 55, 35) if fmt in ("jpeg", "webp") else (None,)):
                output = BytesIO()
                options = {"quality": quality} if quality is not None else {}
                try:
                    frame.save(output, format=fmt.upper(), **options)
                except (OSError, ValueError):
                    continue
                if output.tell() <= settings.product_experience_aliyun_input_max_bytes:
                    return output.getvalue(), fmt
        if max(size) <= minimum:
            raise HTTPException(422, "试衣输入无法压缩到配置的大小上限")
        size = tuple(max(1, int(side * 0.8)) for side in size)


def _delete_input(storage, key):
    try:
        storage.delete_object(key)
    except HTTPException:
        LOGGER.warning("试衣临时输入清理失败，等待存储生命周期回收")


def _image_url(settings, storage, asset, temp_storage, cleanup):
    ttl = settings.product_experience_aliyun_input_url_ttl_seconds
    if _fits(settings, asset):
        url = storage.for_asset(asset).create_read_url(asset.object_key, ttl)
    else:
        # [临时联调] 原图不符合供应商限制时，临时转换图也需走同一开关。
        # [删除-旧] if not settings.product_experience_private_oss_uploads_enabled:
        if not settings.product_experience_oss_access_allowed:
            raise HTTPException(503, "私有试衣临时图片存储尚未启用")
        with read_verified_image(asset, storage) as original:
            data, fmt = _normalized_input(settings, original)
        extension = "jpg" if fmt == "jpeg" else fmt
        key = f"{PERSON_UPLOAD_PREFIX}/normalized/{uuid4().hex}.{extension}"
        cleanup.callback(_delete_input, temp_storage, key)
        temp_storage.write_generated_image(key, data, f"image/{fmt}", private=True)
        url = temp_storage.create_read_url(key, ttl)
    if not _public_https_host(url):
        raise HTTPException(503, "试穿图片需要可从公网访问的 HTTPS 签名 URL")
    return url


def _download_result(url: str, suffixes: str) -> bytes:
    host = _public_https_host(url)
    allowed = (part.strip().lower().lstrip(".") for part in suffixes.split(","))
    if not host or not any(
        suffix and (host == suffix or host.endswith("." + suffix)) for suffix in allowed
    ):
        raise HTTPException(502, "阿里云换装成图域名不在允许范围")
    # 供应商地址短期有效，响应只读到大小上限且禁止跳转到其他地址。
    try:
        with build_opener(NoRedirect).open(Request(url, method="GET"), timeout=30) as response:
            data = response.read(MAX_UPLOAD_BYTES + 1)
    except (URLError, OSError, DownloadError):
        raise HTTPException(502, "无法读取阿里云换装成图") from None
    if not data or len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(502, "阿里云换装成图大小无效")
    return data


def generate(
    settings: Settings, storage: ObjectStorageService, photo: MediaAsset, reference: MediaAsset
) -> tuple[bytes, str | None]:
    """用两条签名 URL 调用同步试穿并读取结果，不记录签名 URL。"""
    if not is_configured(settings):
        raise HTTPException(503, "阿里云换装尚未完成配置")
    config = Config(
        endpoint=settings.product_experience_aliyun_endpoint.strip(),
        protocol="https",
        access_key_id=settings.product_experience_aliyun_access_key_id.strip(),
        access_key_secret=settings.product_experience_aliyun_access_key_secret.get_secret_value(),
        connect_timeout=10_000,
        read_timeout=60_000,
        retry_options=RetryOptions(retryable=False),
    )
    with ExitStack() as cleanup:
        temp_storage = storage.for_asset(photo)
        request = AiTryOnRequest(
            model_image_url=_image_url(settings, storage, photo, temp_storage, cleanup),
            cloth_image_url=_image_url(settings, storage, reference, temp_storage, cleanup),
            resolution="1K",
            # [新增] 单件换装沿用人物原图姿势，省略换模特和换姿势模板。
            mode=settings.product_experience_aliyun_try_on_mode,
            tryon_type="singletryon",
        )
        try:
            body = Client(config).ai_try_on(request).body
        except (TeaException, OSError):
            raise HTTPException(502, "阿里云换装调用失败") from None
    url = body.data.image_url if body and body.success and body.data else None
    if not url:
        raise HTTPException(502, "阿里云换装服务未返回成图")
    data = _download_result(url, settings.product_experience_aliyun_result_host_suffixes)
    return data, body.request_id
