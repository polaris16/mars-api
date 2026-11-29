"""[新增] 故事和素材的多地域存储定位。"""

import sqlalchemy as sa
from alembic import op

revision = "20261129_01"
down_revision = "20261127_01"
branch_labels = None
depends_on = None

ASSET = "t_media_asset"
OWNER_INDEX = "uq_t_media_asset_owner_content"
TARGET_INDEX = "uq_t_media_asset_target_content"
CONTENT = ["uploaded_by_user_id", "purpose", "content_sha256", "size_bytes", "media_type"]
ACTIVE = (
    "is_del = false AND content_sha256 IS NOT NULL AND upload_status IN ('uploaded', 'attached')"
)


def owner_index(regional: bool) -> None:
    predicate = ACTIVE + " AND purpose <> 'experience_generated'"
    if regional:
        predicate += " AND storage_target_code IS NULL"
    op.create_index(OWNER_INDEX, ASSET, CONTENT, unique=True, postgresql_where=sa.text(predicate))


def upgrade() -> None:
    op.add_column(
        "t_memory_session",
        sa.Column("storage_target_code", sa.String(40), comment="故事多地域上传的默认存储目标编码"),
    )
    op.add_column(
        ASSET,
        sa.Column(
            "storage_target_code", sa.String(40), comment="多地域上传所选存储目标编码，旧素材为空"
        ),
    )
    op.drop_index(OWNER_INDEX, table_name=ASSET)
    owner_index(True)
    op.create_index(
        TARGET_INDEX,
        ASSET,
        ["storage_target_code", *CONTENT],
        unique=True,
        postgresql_where=sa.text(
            "storage_target_code IS NOT NULL AND purpose = 'attachment' AND " + ACTIVE
        ),
    )


def downgrade() -> None:
    # V2 已存在时保留迁移，防止旧程序从错误的 Bucket 读取。
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM t_media_asset WHERE storage_target_code IS NOT NULL) THEN
                RAISE EXCEPTION 'Regional assets must be relocated before downgrade';
            END IF;
        END $$;
        """)
    op.drop_index(TARGET_INDEX, table_name=ASSET)
    op.drop_index(OWNER_INDEX, table_name=ASSET)
    owner_index(False)
    op.drop_column(ASSET, "storage_target_code")
    op.drop_column("t_memory_session", "storage_target_code")
