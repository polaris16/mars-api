"""[新增] 为单个 OSS 暂存对象签发凭证，并由服务端固定待核验的副本。"""

import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import uuid4

import oss2
from alibabacloud_sts20150401.client import Client
from alibabacloud_sts20150401.models import AssumeRoleRequest
from alibabacloud_tea_openapi.models import Config
from alibabacloud_tea_util.models import RuntimeOptions
from fastapi import HTTPException


class AliyunOssSts:
    def __init__(self, storage, target: dict) -> None:
        self.storage = storage
        self.role_arn = target.get("sts_role_arn")
        self.sts_endpoint = target.get("sts_endpoint")
        self.session_name = target.get("sts_session_name")
        self.duration_seconds = target.get("sts_duration_seconds", 900)
        if (
            not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", storage.bucket)
            or not isinstance(self.role_arn, str)
            or not re.fullmatch(r"acs:ram::[0-9]+:role/[A-Za-z0-9_.-]+", self.role_arn)
            or not isinstance(self.sts_endpoint, str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9.-]+", self.sts_endpoint)
            or (
                self.session_name is not None
                and (
                    not isinstance(self.session_name, str)
                    or not re.fullmatch(r"[A-Za-z0-9@._-]{2,32}", self.session_name)
                )
            )
            or type(self.duration_seconds) is not int
            or not 900 <= self.duration_seconds <= 3600
        ):
            raise HTTPException(503, "OSS STS 目标配置无效")

    @staticmethod
    def staging_key(object_key: str) -> str:
        return f"sts-staging/{object_key}"

    def _server_keys(self) -> tuple[str, str]:
        settings = self.storage.settings
        return (
            settings.object_storage_access_key_id,
            settings.object_storage_secret_access_key.get_secret_value(),
        )

    def issue(self, object_key: str) -> dict:
        access, secret = self._server_keys()
        # 会话策略与 RAM 角色权限求交，客户端仅能写本次上传的暂存对象。
        policy = {
            "Version": "1",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["oss:PutObject"],
                    "Resource": [
                        f"acs:oss:*:*:{self.storage.bucket}/{self.staging_key(object_key)}"
                    ],
                }
            ],
        }
        try:
            client = Client(
                Config(
                    access_key_id=access,
                    access_key_secret=secret,
                    endpoint=self.sts_endpoint,
                    protocol="HTTPS",
                )
            )
            response = client.assume_role_with_options(
                AssumeRoleRequest(
                    role_arn=self.role_arn,
                    role_session_name=self.session_name or f"mars-{uuid4().hex[:24]}",
                    duration_seconds=self.duration_seconds,
                    policy=json.dumps(policy),
                ),
                RuntimeOptions(connect_timeout=5000, read_timeout=5000),
            ).body.credentials
            expires = datetime.fromisoformat(response.expiration.replace("Z", "+00:00"))
            if (
                expires.tzinfo is None
                or expires <= datetime.now(timezone.utc)
                or not all(
                    (response.access_key_id, response.access_key_secret, response.security_token)
                )
            ):
                raise ValueError
        except Exception:
            # SDK 异常可能包含签名或请求详情。对外只返回固定消息。
            raise HTTPException(503, "OSS 临时上传凭证暂不可用") from None
        return {
            "type": "sts",
            "endpoint": self.storage.endpoint,
            "AccessKeyId": response.access_key_id,
            "AccessKeySecret": response.access_key_secret,
            "SecurityToken": response.security_token,
            "Expiration": expires,
            "required_headers": {},
        }

    def _bucket(self):
        access, secret = self._server_keys()
        region = self.storage.region.removeprefix("oss-")
        return oss2.Bucket(
            oss2.AuthV4(access, secret),
            self.storage.endpoint,
            self.storage.bucket,
            region=region,
            connect_timeout=10,
        )

    def sign_url(
        self, method: str, key: str, ttl: int, headers: dict | None = None,
        *, params: dict[str, str] | None = None,
    ) -> str:
        # 原生 V4 默认签 x-oss-* 头，直传同时将 MIME 类型加入签名。
        # [修改] 图片处理参数在签名前传给 SDK，原样参与签名。
        options = {}
        if headers is not None:
            options["headers"] = headers
        if params is not None:
            options["params"] = params
        return self._bucket().sign_url(method, key, ttl, slash_safe=True, **options)

    def require_no_versioning(self) -> None:
        try:
            status = self._bucket().get_bucket_versioning().status
        except (oss2.exceptions.OssError, OSError):
            raise HTTPException(502, "无法核对 OSS Bucket 版本控制状态") from None
        if status:
            raise HTTPException(503, "禁止覆盖的 OSS 上传需要未启用版本控制的 Bucket")

    def matches_receipt(self, key: str, url: str) -> bool:
        try:
            return (
                urlsplit(url)[:3] == urlsplit(self.sign_url("GET", self.staging_key(key), 60))[:3]
            )
        except ValueError:
            return False

    def promote(self, key: str, expected_size: int) -> None:
        """固定副本后再校验，STS 无法改写最终对象。"""
        bucket = self._bucket()
        staging_key = self.staging_key(key)
        try:
            if bucket.object_exists(key):
                return
            staged = bucket.head_object(staging_key)
            if staged.content_length != expected_size:
                raise HTTPException(422, "已上传文件大小与声明不符")
            # OSS 在开启或暂停版本控制时忽略禁止覆盖头，故这两种状态暂不支持。
            if bucket.get_bucket_versioning().status:
                raise HTTPException(503, "STS 存储目标需要未启用版本控制的 Bucket")
            bucket.copy_object(
                self.storage.bucket,
                staging_key,
                key,
                headers={
                    "x-oss-forbid-overwrite": "true",
                    "x-oss-copy-source-if-match": staged.headers["ETag"],
                },
            )
        except oss2.exceptions.OssError as exc:
            if exc.code == "FileAlreadyExists":
                return
            if exc.status == 404:
                raise HTTPException(409, "OSS 中未找到已上传文件") from None
            if exc.status in {304, 412}:
                raise HTTPException(409, "OSS 暂存文件已变化，请重试确认") from None
            raise HTTPException(502, "OSS 无法固定上传文件") from None
        except (OSError, KeyError):
            raise HTTPException(502, "OSS 无法固定上传文件") from None
