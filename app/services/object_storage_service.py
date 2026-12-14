"""[新增] 可切换的本地 Mock 与 S3 兼容 OSS 存储适配器。"""

import base64
import binascii
import codecs
import hashlib
import hmac
import json
import re
import os
from datetime import datetime, timezone
from http.client import IncompleteRead
from pathlib import Path
from typing import BinaryIO
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from fastapi import HTTPException
from fastapi import Request as FastAPIRequest

from pydantic import SecretStr

from app.core.config import Settings, get_settings


class ObjectStorageService:
    """Mock 模式写入本机磁盘；S3 模式生成短时 SigV4 URL。"""

    def __init__(
        self,
        public_base_url: str,
        *,
        settings: Settings | None = None,
        target_code: str | None = None,
    ) -> None:
        settings = settings or get_settings()
        self.settings = settings
        self.target_code = target_code
        self.sts = None
        self.public_base_url = public_base_url.rstrip("/")
        self.endpoint = (settings.object_storage_endpoint_url or "").rstrip("/")
        self.local_root: Path | None = None

        if settings.object_storage_mode == "mock":
            configured_path = Path(settings.object_storage_mock_directory)
            self.local_root = (
                configured_path
                if configured_path.is_absolute()
                else Path(__file__).resolve().parents[2] / configured_path
            )
            if target_code is not None:
                self.local_root = self.local_root / "regional" / target_code
            self.local_root.mkdir(parents=True, exist_ok=True)
        elif (
            not self.endpoint
            or not settings.object_storage_bucket
            or not settings.object_storage_access_key_id
            or not settings.object_storage_secret_access_key.get_secret_value()
        ):
            raise HTTPException(status_code=503, detail="S3 模式下对象存储尚未完整配置")

    @property
    def mode(self) -> str:
        return self.settings.object_storage_mode

    def meike_user_key(self, key: str) -> str:
        """在 Meike 命名的云存储目标下为新用户素材加统一根目录。"""
        if (
            self.mode == "s3"
            and self.target_code
            and self.target_code == self.settings.object_storage_meike_target_code
        ):
            return f"meike/{key}"
        return key

    def require_private_topic_upload(self) -> None:
        """仅在部署方已验证真实目标的私有读权限后开放上传。"""
        if self.mode != "mock" and not self.settings.object_storage_private_topic_uploads_enabled:
            raise HTTPException(503, "私有话题存储尚未启用")

    @property
    def provider(self) -> str:
        return "mock" if self.mode == "mock" else self.settings.object_storage_provider

    @property
    def region(self) -> str:
        return (
            "local"
            if self.mode == "mock" and self.target_code is None
            else self.settings.object_storage_region
        )

    @property
    def bucket(self) -> str:
        return (
            "local-mock"
            if self.mode == "mock" and self.target_code is None
            else self.settings.object_storage_bucket
        )

    # [新增] 对象按已保存的目标定位，启停只影响新授权。
    @staticmethod
    def configured_targets(settings: Settings | None = None) -> dict:
        settings = settings or get_settings()
        try:
            targets = json.loads(settings.object_storage_v2_targets.get_secret_value())
            if isinstance(targets, dict) and settings.object_storage_v2_aliyun_target_code:
                code = settings.object_storage_v2_aliyun_target_code
                if code in targets:
                    raise ValueError
                sts_region = settings.object_storage_aliyun_sts_region
                targets[code] = {
                    "mode": "s3",
                    "provider": "aliyun_oss",
                    "upload_authorization": "sts",
                    "access_key_id": settings.object_storage_aliyun_access_key_id,
                    "secret_access_key": settings.object_storage_aliyun_access_key_secret.get_secret_value(),
                    "region": settings.object_storage_aliyun_oss_region,
                    "endpoint_url": settings.object_storage_aliyun_oss_endpoint_url,
                    "bucket": settings.object_storage_aliyun_oss_bucket,
                    "sts_endpoint": settings.object_storage_aliyun_sts_endpoint or (
                        f"sts.{sts_region}.aliyuncs.com"
                        if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)+", sts_region)
                        else None
                    ),
                    "sts_role_arn": settings.object_storage_aliyun_sts_role_arn,
                    "sts_session_name": settings.object_storage_aliyun_sts_session_name,
                    "sts_duration_seconds": settings.object_storage_aliyun_sts_duration_seconds,
                }
            if not isinstance(targets, dict) or any(
                not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", code) or not isinstance(value, dict)
                for code, value in targets.items()
            ):
                raise ValueError
            return targets
        except (ValueError, TypeError):
            raise HTTPException(503, "多地域存储配置无效") from None

    def for_target(self, code: str | None) -> "ObjectStorageService":
        if code is None or code == self.target_code:
            return self
        target = self.configured_targets().get(code)
        if target is None:
            raise HTTPException(503, "存储目标不可用")
        mode = target.get("mode", "s3")
        region, bucket = target.get("region"), target.get("bucket")
        endpoint = target.get("endpoint_url", "")
        access = target.get("access_key_id", "")
        secret = target.get("secret_access_key", "")
        if (
            mode not in {"mock", "s3"}
            or not all(
                isinstance(value, str) for value in (region, bucket, endpoint, access, secret)
            )
            or not region
            or len(region) > 50
            or not bucket
            or len(bucket) > 63
            or (mode == "s3" and urlsplit(endpoint).scheme != "https")
            or (mode == "mock" and self.mode != "mock")
        ):
            raise HTTPException(503, "存储目标配置无效")
        settings = get_settings().model_copy(
            update={
                "object_storage_mode": mode,
                "object_storage_region": region,
                "object_storage_bucket": bucket,
                "object_storage_endpoint_url": endpoint,
                "object_storage_access_key_id": access,
                "object_storage_secret_access_key": SecretStr(secret),
                "object_storage_provider": target.get("provider", "s3"),
            }
        )
        storage = ObjectStorageService(self.public_base_url, settings=settings, target_code=code)
        authorization = target.get("upload_authorization", "presigned_put")
        if authorization == "sts" and mode == "s3" and storage.provider == "aliyun_oss":
            from app.services.aliyun_oss_sts import AliyunOssSts

            storage.sts = AliyunOssSts(storage, target)
        elif authorization != "presigned_put":
            raise HTTPException(503, "存储目标的上传凭证类型无效")
        return storage

    def for_asset(self, asset) -> "ObjectStorageService":
        storage = self.for_target(asset.storage_target_code)
        if asset.storage_target_code is not None and (
            storage.provider,
            storage.region,
            storage.bucket,
        ) != (asset.storage_provider, asset.storage_region, asset.bucket_name):
            raise HTTPException(503, "素材存储定位与配置不一致")
        return storage

    @classmethod
    def permits_external_processing(cls, code: str | None) -> bool:
        return (
            code is None
            or cls.configured_targets().get(code, {}).get("allow_external_processing", False)
            is True
        )

    def matches_upload_url(self, key: str, url: str) -> bool:
        if self.sts is not None:
            return self.sts.matches_receipt(key, url)
        if self.mode == "mock":
            try:
                received = urlsplit(url)
                expected = urlsplit(self.public_base_url)
                path, _, token = received.path.rpartition("/")
                payload = self._decode_mock_token(token, "PUT", allow_expired=True)
                return (
                    (received.scheme, received.netloc, path)
                    == (
                        expected.scheme,
                        expected.netloc,
                        expected.path + "/api/mock-storage/upload",
                    )
                    and payload["key"] == key
                    and payload.get("target_code") == self.target_code
                )
            except (ValueError, HTTPException):
                return False
        try:
            return urlsplit(url)[:3] == urlsplit(self._presign("GET", key, 60))[:3]
        except ValueError:
            return False

    @staticmethod
    def _signing_key(secret: str, date: str, region: str) -> bytes:
        def sign(key: bytes, value: str) -> bytes:
            return hmac.new(key, value.encode("utf-8"), hashlib.sha256).digest()

        date_key = sign(("AWS4" + secret).encode("utf-8"), date)
        region_key = sign(date_key, region)
        service_key = sign(region_key, "s3")
        return sign(service_key, "aws4_request")

    def _presign(
        self, method: str, key: str, expires_in: int, content_type: str | None = None
    ) -> str:
        if self.sts is not None:
            return self.sts.sign_url(method, key, expires_in)
        now = datetime.now(timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date = now.strftime("%Y%m%d")
        parts = urlsplit(self.endpoint)
        encoded_path = "/".join(quote(part, safe="-_.~") for part in key.split("/"))
        canonical_uri = f"{parts.path.rstrip('/')}/{quote(self.bucket, safe='-_.~')}/{encoded_path}"
        headers = {"host": parts.netloc}
        signed_headers = "host"
        if content_type is not None:
            headers["content-type"] = content_type.strip()
            headers["if-none-match"] = "*"
            signed_headers = ";".join(sorted(headers))
        credential_scope = f"{date}/{self.settings.object_storage_region}/s3/aws4_request"
        params = {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": f"{self.settings.object_storage_access_key_id}/{credential_scope}",
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(expires_in),
            "X-Amz-SignedHeaders": signed_headers,
        }
        canonical_query = urlencode(sorted(params.items()), quote_via=quote, safe="-_.~")
        # SigV4 要求规范请求头块以换行结尾，后续字段另起一行。
        canonical_headers = "".join(f"{name}:{headers[name].strip()}\n" for name in sorted(headers))
        canonical_request = "\n".join(
            (
                method,
                canonical_uri,
                canonical_query,
                canonical_headers,
                signed_headers,
                "UNSIGNED-PAYLOAD",
            )
        )
        string_to_sign = "\n".join(
            (
                "AWS4-HMAC-SHA256",
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode()).hexdigest(),
            )
        )
        signature = hmac.new(
            self._signing_key(
                self.settings.object_storage_secret_access_key.get_secret_value(),
                date,
                self.settings.object_storage_region,
            ),
            string_to_sign.encode(),
            hashlib.sha256,
        ).hexdigest()
        return urlunsplit(
            (
                parts.scheme,
                parts.netloc,
                canonical_uri,
                f"{canonical_query}&X-Amz-Signature={signature}",
                "",
            )
        )

    def _mock_token(
        self,
        method: str,
        key: str,
        content_type: str,
        expires_in: int,
        max_bytes: int | None = None,
    ) -> str:
        payload = {
            "method": method,
            "key": key,
            "content_type": content_type,
            "expires_at": int(datetime.now(timezone.utc).timestamp()) + expires_in,
            "max_bytes": max_bytes,
        }
        if self.target_code is not None:
            payload["target_code"] = self.target_code
        encoded = (
            base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode())
            .decode()
            .rstrip("=")
        )
        secret = self.settings.object_storage_mock_secret.get_secret_value().encode()
        signature = hmac.new(secret, encoded.encode(), hashlib.sha256).hexdigest()
        return f"{encoded}.{signature}"

    def _decode_mock_token(
        self, token: str, expected_method: str, *, allow_expired: bool = False
    ) -> dict:
        try:
            encoded, signature = token.rsplit(".", 1)
            secret = self.settings.object_storage_mock_secret.get_secret_value().encode()
            expected = hmac.new(secret, encoded.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected):
                raise ValueError
            payload = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
            if payload["method"] != expected_method or (
                not allow_expired
                and payload["expires_at"] <= int(datetime.now(timezone.utc).timestamp())
            ):
                raise ValueError
            return payload
        except (ValueError, KeyError, TypeError, json.JSONDecodeError, binascii.Error) as exc:
            raise HTTPException(status_code=403, detail="Mock 存储链接无效或已过期") from exc

    def _local_path(self, key: str) -> Path:
        assert self.local_root is not None
        path = (self.local_root / key).resolve()
        if not path.is_relative_to(self.local_root.resolve()):
            raise HTTPException(status_code=403, detail="无效的 Mock 对象键")
        return path

    def create_upload_url(
        self, key: str, content_type: str, expires_in: int, max_bytes: int
    ) -> str:
        if self.mode == "mock":
            token = self._mock_token("PUT", key, content_type, expires_in, max_bytes)
            return f"{self.public_base_url}/api/mock-storage/upload/{token}"
        return self._presign("PUT", key, expires_in, content_type)

    async def receive_mock_upload(self, token: str, request: FastAPIRequest) -> None:
        if self.mode != "mock":
            raise HTTPException(status_code=404, detail="Mock 上传接口未启用")
        payload = self._decode_mock_token(token, "PUT")
        if request.headers.get("content-type", "").strip() != payload["content_type"]:
            raise HTTPException(status_code=422, detail="Content-Type 与上传授权不匹配")
        if request.headers.get("if-none-match") != "*":
            raise HTTPException(status_code=428, detail="上传请求必须携带 If-None-Match: *")
        path = self.for_target(payload.get("target_code"))._local_path(payload["key"])
        path.parent.mkdir(parents=True, exist_ok=True)
        metadata_path = path.with_suffix(path.suffix + ".meta.json")
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise HTTPException(status_code=412, detail="该上传授权已使用") from exc
        size = 0
        try:
            with os.fdopen(descriptor, "wb") as target:
                async for block in request.stream():
                    size += len(block)
                    if size > payload["max_bytes"]:
                        raise HTTPException(status_code=413, detail="上传文件超过授权大小")
                    target.write(block)
            metadata_path.write_text(
                json.dumps({"content_type": payload["content_type"]}), encoding="utf-8"
            )
        except BaseException:
            path.unlink(missing_ok=True)
            metadata_path.unlink(missing_ok=True)
            raise

    def mock_download(self, token: str) -> tuple[Path, str]:
        if self.mode != "mock":
            raise HTTPException(status_code=404, detail="Mock 下载接口未启用")
        payload = self._decode_mock_token(token, "GET")
        path = self.for_target(payload.get("target_code"))._local_path(payload["key"])
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Mock 文件不存在")
        metadata_path = path.with_suffix(path.suffix + ".meta.json")
        try:
            content_type = json.loads(metadata_path.read_text(encoding="utf-8"))["content_type"]
        except (OSError, KeyError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=404, detail="Mock 文件信息不存在") from exc
        return path, content_type

    def prepare_uploaded_object(self, key: str, expected_size: int) -> None:
        # STS 写入暂存区，正式对象在验证之前由服务端固定。
        if self.sts is not None:
            self.sts.promote(key, expected_size)

    def inspect_and_hash(
        self, key: str, max_bytes: int, validate_utf8: bool = False
    ) -> tuple[int, str, str, bytes]:
        utf8_decoder = codecs.getincrementaldecoder("utf-8")() if validate_utf8 else None

        def validate_text_chunk(block: bytes, final: bool = False) -> None:
            if utf8_decoder is None:
                return
            if b"\x00" in block:
                raise HTTPException(status_code=422, detail="文本文件不能包含 NUL 字节")
            try:
                utf8_decoder.decode(block, final=final)
            except UnicodeDecodeError as exc:
                raise HTTPException(status_code=422, detail="文本文件必须是有效的 UTF-8") from exc

        if self.mode == "mock":
            path = self._local_path(key)
            metadata_path = path.with_suffix(path.suffix + ".meta.json")
            if not path.is_file() or not metadata_path.is_file():
                raise HTTPException(status_code=409, detail="Mock 存储中未找到已上传文件")
            content_type = json.loads(metadata_path.read_text(encoding="utf-8"))["content_type"]
            digest = hashlib.sha256()
            size = 0
            prefix = bytearray()
            with path.open("rb") as source:
                while block := source.read(1024 * 1024):
                    size += len(block)
                    if size > max_bytes:
                        raise HTTPException(status_code=413, detail="上传文件超过已声明大小")
                    validate_text_chunk(block)
                    if len(prefix) < 32:
                        prefix.extend(block[: 32 - len(prefix)])
                    digest.update(block)
            validate_text_chunk(b"", final=True)
            return size, content_type, digest.hexdigest(), bytes(prefix)

        url = self._presign("GET", key, 120)
        digest = hashlib.sha256()
        size = 0
        prefix = bytearray()
        try:
            with urlopen(Request(url, method="GET"), timeout=30) as response:
                content_type = response.headers.get("Content-Type", "")
                while block := response.read(1024 * 1024):
                    size += len(block)
                    if size > max_bytes:
                        raise HTTPException(status_code=413, detail="OSS 文件超过已声明大小")
                    validate_text_chunk(block)
                    if len(prefix) < 32:
                        prefix.extend(block[: 32 - len(prefix)])
                    digest.update(block)
                validate_text_chunk(b"", final=True)
        except HTTPError as exc:
            if exc.code == 404:
                raise HTTPException(status_code=409, detail="OSS 中未找到已上传文件") from exc
            raise HTTPException(status_code=502, detail="对象存储校验失败") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise HTTPException(status_code=502, detail="无法连接对象存储校验文件") from exc
        return size, content_type, digest.hexdigest(), bytes(prefix)

    # 文本抽取仅读取已确认对象的有限字节数。
    def read_text_source(self, key: str, max_bytes: int, timeout: float) -> bytes:
        """Read a bounded extractable text object without exposing a signed URL to clients."""
        return self.read_object(key, max_bytes, timeout)

    # [新增] 图片确认从一次有界读取取得内容及存储记录的 MIME。
    def read_uploaded_object(self, key: str, max_bytes: int) -> tuple[bytes, str]:
        if self.mode == "mock":
            path = self._local_path(key)
            metadata_path = path.with_suffix(path.suffix + ".meta.json")
            try:
                content_type = json.loads(metadata_path.read_text(encoding="utf-8"))["content_type"]
                with path.open("rb") as source:
                    data = source.read(max_bytes + 1)
            except FileNotFoundError:
                raise HTTPException(409, "Mock 存储中未找到已上传文件") from None
            if len(data) > max_bytes:
                raise HTTPException(413, "上传文件超过已声明大小")
            return data, content_type

        url = self._presign("GET", key, 120)
        try:
            with urlopen(Request(url, method="GET"), timeout=30) as response:
                content_type = response.headers.get("Content-Type", "")
                data = response.read(max_bytes + 1)
        except HTTPError as exc:
            exc.close()
            if exc.code == 404:
                raise HTTPException(409, "OSS 中未找到已上传文件") from exc
            raise HTTPException(502, "对象存储校验失败") from exc
        except (URLError, TimeoutError, OSError, IncompleteRead) as exc:
            raise HTTPException(502, "无法连接对象存储校验文件") from exc
        if len(data) > max_bytes:
            raise HTTPException(413, "OSS 文件超过已声明大小")
        return data, content_type

    # 图片校验复用受限媒体读取路径。
    def read_object(self, key: str, max_bytes: int, timeout: float) -> bytes:
        try:
            if self.mode == "mock":
                with self._local_path(key).open("rb") as stream:
                    return stream.read(max_bytes + 1)
            with urlopen(
                Request(self._presign("GET", key, 120), method="GET"), timeout=timeout
            ) as stream:
                return stream.read(max_bytes + 1)
        except HTTPError as exc:
            exc.close()
            raise HTTPException(
                status_code=409 if exc.code == 404 else 502, detail="无法读取来源文件"
            ) from None
        except FileNotFoundError:
            raise HTTPException(status_code=409, detail="来源文件不存在") from None
        except (URLError, OSError, IncompleteRead):
            raise HTTPException(status_code=502, detail="无法读取来源文件") from None

    def copy_object_to(self, key: str, output: BinaryIO, max_bytes: int, timeout: float) -> None:
        """分块读取视频，避免为单张封面将整个源文件载入内存。"""
        try:
            source = (
                self._local_path(key).open("rb") if self.mode == "mock"
                else urlopen(self._presign("GET", key, 120), timeout=timeout)
            )
            with source:
                remaining = max_bytes
                while chunk := source.read(min(65536, remaining + 1)):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise HTTPException(413, "来源文件超过允许大小")
                    output.write(chunk)
        except (URLError, OSError, IncompleteRead):
            raise HTTPException(502, "无法读取来源文件") from None

    def create_read_url(self, key: str, expires_in: int) -> str:
        if self.mode == "mock":
            token = self._mock_token("GET", key, "", expires_in)
            return f"{self.public_base_url}/api/mock-storage/download/{token}"
        return self._presign("GET", key, expires_in)

    # [新增] 仅原生阿里云 OSS 支持在读取签名中添加图片处理参数。
    def create_image_preview_url(self, key: str, expires_in: int, process: str) -> str | None:
        if self.sts is None:
            return None
        return self.sts.sign_url("GET", key, expires_in, params={"x-oss-process": process})

    def origin_url(self, key: str) -> str | None:
        if self.sts is None:
            return None
        parts = urlsplit(self.create_read_url(key, 60))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))

    def create_direct_upload(
        self, key: str, content_type: str, expires_in: int, max_bytes: int, *, private: bool = False
    ) -> tuple[str, dict[str, str]]:
        """签发直接写入正式对象的 URL，和 V2 的 STS 暂存流程独立。"""
        if self.sts is not None:
            self.sts.require_no_versioning()
            headers = {"Content-Type": content_type, "x-oss-forbid-overwrite": "true"}
            if private:
                # 人像必须为私有对象，即使 Bucket 默认允许公开读取。
                headers["x-oss-object-acl"] = "private"
            return self.sts.sign_url("PUT", key, expires_in, headers=headers), headers
        return self.create_upload_url(key, content_type, expires_in, max_bytes), {
            "Content-Type": content_type,
            "If-None-Match": "*",
        }

    # Worker 将已生成的成图写入后端分配的不可覆盖对象键。
    def write_generated_image(
        self, key: str, data: bytes, content_type: str, *, private: bool = False
    ) -> None:
        try:
            if self.mode == "mock":
                path = self._local_path(key)
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as stream:
                    stream.write(data)
                path.with_suffix(path.suffix + ".meta.json").write_text(
                    json.dumps({"content_type": content_type}), encoding="utf-8"
                )
                return
            if self.sts is not None:
                headers = {"Content-Type": content_type, "x-oss-forbid-overwrite": "true"}
                if private:
                    headers["x-oss-object-acl"] = "private"
                url = self.sts.sign_url("PUT", key, 120, headers=headers)
            else:
                headers = {"Content-Type": content_type, "If-None-Match": "*"}
                url = self._presign("PUT", key, 120, content_type)
            request = Request(url, data=data, method="PUT", headers=headers)
            with urlopen(request, timeout=30):
                pass
        except (URLError, OSError) as exc:
            raise HTTPException(status_code=502, detail="无法保存生成图片") from exc

    def delete_object(self, key: str) -> None:
        if self.mode == "mock":
            path = self._local_path(key)
            path.unlink(missing_ok=True)
            path.with_suffix(path.suffix + ".meta.json").unlink(missing_ok=True)
            return
        url = self._presign("DELETE", key, 120)
        try:
            with urlopen(Request(url, method="DELETE"), timeout=30):
                pass
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            raise HTTPException(status_code=502, detail="对象存储删除失败") from exc


def get_object_storage_service(request: FastAPIRequest) -> ObjectStorageService:
    """按请求 Host 生成前端可访问的 Mock 上传/下载 URL。"""
    settings = get_settings()
    base_url = settings.object_storage_mock_public_base_url or str(request.base_url).rstrip("/")
    return ObjectStorageService(public_base_url=base_url)
