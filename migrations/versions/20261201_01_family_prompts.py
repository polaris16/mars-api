"""[新增] 家人点题授权和点题卡片。"""

from alembic import op

revision = "20261201_01"
down_revision = "20261130_01"
branch_labels = None
depends_on = None

_PURPOSES = (
    "'recording', 'source', 'attachment', 'product_reference', 'experience_source', "
    "'experience_generated', 'partner_photo', 'partner_identity', 'user_avatar'"
)


def _purpose_constraint(family: bool) -> None:
    op.drop_constraint("ck_t_media_asset_purpose", "t_media_asset", type_="check")
    purposes = _PURPOSES + (", 'family_prompt_media'" if family else "")
    op.create_check_constraint(
        "ck_t_media_asset_purpose", "t_media_asset", f"purpose IN ({purposes})"
    )


def upgrade() -> None:
    _purpose_constraint(True)
    op.alter_column(
        "t_media_asset", "purpose",
        comment="用途：录音、片段来源、附件、家人点题、用户头像、产品体验图片或伙伴照片",
    )
    op.create_check_constraint(
        "ck_t_media_asset_family_prompt_type",
        "t_media_asset",
        "purpose <> 'family_prompt_media' OR media_type IN ('image', 'video')",
    )
    op.execute("""
        CREATE TABLE t_family_prompt_permission (
            id BIGSERIAL NOT NULL,
            recipient_user_id BIGINT NOT NULL,
            sender_user_id BIGINT NOT NULL,
            source_relationship_id BIGINT NOT NULL,
            revoked_at TIMESTAMP WITH TIME ZONE,
            created_by BIGINT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP NOT NULL,
            updated_by BIGINT,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP NOT NULL,
            is_del BOOLEAN DEFAULT false NOT NULL,
            PRIMARY KEY (id),
            CONSTRAINT ck_family_prompt_permission_distinct CHECK (recipient_user_id <> sender_user_id),
            CONSTRAINT uq_family_prompt_permission_parties UNIQUE (id, recipient_user_id, sender_user_id),
            FOREIGN KEY(recipient_user_id) REFERENCES t_user (id),
            FOREIGN KEY(sender_user_id) REFERENCES t_user (id),
            FOREIGN KEY(source_relationship_id) REFERENCES t_user_relationship (id)
        )
        """)
    op.execute("""
        COMMENT ON TABLE t_family_prompt_permission IS '家人点题单向授权'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt_permission.id IS '授权ID'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt_permission.recipient_user_id IS '授权接收者账号ID'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt_permission.sender_user_id IS '获准发送点题的账号ID'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt_permission.source_relationship_id IS '授权时接收者方向的好友关系ID'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt_permission.revoked_at IS '接收者主动撤销授权时间'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt_permission.created_by IS '创建人 ID'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt_permission.created_at IS '创建时间'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt_permission.updated_by IS '更新人 ID'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt_permission.updated_at IS '更新时间'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt_permission.is_del IS '是否软删除'
        """)
    op.execute("""
        CREATE INDEX idx_family_prompt_permission_recipient ON t_family_prompt_permission (recipient_user_id, id)
        """)
    op.execute("""
        CREATE INDEX idx_family_prompt_permission_sender ON t_family_prompt_permission (sender_user_id, id)
        """)
    op.execute("""
        CREATE UNIQUE INDEX uq_family_prompt_permission_active ON t_family_prompt_permission (source_relationship_id, recipient_user_id, sender_user_id) WHERE revoked_at IS NULL AND NOT is_del
        """)
    op.execute("""
        CREATE TABLE t_family_prompt (
            id BIGSERIAL NOT NULL,
            permission_id BIGINT NOT NULL,
            recipient_user_id BIGINT NOT NULL,
            sender_user_id BIGINT NOT NULL,
            client_prompt_id UUID NOT NULL,
            title VARCHAR(100) NOT NULL,
            message VARCHAR(500),
            media_asset_id BIGINT,
            status VARCHAR(20) DEFAULT 'draft' NOT NULL,
            sent_at TIMESTAMP WITH TIME ZONE,
            withdrawn_at TIMESTAMP WITH TIME ZONE,
            memory_session_id BIGINT,
            started_at TIMESTAMP WITH TIME ZONE,
            first_recorded_at TIMESTAMP WITH TIME ZONE,
            created_by BIGINT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP NOT NULL,
            updated_by BIGINT,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP NOT NULL,
            is_del BOOLEAN DEFAULT false NOT NULL,
            PRIMARY KEY (id),
            CONSTRAINT fk_family_prompt_permission_parties FOREIGN KEY(permission_id, recipient_user_id, sender_user_id) REFERENCES t_family_prompt_permission (id, recipient_user_id, sender_user_id),
            CONSTRAINT uq_family_prompt_sender_client UNIQUE (sender_user_id, client_prompt_id),
            CONSTRAINT uq_family_prompt_memory_session UNIQUE (memory_session_id),
            CONSTRAINT ck_family_prompt_status CHECK ((status = 'draft' AND sent_at IS NULL AND withdrawn_at IS NULL) OR (status = 'sent' AND media_asset_id IS NOT NULL AND sent_at IS NOT NULL AND withdrawn_at IS NULL) OR (status = 'withdrawn' AND sent_at IS NOT NULL AND withdrawn_at IS NOT NULL)),
            CONSTRAINT ck_family_prompt_started CHECK ((memory_session_id IS NULL OR started_at IS NOT NULL) AND (first_recorded_at IS NULL OR started_at IS NOT NULL)),
            FOREIGN KEY(media_asset_id) REFERENCES t_media_asset (id),
            FOREIGN KEY(memory_session_id) REFERENCES t_memory_session (id) ON DELETE SET NULL
        )
        """)
    op.execute("""
        COMMENT ON TABLE t_family_prompt IS '家人点题卡和接收者录音入口'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.id IS '点题ID'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.permission_id IS '本次使用的点题授权ID'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.recipient_user_id IS '点题接收者账号ID'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.sender_user_id IS '点题发送者账号ID'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.client_prompt_id IS '发送者创建草稿的幂等标识'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.title IS '点题标题'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.message IS '好友留言或问题'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.media_asset_id IS '已确认的照片或视频对象ID'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.status IS '草稿、已发送或已撤回'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.sent_at IS '首次发布时间'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.withdrawn_at IS '发送者撤回时间'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.memory_session_id IS '接收者的私有故事会话ID'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.started_at IS '首次开始讲述时间'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.first_recorded_at IS '首次保存音频片段时间'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.created_by IS '创建人 ID'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.created_at IS '创建时间'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.updated_by IS '更新人 ID'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.updated_at IS '更新时间'
        """)
    op.execute("""
        COMMENT ON COLUMN t_family_prompt.is_del IS '是否软删除'
        """)
    op.execute("""
        CREATE INDEX idx_family_prompt_recipient_feed ON t_family_prompt (recipient_user_id, sent_at DESC, id DESC) WHERE status = 'sent' AND NOT is_del
        """)
    op.execute("""
        CREATE INDEX idx_family_prompt_sender_feed ON t_family_prompt (sender_user_id, created_at DESC, id DESC)
        """)


def downgrade() -> None:
    # 保护尚未上传媒体的草稿和授权历史。
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM t_family_prompt)
               OR EXISTS (SELECT 1 FROM t_family_prompt_permission) THEN
                RAISE EXCEPTION 'Family prompt data must be migrated before downgrade';
            END IF;
        END $$;
        """)
    _purpose_constraint(False)
    op.alter_column(
        "t_media_asset", "purpose",
        comment="用途：录音、片段来源、附件、产品体验图片、伙伴展示照或身份证照片",
    )
    op.drop_constraint("ck_t_media_asset_family_prompt_type", "t_media_asset", type_="check")
    op.drop_table("t_family_prompt")
    op.drop_table("t_family_prompt_permission")
