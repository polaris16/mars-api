"""从环境变量和项目根目录的 .env 读取数据库配置。"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL

MockExtractionScenario = Literal["success", "empty", "retry_once", "fallback"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    postgres_host: str = "127.0.0.1"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_user: str = "mars"
    postgres_password: SecretStr = SecretStr("")
    postgres_database: str = "mars"
    db_pool_size: int = Field(default=5, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    db_pool_timeout: int = Field(default=30, gt=0)
    db_pool_recycle: int = Field(default=1800, gt=0)
    db_connect_timeout: int = Field(default=10, gt=0)
    db_echo: bool = False

    # 企业权益可在联调环境单独启用，密钥和首位管理员由部署配置。
    benefit_enabled: bool = False
    benefit_crypto_keys: SecretStr = SecretStr("")
    benefit_bootstrap_admin_user_ids: set[int] = Field(default_factory=set)
    benefit_enterprise_service_location_limit: int = Field(default=50, ge=1)
    benefit_youth_partner_cross_location_travel_minutes: int = Field(default=30, ge=0, le=1440)
    notification_push_provider: Literal["disabled", "mock", "webhook"] = "disabled"
    notification_push_webhook_url: str = ""
    notification_push_webhook_token: SecretStr = SecretStr("")
    notification_push_timeout_seconds: int = Field(default=10, ge=1, le=30)
    notification_push_max_attempts: int = Field(default=5, ge=1, le=20)

    # 开发默认使用本地 Mock 存储；部署时明确切换为 s3。
    object_storage_mode: Literal["mock", "s3"] = "mock"
    object_storage_mock_directory: str = ".local-media"
    object_storage_mock_secret: SecretStr = SecretStr("mars-local-mock-storage-only")
    object_storage_mock_public_base_url: str | None = None
    object_storage_mock_cors_origins: str = (
        "http://localhost:3000,http://127.0.0.1:3000,"
        "http://localhost:5173,http://127.0.0.1:5173,"
        "http://localhost,capacitor://localhost,ionic://localhost"
    )

    # S3 兼容 OSS 配置；凭据仅由环境变量/.env 注入。
    object_storage_provider: str = "s3"
    object_storage_endpoint_url: str | None = None
    object_storage_region: str = "us-east-1"
    object_storage_bucket: str = ""
    object_storage_access_key_id: str = ""
    object_storage_secret_access_key: SecretStr = SecretStr("")
    object_storage_upload_ttl_seconds: int = Field(default=600, ge=60, le=3600)
    object_storage_read_ttl_seconds: int = Field(default=600, ge=60, le=3600)
    object_storage_max_audio_bytes: int = Field(default=104857600, gt=0)
    object_storage_max_image_bytes: int = Field(default=20971520, gt=0)
    object_storage_max_video_bytes: int = Field(default=524288000, gt=0)
    object_storage_max_text_bytes: int = Field(default=5242880, gt=0)
    # [新增] V2 使用部署配置的命名目标，密钥随本地环境注入。
    object_storage_v2_targets: SecretStr = SecretStr("{}")
    object_storage_v2_default_target: str | None = None
    object_storage_v2_fallbacks: dict[str, list[str]] = Field(default_factory=dict)
    # [新增] 单个阿里云 STS 目标可直接通过 .env 配置。
    object_storage_v2_aliyun_target_code: str | None = None
    object_storage_aliyun_access_key_id: str = ""
    object_storage_aliyun_access_key_secret: SecretStr = SecretStr("")
    object_storage_aliyun_oss_region: str = ""
    object_storage_aliyun_oss_endpoint_url: str = ""
    object_storage_aliyun_oss_bucket: str = ""
    object_storage_aliyun_sts_region: str = ""
    object_storage_aliyun_sts_endpoint: str | None = None
    object_storage_aliyun_sts_role_arn: str = ""
    object_storage_aliyun_sts_session_name: str = "mars-oss-upload"
    object_storage_aliyun_sts_duration_seconds: int = Field(default=900, ge=900, le=3600)
    # [新增] 展示照和试穿统一使用同一命名存储目标。
    object_storage_meike_target_code: str = ""
    object_storage_display_icon_base_url: str = ""
    topic_thumbnail_signing_secret: SecretStr = SecretStr("")
    object_storage_private_topic_uploads_enabled: bool = False
    user_avatar_public_base_url: str | None = None
    # Mock 用于产品体验联调，正式环境默认关闭生成。
    # [删除-旧] product_experience_provider: Literal["disabled", "mock"] = "disabled"
    product_experience_provider: Literal["disabled", "mock", "aliyun_aidge"] = "disabled"
    # [新增] 自动扣次轮次额度与临时成图保留期。
    product_experience_output_retention_days: int = Field(default=7, ge=1, le=365)
    product_experience_storage_target: str = ""
    product_experience_private_oss_uploads_enabled: bool = False
    # [临时联调] OSS 管理员完成权限验收后关闭。
    product_experience_oss_integration_bypass: bool = False
    product_experience_demo_prefix: str = Field(
        default="", pattern=r"^(?:[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*)?$"
    )
    product_experience_aliyun_endpoint: str = "aidge.cn-beijing.aliyuncs.com"
    product_experience_aliyun_access_key_id: str = ""
    product_experience_aliyun_access_key_secret: SecretStr = SecretStr("")
    # [新增] 试穿模式由服务端控制，Plus 用于提高成图稳定性。
    product_experience_aliyun_try_on_mode: Literal["lite", "plus"] = "plus"
    product_experience_aliyun_input_url_ttl_seconds: int = Field(default=600, ge=300, le=1800)
    product_experience_source_max_bytes: int = Field(default=20 * 1024 * 1024, gt=0)
    product_experience_source_max_pixels: int = Field(default=24_000_000, gt=0)
    product_experience_aliyun_input_min_side: int = Field(default=256, gt=0)
    product_experience_aliyun_input_max_side: int = Field(default=2049, gt=0)
    product_experience_aliyun_input_max_pixels: int = Field(default=2_300_000, gt=0)
    product_experience_aliyun_input_max_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    product_experience_aliyun_input_formats: tuple[Literal["jpeg", "png", "bmp", "webp"], ...] = (
        "jpeg", "png", "bmp", "webp",
    )
    product_experience_aliyun_result_host_suffixes: str = "aliyuncs.com,alicdn.com"

    @property
    def product_experience_oss_access_allowed(self) -> bool:
        return (
            self.product_experience_private_oss_uploads_enabled
            or self.product_experience_oss_integration_bypass
        )

    @model_validator(mode="after")
    def validate_try_on_input_limits(self):
        minimum = self.product_experience_aliyun_input_min_side
        if (
            minimum > self.product_experience_aliyun_input_max_side
            or minimum**2 > self.product_experience_aliyun_input_max_pixels
            or not self.product_experience_aliyun_input_formats
        ):
            raise ValueError("虚拟试衣的输入边长、像素上限或允许格式配置不一致")
        return self

    # Only the text model is used by Stage 2. The other model groups remain examples.
    ai_text_enabled: bool = False
    ai_interview_enabled: bool = False  # [新增] 自动延展访谈独立开关
    ai_wish_enabled: bool = False  # [新增] 录音心愿分析
    ai_text_provider: str = "mock"
    # 场景仅用于登记 Mock 任务，已登记任务沿用自己的配置快照。
    ai_text_mock_scenario: MockExtractionScenario = "success"
    ai_text_base_url: str = ""
    ai_text_api_key: SecretStr = SecretStr("")
    ai_text_model: str = ""
    ai_text_sync_wait_seconds: float = Field(default=5, gt=0, le=30)
    ai_text_timeout_seconds: float = Field(default=30, gt=0, le=180)
    ai_text_max_input_chars: int = Field(default=20000, ge=1, le=500000)
    ai_text_max_attempts: int = Field(default=3, ge=1, le=10)
    memory_pipeline_enabled: bool = False
    ai_asr_enabled: bool = False
    ai_asr_provider: str = "mock"
    ai_asr_base_url: str = ""
    ai_asr_api_key: SecretStr = SecretStr("")
    ai_asr_model: str = ""
    ai_asr_timestamps_enabled: bool = False
    ai_asr_max_audio_bytes: int = Field(default=25 * 1024 * 1024, gt=0, le=100 * 1024 * 1024)

    @property
    def database_url(self) -> URL:
        """使用原始密码构造 URL，避免特殊字符被误解析。"""
        return URL.create(
            "postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_database,
        )

    @property
    def database_connect_args(self) -> dict[str, int | str]:
        """为应用及迁移连接统一配置 PostgreSQL 会话时区。"""
        return {"connect_timeout": self.db_connect_timeout, "options": "-c timezone=UTC"}


@lru_cache
def get_settings() -> Settings:
    return Settings()
